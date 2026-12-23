from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import profile_tools
from frappe_mcp.tools import call_tool


class TestSiteProfile(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		profile_tools.clear_profile_cache()

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		profile_tools.clear_profile_cache()

	def test_shape(self):
		r = call_tool("site_profile", {})
		for key in (
			"companies",
			"apps",
			"in_use",
			"customisation",
			"workflows",
			"naming",
			"settings",
			"not_set_up",
		):
			self.assertIn(key, r)
		self.assertEqual(r["apps"], frappe.get_installed_apps())
		for row in r["in_use"]:
			self.assertNotIn(row["doctype"], profile_tools.SYSTEM_DOCTYPES)
			self.assertGreater(row["last_90_days"], 0)
		self.assertEqual(
			[x["last_90_days"] for x in r["in_use"]],
			sorted((x["last_90_days"] for x in r["in_use"]), reverse=True),
		)

	def test_mandatory_here_but_not_standard(self):
		frappe.get_doc(
			{
				"doctype": "Property Setter",
				"doctype_or_field": "DocField",
				"doc_type": "ToDo",
				"field_name": "description",
				"property": "reqd",
				"value": "1",
				"property_type": "Check",
			}
		).insert(ignore_permissions=True)
		frappe.get_doc(
			{
				"doctype": "Property Setter",
				"doctype_or_field": "DocField",
				"doc_type": "ToDo",
				"field_name": "date",
				"property": "reqd",
				"value": "1",
				"property_type": "Check",
			}
		).insert(ignore_permissions=True)
		with patch.object(frappe.db, "get_value", wraps=frappe.db.get_value):
			required = profile_tools._customisation([], {"ToDo": 0})["required_fields_not_standard"]
		fields = {(r["doctype"], r["field"]) for r in required}
		self.assertIn(("ToDo", "date"), fields)
		self.assertNotIn(("ToDo", "description"), fields)  # already mandatory in the standard DocType

	def test_ledgers_the_apps_write_are_not_activity(self):
		self.assertIn("Leave Ledger Entry", profile_tools.SYSTEM_DOCTYPES)
		self.assertIn("Repost Item Valuation", profile_tools.SYSTEM_DOCTYPES)

	def test_switches_and_features_off(self):
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 1)
		on, _off = profile_tools._switches()
		self.assertIn("Stock Settings: allow_negative_stock", [x["setting"] for x in on])

	def test_cached_per_user_and_cleared(self):
		first = profile_tools.site_profile()
		with patch.object(profile_tools, "_activity") as again:
			self.assertEqual(profile_tools.site_profile(), first)
		again.assert_not_called()
		key = profile_tools._cache_key()
		frappe.set_user("Guest")
		self.assertNotEqual(profile_tools._cache_key(), key)
		frappe.set_user("Administrator")
		profile_tools.clear_profile_cache()
		self.assertIsNone(frappe.cache.get_value(key, expires=True))

	def test_server_script_names_only_for_administrators(self):
		with (
			patch.object(profile_tools, "has_admin_access", return_value=False),
			patch.object(frappe, "get_all", wraps=frappe.get_all),
		):
			out = profile_tools._customisation([], {})
		self.assertNotIn("server_scripts", out)
