from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import frappe_updates
from frappe_mcp.frappe_updates import frappe_update
from frappe_mcp.tools import call_tool


class TestFrappeUpdates(FrappeTestCase):
	def tearDown(self):
		frappe.set_user("Administrator")

	def test_levels_at_the_edges(self):
		for version, severity in {
			"16.33.9": "critical",
			"16.34.0": "high",
			"16.60.0": "high",
			"16.60.1": None,
			"16.100.0": None,
			"15.120.9": "critical",
			"v15.121.0": "high",
			"15.127.1": None,
			"16.0.0-dev": "critical",
			"17.0.0-dev": None,
			"15.x.x-develop": None,
			"": None,
		}.items():
			with patch.object(frappe, "__version__", version):
				self.assertEqual((frappe_update() or {}).get("severity"), severity, version)

	def test_message_names_both_versions(self):
		update = frappe_update("15.113.1")
		self.assertEqual(update["update_to"], "15.127.1")
		self.assertIn("15.113.1", update["message"])
		self.assertIn("15.127.1", update["message"])

	def test_every_major_has_both_numbers(self):
		self.assertEqual(frappe_updates.CRITICAL_FIXED.keys(), frappe_updates.HIGH_FIXED.keys())
		for major, critical in frappe_updates.CRITICAL_FIXED.items():
			self.assertLessEqual(critical, frappe_updates.HIGH_FIXED[major])

	def test_only_system_managers_are_told(self):
		with patch.object(frappe, "__version__", "16.20.0"):
			frappe.set_user("Administrator")
			self.assertEqual(call_tool("site_info", {})["frappe_update"]["severity"], "critical")
			doc = frappe.get_doc("MCP Settings")
			doc.run_method("onload")
			self.assertEqual(doc.get_onload("frappe_update")["severity"], "critical")
			with patch.object(frappe, "get_roles", return_value=["Accounts User"]):
				self.assertNotIn("frappe_update", call_tool("site_info", {}))
				doc = frappe.get_doc("MCP Settings")
				doc.run_method("onload")
				self.assertNotIn("frappe_update", doc.get_onload())

	def test_an_updated_site_hears_nothing(self):
		with patch.object(frappe, "__version__", "16.68.0"):
			frappe.set_user("Administrator")
			self.assertNotIn("frappe_update", call_tool("site_info", {}))

	def test_the_public_status_does_not_tell(self):
		from frappe_mcp.oauth import status

		with patch.object(frappe, "__version__", "16.20.0"):
			answer = status()
		self.assertEqual(answer["frappe"], 16)
		self.assertNotIn("frappe_update", answer)
		self.assertNotIn("16.20.0", str(answer))
