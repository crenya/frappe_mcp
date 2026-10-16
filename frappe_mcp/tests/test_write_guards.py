import json

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import audit
from frappe_mcp.guards import (
	ToolError,
	check_action_args,
	check_method,
	check_write_access,
	is_method_blocked,
)
from frappe_mcp.install import ensure_defaults
from frappe_mcp.settings import DEFAULT_BLOCKED_METHODS


def _settings():
	return frappe.get_doc("MCP Settings")


class TestWriteGuards(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.set_user, "Administrator")

	def _configure(self, allow=1, roles=()):
		doc = _settings()
		doc.allow_write = allow
		doc.set("write_allowed_roles", [])
		for r in roles:
			doc.append("write_allowed_roles", {"role": r})
		doc.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

	def _save(self, doc):
		doc.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

	def test_write_disabled_by_default(self):
		self.assertEqual(frappe.get_meta("MCP Settings").get_field("allow_write").default, "0")
		self._configure(allow=0)
		with self.assertRaisesRegex(ToolError, "Write access is disabled in MCP Settings"):
			check_write_access()

	def test_write_roles(self):
		self._configure(allow=1, roles=["Accounts Manager"])
		email = "mcp-write-guard@example.com"
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{"doctype": "User", "email": email, "first_name": "Guard", "send_welcome_email": 0}
			).insert()
		user = frappe.get_doc("User", email)
		user.remove_roles("Accounts Manager")
		frappe.set_user(email)
		with self.assertRaises(ToolError):
			check_write_access()
		frappe.set_user("Administrator")
		frappe.get_doc("User", email).add_roles("Accounts Manager")
		frappe.set_user(email)
		check_write_access()
		frappe.set_user("Administrator")
		# Administrator bypasses the role list but not the switch
		check_write_access()
		self._configure(allow=0, roles=["Accounts Manager"])
		with self.assertRaises(ToolError):
			check_write_access()

	def test_method_blocked_exact_and_prefix(self):
		ensure_defaults()
		self.assertTrue(is_method_blocked("frappe.client.save"))
		self.assertTrue(is_method_blocked("frappe.desk.reportview.delete_items"))
		self.assertFalse(is_method_blocked("frappe.desk.search.search_link"))
		self.assertFalse(is_method_blocked("frappe.clientele.x"))
		for m in ("frappe.client.save", "frappe.desk.reportview.delete_items"):
			with self.assertRaisesRegex(ToolError, "not an allowed action"):
				check_method(m)

	def test_method_not_whitelisted(self):
		with self.assertRaisesRegex(ToolError, "not an allowed action"):
			check_method("frappe.utils.now")
		with self.assertRaisesRegex(ToolError, "not an allowed action"):
			check_method("no.such.module.fn")

	def test_method_ok(self):
		ensure_defaults()
		self.assertEqual(check_method("frappe.desk.search.search_link"), "frappe.desk.search.search_link")

	def test_method_bad_syntax(self):
		for bad in ("frappe.client.save; drop", "", None, 5, "1abc", "a b"):
			with self.assertRaisesRegex(ToolError, "not an allowed action"):
				check_method(bad)

	def test_blocked_methods_seeded_once(self):
		doc = _settings()
		doc.blocked_methods = ""
		doc.seeded_blocked_methods = ""
		self._save(doc)
		ensure_defaults()
		lines = _settings().blocked_methods.splitlines()
		for m in DEFAULT_BLOCKED_METHODS:
			self.assertIn(m, lines)
		doc = _settings()
		doc.blocked_methods = "\n".join(m for m in lines if m != "frappe.permissions.*")
		self._save(doc)
		ensure_defaults()
		self.assertNotIn("frappe.permissions.*", _settings().blocked_methods.splitlines())

	def test_audit_log_and_comment(self):
		todo = frappe.get_doc({"doctype": "ToDo", "description": "audit test"}).insert()
		audit.log_write(
			"submit_document", "ToDo", todo.name, None, {"name": todo.name}, {"docstatus": 1}, "Success"
		)
		log = frappe.get_all(
			"MCP Request Log",
			filters={"tool": "submit_document", "reference_name": todo.name},
			fields=["status", "reference_doctype"],
		)
		self.assertEqual(len(log), 1)
		self.assertEqual(log[0].status, "Success")
		self.assertEqual(log[0].reference_doctype, "ToDo")
		audit.comment(todo, "Submitted")
		self.assertTrue(
			frappe.db.exists(
				"Comment",
				{
					"reference_doctype": "ToDo",
					"reference_name": todo.name,
					"content": "Submitted via Claude (MCP) by Administrator",
				},
			)
		)

	def test_dispatchers_blocked(self):
		ensure_defaults()
		for m in (
			"frappe.desk.form.save.savedocs",
			"frappe.desk.form.load.getdoc",
			"frappe.handler.upload_file",
			"frappe.desk.reportview.get",
			"frappe.desk.reportview.delete_items",
			"frappe.share.add",
			"frappe.desk.query_report.run",
		):
			self.assertTrue(is_method_blocked(m), m)
			with self.assertRaisesRegex(ToolError, "not an allowed action"):
				check_method(m)

	def test_new_defaults_reach_existing_install(self):
		new = [
			"frappe.desk.form.*",
			"frappe.handler.*",
			"frappe.desk.reportview.*",
			"frappe.share.*",
			"frappe.desk.query_report.*",
		]
		old = [m for m in DEFAULT_BLOCKED_METHODS if m not in new]
		doc = _settings()
		doc.blocked_methods = "\n".join(old)
		doc.seeded_blocked_methods = "\n".join(old)
		self._save(doc)
		ensure_defaults()
		lines = _settings().blocked_methods.splitlines()
		for m in new:
			self.assertIn(m, lines)
		self.assertIn("frappe.desk.reportview.delete_items", lines)

	def test_check_action_args(self):
		ensure_defaults()
		blocked = frappe.get_all("MCP Blocked DocType", pluck="document_type", limit=1) or ["User"]
		self.assertTrue(blocked)
		check_action_args({"doctype": "ToDo", "name": "x"})
		check_action_args({"other": "User"})
		for key in ("doctype", "dt", "reference_doctype", "ref_doctype", "parenttype"):
			with self.assertRaisesRegex(ToolError, "not available to Claude"):
				check_action_args({key: "User"})

	def test_audit_arguments_stay_valid_json(self):
		audit.log_write("create_document", "ToDo", "T-1", None, {"blob": "x" * 5000}, None, "Success")
		row = frappe.get_all(
			"MCP Request Log",
			filters={"reference_name": "T-1"},
			fields=["arguments"],
			order_by="creation desc",
			limit=1,
		)[0]
		parsed = json.loads(row.arguments)
		self.assertTrue(parsed["truncated"])
		self.assertLessEqual(len(row.arguments), 2000)

	def test_message_log_not_leaked(self):
		before = list(frappe.local.message_log)
		with self.assertRaises(ToolError):
			check_method("frappe.utils.now")
		audit.log_write("t", None, None, None, {}, None, "Success")
		self.assertEqual(list(frappe.local.message_log), before)

	def test_audit_failure_logs_error(self):
		orig = audit._insert

		def boom(**kw):
			raise RuntimeError("down")

		audit._insert = boom
		count = frappe.db.count("Error Log", {"method": "frappe_mcp audit failure"})
		try:
			audit.log_write("t", None, None, None, {}, None, "Success")
		finally:
			audit._insert = orig
		self.assertEqual(frappe.db.count("Error Log", {"method": "frappe_mcp audit failure"}), count + 1)

	def test_write_blocked_seeded_once(self):
		doc = _settings()
		doc.set("write_blocked_doctypes", [])
		doc.seeded_write_blocked = ""
		self._save(doc)
		ensure_defaults()
		present = {r.document_type for r in _settings().write_blocked_doctypes}
		self.assertIn("System Settings", present)
		self.assertIn("Custom DocPerm", present)
		self.assertNotIn("System Settings", {r.document_type for r in _settings().blocked_doctypes})
		doc = _settings()
		doc.set(
			"write_blocked_doctypes",
			[r for r in doc.write_blocked_doctypes if r.document_type != "Workspace"],
		)
		self._save(doc)
		ensure_defaults()
		self.assertNotIn("Workspace", {r.document_type for r in _settings().write_blocked_doctypes})
