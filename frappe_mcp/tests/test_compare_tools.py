"""compare_periods against seeded invoices in two periods (a new customer, a lost one, a credit note,
two item groups). The customers are named in the filters, so real data on the site does not matter.
Skipped when ERPNext is not installed."""

import unittest

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate, today

from frappe_mcp import compare_tools
from frappe_mcp.guards import ToolError
from frappe_mcp.tests import test_dashboard_tools as dash
from frappe_mcp.tools import available_tools, call_tool

CUSTOMERS = tuple(f"_mcp Cmp Customer {x}" for x in "ABCD")
A, B, C, D = CUSTOMERS
GROUPS = ("_mcp Cmp Group 1", "_mcp Cmp Group 2")
ITEMS = ("_mcp Cmp Item 1", "_mcp Cmp Item 2")
USER = "mcp-cmp-limited@example.com"
ROLE = "MCP Cmp Reader"


@unittest.skipUnless("erpnext" in frappe.get_installed_apps(), "ERPNext is not installed")
class TestComparePeriods(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.company = dash._company()
		doc = frappe.get_cached_doc("Company", cls.company)
		cls.cost_center = doc.cost_center or frappe.db.get_value(
			"Cost Center", {"company": cls.company, "is_group": 0}
		)
		cls.income = frappe.db.get_value(
			"Account", {"company": cls.company, "root_type": "Income", "is_group": 0}
		)
		cls.t = getdate(today())
		cls.current = {"from": str(add_days(cls.t, -9)), "to": str(cls.t)}
		cls.previous = {"from": str(add_days(cls.t, -19)), "to": str(add_days(cls.t, -10))}
		cls._masters()
		cls._invoices()
		cls._user()

	@classmethod
	def _masters(cls):
		for name in CUSTOMERS:
			if not frappe.db.exists("Customer", name):
				frappe.get_doc(
					{
						"doctype": "Customer",
						"customer_name": name,
						"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
						"territory": frappe.db.get_value("Territory", {"is_group": 0}),
					}
				).insert()
		for group, item in zip(GROUPS, ITEMS, strict=True):
			if not frappe.db.exists("Item Group", group):
				frappe.get_doc(
					{
						"doctype": "Item Group",
						"item_group_name": group,
						"parent_item_group": "All Item Groups",
					}
				).insert()
			if not frappe.db.exists("Item", item):
				doc = frappe.get_doc(
					{
						"doctype": "Item",
						"item_code": item,
						"item_name": f"{item} name",
						"item_group": group,
						"stock_uom": "Nos",
						"is_stock_item": 0,
					}
				)
				if doc.meta.has_field("gst_hsn_code") and frappe.db.table_exists("GST HSN Code"):
					doc.gst_hsn_code = frappe.db.get_value("GST HSN Code", {"name": ["like", "9983%"]}) or (
						frappe.db.get_value("GST HSN Code", {})
					)
				doc.insert()

	@classmethod
	def _invoice(cls, customer, days_ago, lines):
		inv = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"customer": customer,
				"company": cls.company,
				"set_posting_time": 1,
				"posting_date": add_days(cls.t, -days_ago),
				"due_date": add_days(cls.t, 30),
				"items": [
					{
						"item_code": ITEMS[item],
						"qty": 1,
						"rate": amount,
						"cost_center": cls.cost_center,
						"income_account": cls.income,
					}
					for item, amount in lines
				],
			}
		)
		inv.insert()
		inv.submit()
		return inv

	@classmethod
	def _invoices(cls):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		# current period: A 1000 + 500 (the 1000 one gets a 100 credit note), B 300, C 700 (new)
		first = cls._invoice(A, 2, [(0, 1000)])
		cls._invoice(A, 3, [(1, 500)])
		cls._invoice(B, 4, [(0, 300)])
		cls._invoice(C, 5, [(0, 700)])
		# previous period: A 600, B 900, D 400 (lost)
		cls._invoice(A, 12, [(0, 600)])
		cls._invoice(B, 13, [(0, 900)])
		cls._invoice(D, 14, [(1, 400)])
		# a draft in the current period must not count
		draft = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"customer": B,
				"company": cls.company,
				"set_posting_time": 1,
				"posting_date": add_days(cls.t, -1),
				"due_date": add_days(cls.t, 30),
				"items": [
					{
						"item_code": ITEMS[0],
						"qty": 1,
						"rate": 99999,
						"cost_center": cls.cost_center,
						"income_account": cls.income,
					}
				],
			}
		).insert()
		assert draft.docstatus == 0
		note = make_return_doc("Sales Invoice", first.name)
		note.items[0].qty = -1
		note.items[0].rate = 100
		note.set_posting_time = 1
		note.posting_date = add_days(cls.t, -1)
		note.insert()
		note.submit()

	@classmethod
	def _user(cls):
		from frappe.permissions import add_permission

		if not frappe.db.exists("Role", ROLE):
			frappe.get_doc({"doctype": "Role", "role_name": ROLE}).insert()
		add_permission("Company", ROLE, 0)
		if not frappe.db.exists("User", USER):
			frappe.get_doc(
				{"doctype": "User", "email": USER, "first_name": "Cmp", "send_welcome_email": 0}
			).insert()
		frappe.get_doc("User", USER).add_roles(ROLE)
		frappe.clear_cache()

	def tearDown(self):
		frappe.set_user("Administrator")

	def compare(self, by="customer", **kw):
		args = {
			"doctype": "Sales Invoice",
			"by": by,
			"company": self.company,
			"current": self.current,
			"previous": self.previous,
			"filters": {"customer": ["in", list(CUSTOMERS)]},
			**kw,
		}
		return call_tool("compare_periods", args)

	def amounts(self, rows, field="change"):
		return {r["key"]: r[field] for r in rows}

	# ---------------------------------------------------------------- tests

	def test_offered_with_a_closed_schema(self):
		self.assertIn("compare_periods", available_tools())
		schema = compare_tools.COMPARE_TOOLS["compare_periods"]["inputSchema"]
		self.assertEqual(set(schema["required"]), {"doctype", "current", "by"})
		self.assertFalse(schema["additionalProperties"])
		self.assertEqual(schema["properties"]["doctype"]["enum"], list(compare_tools.DOCTYPES))
		self.assertNotIn("enum", schema["properties"]["by"])
		with self.assertRaisesRegex(ToolError, "Unexpected argument"):
			call_tool("compare_periods", {"doctype": "Sales Invoice", "by": "customer", "row_cap": 1})

	def test_totals_net_the_credit_note_and_leave_out_the_draft(self):
		out = self.compare()
		self.assertEqual(
			out["current"],
			{"from": self.current["from"], "to": self.current["to"], "total": 2400, "count": 4},
		)
		self.assertEqual(out["previous"]["total"], 1900)
		self.assertEqual(out["previous"]["count"], 3)
		self.assertEqual(out["change"], 500)
		self.assertEqual(out["change_pct"], 26.32)
		self.assertEqual(
			(out["by"], out["measure"], out["company"]), ("customer", "base_net_total", self.company)
		)

	def test_drivers_new_and_lost_by_customer(self):
		out = self.compare()
		self.assertEqual(self.amounts(out["drivers_up"]), {A: 800})
		self.assertEqual(self.amounts(out["drivers_down"]), {B: -600})
		self.assertEqual(self.amounts(out["new"], "current"), {C: 700})
		self.assertEqual(self.amounts(out["lost"], "previous"), {D: 400})
		up = out["drivers_up"][0]
		self.assertEqual((up["current"], up["previous"], up["share_of_change"]), (1400, 600, 1.6))
		self.assertEqual(out["drivers_down"][0]["share_of_change"], -1.2)
		self.assertEqual(out["new"][0]["share_of_change"], 1.4)
		self.assertEqual(out["lost"][0]["change"], -400)
		self.assertEqual(out["other_change"], 0)
		self.assertEqual(out["drivers_up"][0]["label"], A)

	def test_the_child_table_dimension_sums_item_rows(self):
		out = self.compare("item_group")
		self.assertEqual(self.amounts(out["drivers_up"]), {GROUPS[0]: 400, GROUPS[1]: 100})
		self.assertEqual(out["drivers_down"], [])
		self.assertEqual((out["new"], out["lost"]), ([], []))
		self.assertEqual(out["other_change"], 0)
		self.assertEqual(out["current"]["total"], 2400)
		items = self.compare("item_code")
		self.assertEqual(self.amounts(items["drivers_up"], "current"), {ITEMS[0]: 1900, ITEMS[1]: 500})
		self.assertEqual(items["drivers_up"][0]["label"], f"{ITEMS[0]} name")

	def test_previous_defaults_to_the_same_length_before(self):
		out = self.compare(previous=None)
		self.assertEqual(
			out["previous"]["from"], str(add_days(self.t, -19)), "ten days before a ten day period"
		)
		self.assertEqual(out["previous"]["to"], str(add_days(self.t, -10)))
		self.assertEqual(out["change"], 500)

	def test_limit_and_other_change(self):
		out = self.compare("customer", limit=1, previous={"from": "2000-01-01", "to": "2000-01-10"})
		self.assertEqual(out["previous"]["total"], 0)
		self.assertIsNone(out["change_pct"])
		self.assertEqual(len(out["new"]), 1)
		self.assertEqual(out["new"][0]["key"], A)
		# C and B are not listed, so their 1000 is what the listed drivers leave unexplained
		self.assertEqual(out["other_change"], 1000)

	def test_no_change_has_no_shares(self):
		out = self.compare(previous=self.current)
		self.assertEqual(out["change"], 0)
		self.assertEqual((out["drivers_up"], out["drivers_down"], out["new"], out["lost"]), ([], [], [], []))
		self.assertEqual(out["change_pct"], 0)

	def test_a_basis_for_each_period(self):
		out = self.compare()
		for key, period in (("basis_current", self.current), ("basis_previous", self.previous)):
			basis = out[key]
			self.assertEqual(basis["doctype"], "Sales Invoice")
			self.assertTrue(basis["submitted_only"])
			self.assertTrue(any(period["from"] in f and period["to"] in f for f in basis["filters"]))
			self.assertTrue(basis["open"].startswith("/app/sales-invoice?"))
		self.assertTrue(any("Customer is one of" in f for f in out["basis_current"]["filters"]))

	def test_mistakes_are_explained(self):
		with self.assertRaisesRegex(ToolError, "doctype must be one of"):
			self.compare(doctype="Delivery Note")
		with self.assertRaisesRegex(ToolError, "by must be one of supplier"):
			self.compare("customer", doctype="Purchase Invoice")
		with self.assertRaisesRegex(ToolError, "not available by item_group"):
			self.compare("item_group", measure="base_grand_total")
		with self.assertRaisesRegex(ToolError, "measure must be one of"):
			self.compare(measure="grand_total")
		with self.assertRaisesRegex(ToolError, "from is after to"):
			self.compare(current={"from": self.current["to"], "to": self.current["from"]})
		with self.assertRaisesRegex(ToolError, "must be an object"):
			self.compare(current={"from": self.current["from"]})
		with self.assertRaisesRegex(ToolError, "not on a child table"):
			self.compare(filters=[["Sales Invoice Item", "item_code", "=", ITEMS[0]]])

	def test_dimensions_come_from_the_link_fields(self):
		sales = compare_tools._dimensions("Sales Invoice")
		self.assertEqual(
			list(sales)[:6],
			["customer", "territory", "item_group", "item_code", "sales_person", "cost_center"],
		)
		self.assertIn("project", sales)
		self.assertEqual(sales["item_code"]["child"], "items")
		self.assertIsNone(sales["customer"]["child"])
		self.assertNotIn("company", sales)
		self.assertNotIn("customer", compare_tools._dimensions("Purchase Invoice"))
		self.assertIn("supplier", compare_tools._dimensions("Purchase Order"))
		# any other Link field works too: the warehouse of the item rows
		self.assertEqual(self.compare("warehouse")["by"], "warehouse")

	def test_a_user_who_cannot_read_invoices_is_refused(self):
		frappe.set_user(USER)
		with self.assertRaises(ToolError):
			self.compare()

	def test_other_documents_are_supported(self):
		for doctype, by in (
			("Sales Order", "customer"),
			("Purchase Order", "supplier"),
			("Purchase Invoice", "item_code"),
		):
			out = call_tool(
				"compare_periods",
				{"doctype": doctype, "by": by, "company": self.company, "current": self.current},
			)
			self.assertEqual(out["doctype"], doctype)
			self.assertIn("total", out["current"])
