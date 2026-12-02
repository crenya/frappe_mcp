from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import permission_audit
from frappe_mcp.permission_audit import CACHE_KEY, _none_line, hook_issues

ORIGINAL_HOOKS = frappe.get_hooks
HERE = "frappe_mcp.tests.test_permission_audit"


def falls_through(doc=None, ptype=None, user=None):
	if ptype == "write":
		return False


def explicit_none(doc=None, ptype=None, user=None):
	if ptype == "read":
		return None
	return True


def always_answers(doc=None, ptype=None, user=None):
	if ptype == "delete":
		return False
	return True


def _hooks(hook=None, *args, **kwargs):
	hooks = ORIGINAL_HOOKS(hook, *args, **kwargs)
	if hook == "has_permission":
		return {"ToDo": [f"{HERE}.falls_through", f"{HERE}.explicit_none", f"{HERE}.always_answers"]}
	return hooks


class TestPermissionAudit(FrappeTestCase):
	def setUp(self):
		frappe.cache.delete_value(CACHE_KEY)
		self.addCleanup(frappe.cache.delete_value, CACHE_KEY)

	def test_reads_which_hooks_can_answer_none(self):
		self.assertIsNotNone(_none_line(f"{HERE}.falls_through"))
		self.assertIsNotNone(_none_line(f"{HERE}.explicit_none"))
		self.assertIsNone(_none_line(f"{HERE}.always_answers"))
		self.assertIsNone(_none_line("frappe_mcp.no_such.method"))

	def test_flags_them_only_where_none_refuses(self):
		with patch("frappe.get_hooks", _hooks):
			with patch.object(permission_audit, "_hook_none_refuses", return_value=True):
				found = {i["method"].rsplit(".", 1)[1] for i in hook_issues()}
			self.assertEqual(found, {"falls_through", "explicit_none"})
			frappe.cache.delete_value(CACHE_KEY)
			with patch.object(permission_audit, "_hook_none_refuses", return_value=False):
				self.assertEqual(hook_issues(), [])

	def test_status_counts_and_site_info_names_them(self):
		from frappe_mcp.oauth import status
		from frappe_mcp.tools import call_tool

		frappe.set_user("Administrator")
		with (
			patch("frappe.get_hooks", _hooks),
			patch.object(permission_audit, "_hook_none_refuses", return_value=True),
		):
			self.assertEqual(status()["permission_hook_issues"], 2)
			warnings = call_tool("site_info", {})["access_rule_warnings"]
		self.assertEqual(len(warnings), 2)
		self.assertIn("should answer True", warnings[0]["problem"])
