"""explain_tax against seeded draft Sales Invoices (a tax account that is not a GST account, so the figures are
the test's own). Skipped when ERPNext is not installed or there is no Company."""

import unittest
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import today

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

CUSTOMER = "_mcp Tax Customer"
TAXED = "_mcp Tax Item"
EXEMPT = "_mcp Tax Exempt Item"
GROUP = "_mcp Explain Group"
TAX_ACCOUNT = "_mcp Explain Tax"
ZERO = "_mcp Explain Zero"


def _company():
	if frappe.db.exists("Company", "EXTRA APPAREL STORE"):
		return "EXTRA APPAREL STORE"
	rows = frappe.get_all("Company", pluck="name", order_by="creation asc", limit=1)
	return rows[0] if rows else None


@unittest.skipUnless("erpnext" in frappe.get_installed_apps(), "ERPNext is not installed")
class TestExplainTax(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.company = _company()
		if not cls.company:
			raise unittest.SkipTest("needs a Company")
		company = frappe.get_cached_doc("Company", cls.company)
		cls.cost_center = company.cost_center or frappe.db.get_value(
			"Cost Center", {"company": cls.company, "is_group": 0}
		)
		cls.income = company.default_income_account or frappe.db.get_value(
			"Account", {"company": cls.company, "is_group": 0, "root_type": "Income"}
		)
		cls.account = frappe.db.get_value("Account", {"company": cls.company, "account_name": TAX_ACCOUNT})
		if not cls.account:
			parent = frappe.db.get_value(
				"Account",
				{"company": cls.company, "is_group": 1, "root_type": "Liability"},
				order_by="lft desc",
			)
			cls.account = (
				frappe.get_doc(
					{
						"doctype": "Account",
						"account_name": TAX_ACCOUNT,
						"company": cls.company,
						"parent_account": parent,
						"account_type": "Tax",
						"tax_rate": 10,
					}
				)
				.insert()
				.name
			)
		cls.zero = frappe.db.get_value("Item Tax Template", {"title": ZERO, "company": cls.company})
		if not cls.zero:
			template = frappe.get_doc(
				{
					"doctype": "Item Tax Template",
					"title": ZERO,
					"company": cls.company,
					"taxes": [{"tax_type": cls.account, "tax_rate": 0}],
				}
			)
			if template.meta.has_field("gst_treatment"):
				template.gst_treatment = "Exempted"
			cls.zero = template.insert().name
		if not frappe.db.exists("Item Group", GROUP):
			frappe.get_doc(
				{"doctype": "Item Group", "item_group_name": GROUP, "parent_item_group": "All Item Groups"}
			).insert()
		for code in (TAXED, EXEMPT):
			if frappe.db.exists("Item", code):
				continue
			item = frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": code,
					"item_group": GROUP,
					"stock_uom": "Nos",
					"is_stock_item": 0,
				}
			)
			if item.meta.has_field("gst_hsn_code") and frappe.db.table_exists("GST HSN Code"):
				item.gst_hsn_code = frappe.db.get_value("GST HSN Code", {"name": ["like", "9983%"]}) or (
					frappe.db.get_value("GST HSN Code", {})
				)
			item.insert()
		if not frappe.db.exists("Customer", CUSTOMER):
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": CUSTOMER,
					"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
				}
			).insert()

	def setUp(self):
		frappe.set_user("Administrator")

	def _invoice(self, items, taxes):
		si = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": self.company,
				"customer": CUSTOMER,
				"posting_date": today(),
				"due_date": today(),
				"disable_rounded_total": 1,
				"items": [
					{
						"item_code": code,
						"qty": 1,
						"rate": rate,
						"income_account": self.income,
						"cost_center": self.cost_center,
						**({"item_tax_template": template} if template else {}),
					}
					for code, rate, template in items
				],
				"taxes": [
					{
						"charge_type": "On Net Total",
						"account_head": self.account,
						"description": "VAT",
						"cost_center": self.cost_center,
						**tax,
					}
					for tax in taxes
				],
			}
		)
		si.flags.ignore_mandatory = True
		si.insert()
		return si

	def _explain(self, si):
		return call_tool("explain_tax", {"voucher_type": "Sales Invoice", "voucher_no": si.name})

	def _causes(self, r):
		return {c["cause"]: c for c in r["causes"]}

	def test_rate_on_net_total(self):
		si = self._invoice([(TAXED, 1000, None)], [{"rate": 10}])
		r = self._explain(si)
		row = r["tax_rows"][0]
		self.assertEqual(row["tax_amount"], 100)
		self.assertIn("10% of the net total", row["how"])
		self.assertIn("1,000.00", row["how"])
		self.assertEqual(r["grand_total"], 1100)
		self.assertNotIn("row_differs_from_items", self._causes(r))

	def test_item_tax_template_zero_rates_one_item(self):
		si = self._invoice([(TAXED, 1000, None), (EXEMPT, 500, self.zero)], [{"rate": 10}])
		r = self._explain(si)
		self.assertEqual(r["tax_rows"][0]["tax_amount"], 100)
		causes = self._causes(r)
		self.assertIn(ZERO, causes["item_tax_template"]["detail"])
		self.assertIn(EXEMPT, causes["item_not_taxed"]["detail"])
		self.assertIn("0% on", r["tax_rows"][0]["how"])

	def test_price_includes_tax(self):
		si = self._invoice([(TAXED, 1100, None)], [{"rate": 10, "included_in_print_rate": 1}])
		r = self._explain(si)
		self.assertEqual(r["net_total"], 1000)
		self.assertEqual(r["tax_rows"][0]["tax_amount"], 100)
		self.assertIn("1,100.00 / (1 + 10%) = 1,000.00", self._causes(r)["price_includes_tax"]["detail"])

	def test_previous_row_amount(self):
		si = self._invoice(
			[(TAXED, 1000, None)],
			[
				{"rate": 10},
				{"rate": 5, "charge_type": "On Previous Row Amount", "row_id": 1, "description": "Cess"},
			],
		)
		r = self._explain(si)
		# 5% of what row 1 came to (10% here, or an item-specific rate when ERPNext applies one)
		self.assertAlmostEqual(
			r["tax_rows"][1]["tax_amount"], round(r["tax_rows"][0]["tax_amount"] * 0.05, 2), places=2
		)
		self.assertIn("the tax of row 1", r["tax_rows"][1]["how"])

	def test_no_taxes(self):
		si = self._invoice([(TAXED, 1000, None)], [])
		r = self._explain(si)
		self.assertTrue({"no_taxes", "no_gst"} & set(self._causes(r)))

	def test_igst_on_intra_state(self):
		si = self._invoice([(TAXED, 1000, None)], [{"rate": 10}])
		if not si.meta.get_field("place_of_supply"):
			self.skipTest("India Compliance is not installed")
		with (
			patch("frappe_mcp.tax_tools._gst_accounts", return_value={self.account: ("igst", "Output")}),
			patch("frappe_mcp.tax_tools._inter_state", return_value=False),
		):
			r = self._explain(si)
		self.assertIn("igst_on_intra_state", self._causes(r))

	def test_unsupported_voucher_type(self):
		with self.assertRaises(ToolError):
			call_tool("explain_tax", {"voucher_type": "Journal Entry", "voucher_no": "x"})
