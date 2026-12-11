import os

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import hooks
from frappe_mcp.apps_screen import has_app_permission


class TestAppsScreen(FrappeTestCase):
	def tearDown(self):
		frappe.set_user("Administrator")

	def test_entry_points_at_mcp_settings_with_the_logo(self):
		entry = hooks.add_to_apps_screen[0]
		# v16 builds with the Dock open the app's own desk; earlier ones open MCP Settings
		self.assertEqual(entry["route"], hooks._DESK_ROUTE)
		self.assertIn(entry["route"], ("/desk/crenyamcp", "/app/mcp-settings"))
		self.assertEqual(entry["title"], "crenyaMCP")
		self.assertTrue(
			os.path.exists(frappe.get_app_path("frappe_mcp", "public", "images", "crenyamcp.svg"))
		)

	def test_only_users_who_can_open_mcp_settings_see_it(self):
		frappe.set_user("Administrator")
		self.assertTrue(has_app_permission())
		frappe.set_user("Guest")
		self.assertFalse(has_app_permission())
