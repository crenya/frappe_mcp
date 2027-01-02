import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.frappe_mcp.doctype.mcp_settings.mcp_settings import core_mcp_enabled, turn_off_core_mcp


class TestCoreMcpSwitch(FrappeTestCase):
	def test_only_a_system_manager_turns_it_off(self):
		if not frappe.get_meta("System Settings").has_field("enable_mcp"):
			self.assertFalse(core_mcp_enabled())
			turn_off_core_mcp()  # nothing to do on Frappe 15
			return
		before = frappe.db.get_single_value("System Settings", "enable_mcp")
		self.addCleanup(frappe.db.set_single_value, "System Settings", "enable_mcp", before)
		frappe.db.set_single_value("System Settings", "enable_mcp", 1)
		frappe.clear_document_cache("System Settings", "System Settings")
		frappe.set_user("Guest")
		try:
			with self.assertRaises(frappe.PermissionError):
				turn_off_core_mcp()
		finally:
			frappe.set_user("Administrator")
		self.assertTrue(core_mcp_enabled())
		turn_off_core_mcp()
		self.assertFalse(core_mcp_enabled())
