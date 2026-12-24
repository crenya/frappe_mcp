import json
import os
import re
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import explain_api, hooks
from frappe_mcp.frappe_mcp.doctype.mcp_settings.mcp_settings import core_mcp_enabled
from frappe_mcp.tools import TOOLS

try:
	from frappe.flow import Tool, ToolContext
except ImportError:
	Tool = None

SKILL = os.path.join(
	os.path.dirname(frappe.get_app_path("frappe_mcp")), "skills", "explain-erpnext-numbers", "SKILL.md"
)
WEB_USER = "explain_api_web@example.com"


def _setting(field, value):
	frappe.db.set_single_value("MCP Settings", field, value)
	frappe.clear_document_cache("MCP Settings", "MCP Settings")


class TestExplainAPI(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		_setting("enabled", 1)
		_setting("mask_personal_data", "Off")
		self.logged = []
		log = patch.object(explain_api, "deferred_insert", lambda doctype, rows: self.logged.extend(rows))
		log.start()
		self.addCleanup(log.stop)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

	def test_every_explain_tool_is_declared_everywhere(self):
		names = {n for n in TOOLS if n.startswith("explain_")}
		self.assertEqual({p.rsplit(".", 1)[1] for p in hooks.flow_tools}, names)
		self.assertEqual(set(re.findall(r"\| `(explain_\w+)` \|", open(SKILL).read())), names)

	def test_skill_names_real_arguments(self):
		for tool, arguments in re.findall(r"\| `(explain_\w+)` \| (.+) \|", open(SKILL).read()):
			for argument in re.findall(r"`(\w+)`", arguments):
				self.assertIn(argument, TOOLS[tool]["inputSchema"]["properties"], tool)

	def test_lists_the_tools_of_this_site(self):
		tools = {t["tool"]: t for t in explain_api.explain()["tools"]}
		self.assertIn("explain_error", tools)
		self.assertEqual(tools["explain_cannot_cancel"]["required"], ["doctype", "name"])

	def test_answers_like_the_mcp_tool_and_logs(self):
		for arguments in ({"message": "x is mandatory"}, json.dumps({"message": "x is mandatory"})):
			out = explain_api.explain("explain_error", arguments)
			self.assertIsInstance(out, dict)
		self.assertEqual(self.logged[0]["tool"], "explain_error")
		self.assertEqual(self.logged[0]["status"], "Success")
		self.assertEqual(self.logged[0]["user"], "Administrator")

	def test_log_row_is_a_valid_request_log(self):
		explain_api.explain("explain_error", {"message": "x is mandatory"})
		frappe.get_doc({"doctype": "MCP Request Log", **self.logged[0]}).insert()

	def test_only_explain_tools(self):
		for name in ("get_document", "delete_document", "explain_nothing"):
			self.assertRaises(frappe.ValidationError, explain_api.explain, name, {})
		self.assertRaises(frappe.ValidationError, explain_api.explain, "explain_error", "not json")

	def test_a_refusal_is_a_clean_message_and_is_logged(self):
		with self.assertRaisesRegex(frappe.ValidationError, "Missing required argument"):
			explain_api.explain("explain_error", {})
		self.assertEqual(self.logged[0]["status"], "Error")

	def test_mcp_access_rules_apply(self):
		frappe.set_user("Guest")
		self.assertRaises(frappe.PermissionError, explain_api.explain)
		frappe.set_user("Administrator")
		if not frappe.db.exists("User", WEB_USER):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": WEB_USER,
					"first_name": "Web",
					"user_type": "Website User",
					"send_welcome_email": 0,
				}
			).insert()
		frappe.set_user(WEB_USER)
		self.assertRaises(frappe.PermissionError, explain_api.explain, "explain_error", {"message": "x"})
		frappe.set_user("Administrator")
		_setting("enabled", 0)
		self.assertRaises(frappe.PermissionError, explain_api.explain)

	def test_masks_only_when_the_site_says_always(self):
		answer = {"customer": "Zephyr Quarry Traders", "note": "Zephyr Quarry Traders owes 5"}
		with patch("frappe_mcp.tools.call_tool", return_value=answer):
			self.assertEqual(explain_api.explain("explain_error", {"message": "x"}), answer)
			_setting("mask_personal_data", "Always")
			masked = explain_api.explain("explain_error", {"message": "x"})
		self.assertNotIn("Zephyr", json.dumps(masked))
		self.assertTrue(masked["customer"].startswith("Customer~"))

	def test_core_mcp_warning_follows_system_settings(self):
		if not frappe.get_meta("System Settings").has_field("enable_mcp"):
			return self.assertFalse(core_mcp_enabled())
		for on in (1, 0):
			frappe.db.set_single_value("System Settings", "enable_mcp", on)
			self.assertEqual(core_mcp_enabled(), bool(on))
		doc = frappe.get_doc("MCP Settings")
		doc.run_method("onload")
		self.assertIs(doc.get_onload("core_mcp"), False)

	def test_flow_tools(self):
		if Tool is None:
			self.skipTest("this Frappe has no Flow")
		from frappe.flow.lib.agent import sync_tools
		from frappe.flow.tools.builtins import is_read_function

		self.assertTrue(is_read_function("frappe_mcp.explain_api.explain"))
		sync_tools()
		for path in hooks.flow_tools:
			name = path.rsplit(".", 1)[1]
			doc = frappe.get_doc("Flow Tool", f"frappe_mcp/{name}")
			self.assertFalse(doc.requires_confirmation)
			self.assertEqual(doc.to_tool().parameters["properties"], TOOLS[name]["inputSchema"]["properties"])
		tool = frappe.get_doc("Flow Tool", "frappe_mcp/explain_error").to_tool()
		ctx = ToolContext(session_id="t", agent="t", user="Administrator")
		self.assertIsInstance(tool(message="x is mandatory", ctx=ctx), dict)
		self.assertEqual(self.logged[-1]["method"], "flow")
