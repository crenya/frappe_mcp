import json
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.guards import ToolError
from frappe_mcp.tests.test_api import _json, _rpc
from frappe_mcp.tests.test_playbooks import PB, _playbook
from frappe_mcp.tools import call_tool

AGENT = "_mcp test agent"
OTHER_USER = "mcp_agent_other@example.com"


def _agent(**kw):
	if frappe.db.exists("MCP Agent", AGENT):
		frappe.delete_doc("MCP Agent", AGENT, force=True)
	return frappe.get_doc(
		{
			"doctype": "MCP Agent",
			"title": AGENT,
			"playbook": PB,
			"arguments": json.dumps({"customer": "ACME"}),
			"run_as": "Administrator",
			"recipients": "ops@example.com",
			**kw,
		}
	).insert()


class TestAgents(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.db.rollback)
		self.addCleanup(frappe.set_user, "Administrator")
		_playbook(PB)
		self.agent = _agent()

	def test_validation_and_prompt(self):
		for kw, message in (
			({"arguments": "{bad"}, "valid JSON"),
			({"arguments": '{"nope": "x"}'}, "Unknown argument"),
			({"recipients": "not-an-email"}, "not a valid"),
		):
			with self.assertRaisesRegex(frappe.ValidationError, message, msg=kw):
				_agent(**kw)
		self.assertIn(f'get_agent_task with agent "{AGENT}"', self.agent.client_prompt)
		self.assertIn("save_agent_report", self.agent.client_prompt)

	def test_no_ai_model_on_the_site(self):
		meta = frappe.get_meta("MCP Settings")
		self.assertFalse([f for f in ("ai_api_key", "ai_provider", "ai_model") if meta.has_field(f)])
		daily = frappe.get_hooks("scheduler_events").get("daily", [])
		self.assertFalse([job for job in daily if "agents" in job])

	def test_get_task(self):
		task = call_tool("get_agent_task", {"agent": AGENT})
		self.assertEqual(task["task"].split(" at ")[0], "Customer ACME")
		self.assertIn("unattended", task["rules"])
		self.assertIn("read-only", task["rules"])
		self.assertFalse(task["may_create_drafts"])

		_agent(allow_write=1)
		rules = call_tool("get_agent_task", {"agent": AGENT})["rules"]
		self.assertIn("Do not submit or cancel", rules)

	def test_save_report(self):
		with patch.object(frappe, "sendmail") as mail:
			res = call_tool("save_agent_report", {"agent": AGENT, "report": "## Done\nNothing overdue"})
		run = frappe.get_doc("MCP Agent Run", res["run"])
		self.assertEqual((run.status, run.run_as, run.agent), ("Success", "Administrator", AGENT))
		self.assertEqual(res["emailed_to"], ["ops@example.com"])
		self.assertIn("Nothing overdue", mail.call_args.kwargs["message"])
		self.assertTrue(frappe.db.get_value("MCP Agent", AGENT, "last_status").startswith("Success"))

		with patch.object(frappe, "sendmail") as mail:
			res = call_tool(
				"save_agent_report", {"agent": AGENT, "report": "Could not finish", "status": "Error"}
			)
		self.assertEqual(frappe.db.get_value("MCP Agent Run", res["run"], "status"), "Error")

		for args, message in (
			({"agent": AGENT, "report": " "}, "non-empty"),
			({"agent": AGENT, "report": "x", "status": "Great"}, "status must be"),
			({"agent": AGENT, "report": "x" * 100_001}, "longer than"),
			({"agent": "_nope", "report": "x"}, "Unknown agent"),
		):
			with self.assertRaisesRegex(ToolError, message):
				call_tool("save_agent_report", args)

	def test_only_run_as_user_and_enabled_agents(self):
		if not frappe.db.exists("User", OTHER_USER):
			frappe.get_doc(
				{"doctype": "User", "email": OTHER_USER, "first_name": "Other", "send_welcome_email": 0}
			).insert()
		frappe.set_user(OTHER_USER)
		with self.assertRaisesRegex(ToolError, "runs as Administrator"):
			call_tool("get_agent_task", {"agent": AGENT})
		with self.assertRaisesRegex(ToolError, "runs as Administrator"):
			call_tool("save_agent_report", {"agent": AGENT, "report": "x"})
		frappe.set_user("Administrator")
		frappe.db.set_value("MCP Agent", AGENT, "enabled", 0)
		with self.assertRaisesRegex(ToolError, "disabled"):
			call_tool("get_agent_task", {"agent": AGENT})

	def test_over_mcp(self):
		tools = {t["name"]: t for t in _json(_rpc("tools/list"))["result"]["tools"]}
		self.assertIs(tools["get_agent_task"]["annotations"]["readOnlyHint"], True)
		self.assertIs(tools["save_agent_report"]["annotations"]["readOnlyHint"], False)
		res = _json(_rpc("tools/call", {"name": "get_agent_task", "arguments": {"agent": AGENT}}))
		self.assertIs(res["result"]["isError"], False)
		self.assertEqual(res["result"]["structuredContent"]["playbook"], PB)
