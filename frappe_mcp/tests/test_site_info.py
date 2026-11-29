import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.tools import call_tool


class TestSiteInfo(FrappeTestCase):
	def test_one_call_has_the_basics(self):
		frappe.set_user("Administrator")
		info = call_tool("site_info", {})
		apps = {a["app"] for a in info["apps"]}
		self.assertTrue({"frappe", "frappe_mcp"} <= apps)
		self.assertEqual(info["user"]["id"], "Administrator")
		self.assertIn("System Manager", info["user"]["roles"])
		self.assertTrue(info["today"])
		if frappe.db.exists("DocType", "Company") and info["companies"]:
			self.assertIn("default_currency", info["companies"][0])

	def test_roles_listed_are_only_the_notable_ones(self):
		from frappe_mcp.site_tools import NOTABLE_ROLES

		frappe.set_user("Administrator")
		self.assertTrue(set(call_tool("site_info", {})["user"]["roles"]) <= set(NOTABLE_ROLES))
