from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

USER = "mcp_refusal@example.com"
ORIGINAL_HOOKS = frappe.get_hooks


def deny_all(doc=None, ptype=None, user=None):
	return False


def _with_denying_hook(hook=None, *args, **kwargs):
	hooks = ORIGINAL_HOOKS(hook, *args, **kwargs)
	if hook == "has_permission":
		hooks = dict(hooks or {})
		hooks["ToDo"] = [*hooks.get("ToDo", []), "frappe_mcp.tests.test_refusal.deny_all"]
	return hooks


class TestRefusalReason(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.set_user, "Administrator")
		if not frappe.db.exists("User", USER):
			frappe.get_doc(
				{"doctype": "User", "email": USER, "first_name": "Refusal", "send_welcome_email": 0}
			).insert(ignore_permissions=True)

	def test_frappes_own_access_rule_is_named(self):
		# someone else's ToDo is refused by Frappe's ToDo rule (owner or assignee), and the error says so
		todo = frappe.get_doc({"doctype": "ToDo", "description": "_mcp not yours"}).insert()
		frappe.set_user(USER)
		with self.assertRaisesRegex(ToolError, r"access rule from the frappe app .*todo.has_permission"):
			call_tool("get_document", {"doctype": "ToDo", "name": todo.name})

	def test_app_access_rule_is_named(self):
		todo = frappe.get_doc({"doctype": "ToDo", "description": "_mcp mine", "allocated_to": USER}).insert()
		todo.db_set("owner", USER)
		frappe.set_user(USER)
		self.assertEqual(call_tool("get_document", {"doctype": "ToDo", "name": todo.name})["name"], todo.name)
		with patch("frappe.get_hooks", _with_denying_hook):
			with self.assertRaisesRegex(ToolError, r"access rule from the frappe_mcp app .*deny_all"):
				call_tool("get_document", {"doctype": "ToDo", "name": todo.name})
