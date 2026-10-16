import frappe
from frappe.core.doctype.log_settings.log_settings import _supports_log_clearing
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, now_datetime

from frappe_mcp.frappe_mcp.doctype.mcp_request_log.mcp_request_log import MCPRequestLog


class TestLogClearing(FrappeTestCase):
	def test_registered_for_log_settings(self):
		self.assertEqual(frappe.get_hooks("default_log_clearing_doctypes").get("MCP Request Log"), [30])
		_supports_log_clearing.cache_clear() if hasattr(_supports_log_clearing, "cache_clear") else None
		self.assertTrue(_supports_log_clearing("MCP Request Log"))

	def test_clear_old_logs(self):
		old = frappe.get_doc(
			{"doctype": "MCP Request Log", "user": "Administrator", "method": "tools/call"}
		).insert(ignore_permissions=True)
		new = frappe.get_doc(
			{"doctype": "MCP Request Log", "user": "Administrator", "method": "tools/call"}
		).insert(ignore_permissions=True)
		frappe.db.set_value(
			"MCP Request Log", old.name, "modified", add_days(now_datetime(), -40), update_modified=False
		)
		MCPRequestLog.clear_old_logs(days=30)
		self.assertFalse(frappe.db.exists("MCP Request Log", old.name))
		self.assertTrue(frappe.db.exists("MCP Request Log", new.name))
