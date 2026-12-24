from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

USER = "mcp_refusal@example.com"
ORIGINAL_HOOKS = frappe.get_hooks


def deny_all(doc=None, ptype=None, user=None):
	return False


def no_opinion(doc=None, ptype=None, user=None):
	return None


def allow_all(doc=None, ptype=None, user=None):
	return True


def _with_hook(name):
	def get_hooks(hook=None, *args, **kwargs):
		hooks = ORIGINAL_HOOKS(hook, *args, **kwargs)
		if hook == "has_permission":
			hooks = dict(hooks or {})
			hooks["ToDo"] = [*hooks.get("ToDo", []), f"frappe_mcp.tests.test_refusal.{name}"]
		return hooks

	return get_hooks


_with_denying_hook = _with_hook("deny_all")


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

	def test_a_rule_for_every_doctype_does_not_hide_the_refusal(self):
		# ERPNext 16.64 has a "*" rule (Company Restriction), asked first: its yes must not end the search
		from frappe_mcp.guards import _hook_none_refuses

		if not _hook_none_refuses():
			self.skipTest("Frappe 15 lets the first rule that answers decide")

		def hooks(hook=None, *args, **kwargs):
			out = ORIGINAL_HOOKS(hook, *args, **kwargs)
			if hook == "has_permission":
				out = {**(out or {}), "*": ["frappe_mcp.tests.test_refusal.allow_all"]}
			return out

		todo = frappe.get_doc({"doctype": "ToDo", "description": "_mcp not yours"}).insert()
		frappe.set_user(USER)
		with patch("frappe.get_hooks", hooks):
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

	def test_none_answer_follows_the_running_frappe(self):
		# Frappe 15 skips a hook's None; 16.6x refuses on it, and the reason then says so
		from frappe_mcp.guards import _hook_none_refuses

		todo = frappe.get_doc({"doctype": "ToDo", "description": "_mcp none", "allocated_to": USER}).insert()
		todo.db_set("owner", USER)
		frappe.set_user(USER)
		with patch("frappe.get_hooks", _with_hook("no_opinion")):
			if _hook_none_refuses():
				with self.assertRaisesRegex(ToolError, "answers None"):
					call_tool("get_document", {"doctype": "ToDo", "name": todo.name})
			else:
				self.assertEqual(
					call_tool("get_document", {"doctype": "ToDo", "name": todo.name})["name"], todo.name
				)
