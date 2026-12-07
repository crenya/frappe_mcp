import unittest

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.tools import call_tool, link_titles

CUSTOMER = "300007"
TITLE = "Al Noor Trading"
TAG = "mcp-title-test"


class TestLinkTitles(FrappeTestCase):
	"""Grouped answers carry the record's name next to its ID (numbered customers read as names)."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		company = frappe.db.get_value("Company", {}, "name")
		if not company:
			raise unittest.SkipTest("needs a Company to create projects and opportunities")
		if not frappe.db.exists("Customer", CUSTOMER):
			group = frappe.db.get_value("Customer Group", {"is_group": 0}, "name")
			frappe.get_doc({"doctype": "Customer", "customer_name": TITLE, "customer_group": group}).insert(
				ignore_permissions=True, set_name=CUSTOMER
			)
		for i in range(2):
			frappe.get_doc(
				{"doctype": "Project", "project_name": f"{TAG} {i}", "customer": CUSTOMER, "company": company}
			).insert(ignore_permissions=True)
			frappe.get_doc(
				{
					"doctype": "Opportunity",
					"opportunity_from": "Customer",
					"party_name": CUSTOMER,
					"company": company,
					"title": TAG,
				}
			).insert(ignore_permissions=True)

	def setUp(self):
		frappe.set_user("Administrator")

	def _rows(self, doctype, **args):
		args = {"doctype": doctype, "metrics": [{"function": "count", "field": "name"}], **args}
		return call_tool("aggregate", args)["rows"]

	def test_link_group_carries_title(self):
		rows = self._rows("Project", group_by="customer", filters=[["project_name", "like", f"{TAG}%"]])
		self.assertEqual(rows, [{"customer": CUSTOMER, "count_name": 2, "customer_title": TITLE}])

	def test_dynamic_link_titled_when_type_pinned(self):
		pinned = [["opportunity_from", "=", "Customer"], ["title", "=", TAG]]
		rows = self._rows("Opportunity", group_by="party_name", filters=pinned)
		self.assertEqual(rows[0]["party_name_title"], TITLE)
		# type not pinned: no guess
		rows = self._rows("Opportunity", group_by="party_name", filters=[["title", "=", TAG]])
		self.assertNotIn("party_name_title", rows[0])

	def test_non_link_group_has_no_title(self):
		rows = self._rows("Project", group_by="status", filters=[["project_name", "like", f"{TAG}%"]])
		self.assertTrue(rows)
		self.assertNotIn("status_title", rows[0])

	def test_title_equal_to_id_is_left_out(self):
		frappe.db.set_value("Customer", CUSTOMER, "customer_name", CUSTOMER)
		self.assertEqual(link_titles(frappe.get_meta("Project"), "customer", [CUSTOMER]), {})
		frappe.db.set_value("Customer", CUSTOMER, "customer_name", TITLE)

	def test_blocked_target_has_no_title(self):
		# User is never shown to the assistant, so neither are its names
		self.assertEqual(link_titles(frappe.get_meta("ToDo"), "allocated_to", ["Administrator"]), {})

	def test_no_titles_without_read_permission(self):
		frappe.set_user("Guest")
		self.assertEqual(link_titles(frappe.get_meta("Project"), "customer", [CUSTOMER]), {})
