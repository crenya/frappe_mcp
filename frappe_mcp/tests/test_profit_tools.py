"""explain_gross_profit against seeded documents: a stock item sold below its valuation and a service with and
without a purchase for the invoice's cost center. Skipped when ERPNext is not installed or there is no Company."""

import unittest

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import today

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

CUSTOMER = "_mcp Explain Customer"
SUPPLIER = "_mcp Explain Supplier"
STOCKED = "_mcp GP Stocked"
SERVICE = "_mcp GP Service"
UNBOUGHT = "_mcp GP Unbought Service"
GROUP = "_mcp Explain Group"


def _company():
	if frappe.db.exists("Company", "EXTRA APPAREL STORE"):
		return "EXTRA APPAREL STORE"
	rows = frappe.get_all("Company", pluck="name", order_by="creation asc", limit=1)
	return rows[0] if rows else None


def _item(code, stock):
	if frappe.db.exists("Item", code):
		return
	item = frappe.get_doc(
		{
			"doctype": "Item",
			"item_code": code,
			"item_group": GROUP,
			"stock_uom": "Nos",
			"is_stock_item": stock,
		}
	)
	if item.meta.has_field("gst_hsn_code") and frappe.db.table_exists("GST HSN Code"):
		item.gst_hsn_code = frappe.db.get_value("GST HSN Code", {"name": ["like", "9983%"]}) or (
			frappe.db.get_value("GST HSN Code", {})
		)
	item.insert()


class TestExplainGrossProfit(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if "erpnext" not in frappe.get_installed_apps():
			raise unittest.SkipTest("ERPNext is not installed")
		frappe.set_user("Administrator")
		cls.company = _company()
		if not cls.company:
			raise unittest.SkipTest("needs a Company")
		doc = frappe.get_cached_doc("Company", cls.company)
		cls.cost_center = doc.cost_center or frappe.db.get_value(
			"Cost Center", {"company": cls.company, "is_group": 0}
		)
		cls.income = doc.default_income_account or frappe.db.get_value(
			"Account", {"company": cls.company, "is_group": 0, "root_type": "Income"}
		)
		cls.expense = doc.default_expense_account or frappe.db.get_value(
			"Account", {"company": cls.company, "is_group": 0, "root_type": "Expense"}
		)
		cls.warehouse = frappe.db.get_value("Warehouse", {"company": cls.company, "is_group": 0})
		if not frappe.db.exists("Item Group", GROUP):
			frappe.get_doc(
				{"doctype": "Item Group", "item_group_name": GROUP, "parent_item_group": "All Item Groups"}
			).insert()
		_item(STOCKED, 1)
		_item(SERVICE, 0)
		_item(UNBOUGHT, 0)
		if not frappe.db.exists("Customer", CUSTOMER):
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": CUSTOMER,
					"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
				}
			).insert()
		if not frappe.db.exists("Supplier", SUPPLIER):
			frappe.get_doc(
				{
					"doctype": "Supplier",
					"supplier_name": SUPPLIER,
					"supplier_group": frappe.db.get_value("Supplier Group", {"is_group": 0}),
				}
			).insert()

	def setUp(self):
		frappe.set_user("Administrator")

	def _invoice(self, item_code, qty, rate, update_stock=0):
		si = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": self.company,
				"customer": CUSTOMER,
				"posting_date": today(),
				"due_date": today(),
				"update_stock": update_stock,
				"disable_rounded_total": 1,
				"items": [
					{
						"item_code": item_code,
						"qty": qty,
						"rate": rate,
						"income_account": self.income,
						"cost_center": self.cost_center,
						**({"warehouse": self.warehouse} if update_stock else {}),
					}
				],
			}
		)
		si.insert()
		si.submit()
		return si

	def _explain(self, si):
		return call_tool("explain_gross_profit", {"sales_invoice": si.name})

	def _causes(self, r):
		return {c["cause"]: c for c in r["causes"]}

	def test_stock_item_sold_below_its_valuation(self):
		se = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Receipt",
				"company": self.company,
				"items": [
					{
						"item_code": STOCKED,
						"qty": 10,
						"basic_rate": 100,
						"t_warehouse": self.warehouse,
						"cost_center": self.cost_center,
					}
				],
			}
		)
		se.insert()
		se.submit()
		r = self._explain(self._invoice(STOCKED, 2, 80, update_stock=1))
		item = r["items"][0]
		self.assertEqual(item["cost_source"], "stock_ledger")
		self.assertAlmostEqual(item["buying_amount"], 200, places=2)
		self.assertAlmostEqual(item["gross_profit"], -40, places=2)
		self.assertEqual(item["trace_cost_with"]["tool"], "explain_stock_rate")
		self.assertIn("sold_below_cost", self._causes(r))
		self.assertAlmostEqual(r["gross_profit"], -40, places=2)

	def test_service_without_purchase_has_zero_cost(self):
		r = self._explain(self._invoice(UNBOUGHT, 1, 500))
		item = r["items"][0]
		self.assertEqual(item["cost_source"], "last_purchase_rate")
		self.assertEqual(item["buying_amount"], 0)
		self.assertIn("cost center", self._causes(r)["zero_cost"]["detail"])

	def test_service_cost_is_the_last_purchase_for_the_cost_center(self):
		pi = frappe.get_doc(
			{
				"doctype": "Purchase Invoice",
				"company": self.company,
				"supplier": SUPPLIER,
				"posting_date": today(),
				"bill_no": "MCP-GP-1",
				"bill_date": today(),
				"items": [
					{
						"item_code": SERVICE,
						"qty": 1,
						"rate": 300,
						"expense_account": self.expense,
						"cost_center": self.cost_center,
					}
				],
			}
		)
		pi.flags.ignore_mandatory = True
		pi.insert()
		pi.submit()
		r = self._explain(self._invoice(SERVICE, 2, 500))
		item = r["items"][0]
		self.assertAlmostEqual(item["buying_rate"], 300, places=2)
		self.assertAlmostEqual(item["gross_profit"], 400, places=2)
		self.assertNotIn("zero_cost", self._causes(r))

	def test_draft_invoice(self):
		si = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": self.company,
				"customer": CUSTOMER,
				"due_date": today(),
				"items": [
					{
						"item_code": SERVICE,
						"qty": 1,
						"rate": 10,
						"income_account": self.income,
						"cost_center": self.cost_center,
					}
				],
			}
		).insert()
		with self.assertRaises(ToolError):
			self._explain(si)
