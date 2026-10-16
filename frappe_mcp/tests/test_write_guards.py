import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import audit
from frappe_mcp.guards import (
	ToolError,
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
		self.assertFalse(is_method_blocked("frappe.desk.reportview.get"))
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
		self.assertEqual(check_method("frappe.desk.form.save.savedocs"), "frappe.desk.form.save.savedocs")

	def test_method_bad_syntax(self):
		for bad in ("frappe.client.save; drop", "", None, 5, "1abc", "a b"):
			with self.assertRaisesRegex(ToolError, "not an allowed action"):
				check_method(bad)

	def test_blocked_methods_seeded_once(self):
		doc = _settings()
		doc.blocked_methods = ""
		doc.seeded_blocked_methods = ""
		doc.save()
		ensure_defaults()
		lines = _settings().blocked_methods.splitlines()
		for m in DEFAULT_BLOCKED_METHODS:
			self.assertIn(m, lines)
		doc = _settings()
		doc.blocked_methods = "\n".join(m for m in lines if m != "frappe.permissions.*")
		doc.save()
		ensure_defaults()
		self.assertNotIn("frappe.permissions.*", _settings().blocked_methods.splitlines())

	def test_audit_log_and_comment(self):
		todo = frappe.get_doc({"doctype": "ToDo", "description": "audit test"}).insert()
		audit.log_write("submit_document", "ToDo", todo.name, None, {"name": todo.name}, {"docstatus": 1}, "Success")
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
