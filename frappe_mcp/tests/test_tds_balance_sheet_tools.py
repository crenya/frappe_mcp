"""explain_tds against a seeded payroll period, Income Tax Slab, assignment and slips, and explain_balance_sheet
with a seeded unbalanced voucher (as a before/after delta). Skipped without ERPNext / HRMS or a Company."""

import unittest
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, add_months, get_first_day, get_last_day, today

from frappe_mcp import tds_tools
from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

SLAB = "_mcp Explain Tax Slab"


def _company():
	if frappe.db.exists("Company", "EXTRA APPAREL STORE"):
		return "EXTRA APPAREL STORE"
	rows = frappe.get_all("Company", pluck="name", order_by="creation asc", limit=1)
	return rows[0] if rows else None


def _insert(doc, docstatus=1):
	doc.set_new_name()
	doc.docstatus = docstatus
	doc.db_insert()
	for row in doc.get_all_children():
		row.parent = doc.name
		row.db_insert()
	return doc.name


class TestExplainTds(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if "hrms" not in frappe.get_installed_apps():
			raise unittest.SkipTest("HRMS is not installed")
		frappe.set_user("Administrator")
		cls.company = _company()
		if not cls.company:
			raise unittest.SkipTest("needs a Company")
		cls.currency = frappe.get_cached_value("Company", cls.company, "default_currency")
		month = get_first_day(today())
		start = add_months(month, -1)
		_insert(
			frappe.get_doc(
				{
					"doctype": "Payroll Period",
					"name": f"_mcp Explain Period {frappe.generate_hash(length=4)}",
					"company": cls.company,
					"start_date": start,
					"end_date": add_days(add_months(start, 12), -1),
				}
			),
			docstatus=0,
		)
		cls.slab = _insert(
			frappe.get_doc(
				{
					"doctype": "Income Tax Slab",
					"name": SLAB + " " + frappe.generate_hash(length=4),
					"effective_from": add_months(start, -12),
					"company": cls.company,
					"currency": cls.currency,
					"slabs": [
						{"from_amount": 0, "to_amount": 300000, "percent_deduction": 0},
						{"from_amount": 300000, "to_amount": 700000, "percent_deduction": 5},
						{"from_amount": 700000, "to_amount": 0, "percent_deduction": 10},
					],
					"other_taxes_and_charges": [{"description": "Cess", "percent": 4}],
				}
			)
		)
		emp = frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": "MCP Tax",
				"last_name": frappe.generate_hash(length=6),
				"company": cls.company,
				"gender": frappe.db.get_value("Gender", {}) or "Male",
				"date_of_birth": "1990-01-01",
				"date_of_joining": add_months(start, -24),
				"status": "Active",
			}
		)
		emp.flags.ignore_mandatory = True
		emp.insert()
		cls.employee = emp.name
		_insert(
			frappe.get_doc(
				{
					"doctype": "Salary Structure Assignment",
					"employee": cls.employee,
					"company": cls.company,
					"salary_structure": "_mcp structure",
					"from_date": start,
					"base": 75000,
					"income_tax_slab": cls.slab,
					"currency": cls.currency,
				}
			)
		)
		tax = {"salary_component": "_mcp TDS", "abbr": "TDS", "variable_based_on_taxable_salary": 1}
		# last month: no tax yet, a lower projection
		_insert(
			frappe.get_doc(
				{
					"doctype": "Salary Slip",
					"employee": cls.employee,
					"company": cls.company,
					"currency": cls.currency,
					"start_date": start,
					"end_date": get_last_day(start),
					"posting_date": get_last_day(start),
					"annual_taxable_amount": 800000,
					"current_month_income_tax": 0,
					"deductions": [{**tax, "amount": 0, "default_amount": 0}],
				}
			)
		)
		# this month: 900,000 taxable -> 20,000.05 + 20,000.10 + 4% cess = 41,600.16 for the year, 11 periods left
		this_month = round(41600.16 / 11, 2)
		cls.slip = _insert(
			frappe.get_doc(
				{
					"doctype": "Salary Slip",
					"employee": cls.employee,
					"company": cls.company,
					"currency": cls.currency,
					"start_date": month,
					"end_date": get_last_day(month),
					"posting_date": get_last_day(month),
					"ctc": 900000,
					"total_earnings": 900000,
					"annual_taxable_amount": 900000,
					"current_month_income_tax": this_month,
					"income_tax_deducted_till_date": this_month,
					"future_income_tax_deductions": round(41600.16 - this_month, 2),
					"total_income_tax": 41600.16,
					"deductions": [{**tax, "amount": this_month, "default_amount": this_month}],
				}
			)
		)
		cls.this_month = this_month

	def setUp(self):
		frappe.set_user("Administrator")

	def _explain(self):
		with patch("frappe_mcp.guards.has_payroll_access", return_value=True):
			return call_tool("explain_tds", {"salary_slip": self.slip})

	def test_slabs_and_cess(self):
		r = self._explain()
		self.assertEqual(r["income_tax_slab"]["name"], self.slab)
		# HRMS 16.62 taxes exactly to - from in each slab; before that, one rupee more
		old = tds_tools._counts_first_rupee()
		self.assertEqual(
			[s["tax"] for s in r["income_tax_slab"]["slabs"]],
			[0, 20000.05, 20000.1] if old else [0, 20000, 20000],
		)
		self.assertAlmostEqual(r["income_tax_slab"]["tax_for_year"], 41600.16 if old else 41600, places=2)
		self.assertEqual(r["this_slip"], self.this_month)
		self.assertIn("/ 11 period(s) left", " ".join(r["steps"]))

	def test_slab_lines_add_up_to_hrms(self):
		# slabs written 0-250000, 250001-500000 as well as 0-250000, 250000-500000, at the edges too
		for gap in (0, 1):
			slab = frappe._dict(
				tax_relief_limit=0,
				other_taxes_and_charges=[],
				slabs=[
					frappe._dict(from_amount=0, to_amount=250000, percent_deduction=0, condition=""),
					frappe._dict(
						from_amount=250000 + gap, to_amount=500000, percent_deduction=5, condition=""
					),
					frappe._dict(from_amount=500000 + gap, to_amount=0, percent_deduction=20, condition=""),
				],
			)
			for annual in (100000, 250000, 250001, 300000, 500000, 500001, 812345.67):
				official, _other = tds_tools._slab_function()(annual, slab, None, frappe._dict())
				_lines, tax, _skipped = tds_tools._slab_lines(slab, annual)
				self.assertAlmostEqual(tax, official, places=2, msg=f"{gap} {annual}")

	def test_causes(self):
		causes = {c["cause"] for c in self._explain()["causes"]}
		self.assertIn("projection_changed", causes)
		self.assertIn("catch_up", causes)

	def _explain_with(self, **args):
		with patch("frappe_mcp.guards.has_payroll_access", return_value=True):
			return call_tool("explain_tds", {"salary_slip": self.slip, **args})

	def test_forecast_spreads_what_is_left(self):
		r = self._explain()
		# the period runs 12 months from last month: 10 periods remain after this slip
		self.assertEqual(len(r["forecast"]), 10)
		self.assertAlmostEqual(sum(f["tds"] for f in r["forecast"]), r["still_to_deduct"], places=2)
		self.assertIn("Forecast: 10 more period(s)", " ".join(r["steps"]))

	def test_what_if_bonus(self):
		r = self._explain_with(extra_income=100000)
		w = r["what_if"]
		# 1,000,000 taxable: 0 + 20,000.05 + 30,000.10, + 4% cess = 52,000.16 against 41,600.16
		old = tds_tools._counts_first_rupee()
		self.assertAlmostEqual(w["tax_for_year"], 52000.16 if old else 52000, places=2)
		self.assertAlmostEqual(w["change_in_tax"], 10400.0, places=2)
		self.assertAlmostEqual(w["still_to_deduct"], round(r["still_to_deduct"] + 10400.0, 2), places=2)
		self.assertAlmostEqual(w["per_period"], round(w["still_to_deduct"] / 10, 2), places=2)
		self.assertIn("bonus_full_tax", {c["cause"] for c in r["causes"]})

	def test_what_if_exemption_needs_a_slab_that_allows_it(self):
		r = self._explain_with(extra_exemption=150000)
		self.assertEqual(r["what_if"]["change_in_tax"], 0)
		self.assertIn("exemption_not_allowed", {c["cause"] for c in r["causes"]})
		frappe.db.set_value("Income Tax Slab", self.slab, "allow_tax_exemption", 1)
		frappe.clear_document_cache("Income Tax Slab", self.slab)
		r = self._explain_with(extra_exemption=150000)
		self.assertLess(r["what_if"]["change_in_tax"], 0)
		self.assertEqual(r["what_if"]["annual_taxable_amount"], 750000)

	def test_needs_payroll_access(self):
		with patch("frappe_mcp.guards.has_payroll_access", return_value=False):
			with self.assertRaises(ToolError):
				call_tool("explain_tds", {"salary_slip": self.slip})


class TestExplainBalanceSheet(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if "erpnext" not in frappe.get_installed_apps():
			raise unittest.SkipTest("ERPNext is not installed")
		frappe.set_user("Administrator")
		cls.company = _company()
		if not cls.company or not frappe.db.exists("GL Entry", {"company": cls.company}):
			raise unittest.SkipTest("needs a Company with ledger entries")

	def setUp(self):
		frappe.set_user("Administrator")

	def test_unbalanced_voucher_is_found(self):
		before = call_tool("explain_balance_sheet", {"company": self.company})
		account = frappe.db.get_value(
			"Account", {"company": self.company, "is_group": 0, "root_type": "Asset", "account_type": "Cash"}
		) or frappe.db.get_value("Account", {"company": self.company, "is_group": 0, "root_type": "Asset"})
		gle = frappe.get_doc(
			{
				"doctype": "GL Entry",
				"company": self.company,
				"account": account,
				"posting_date": today(),
				"debit": 123,
				"debit_in_account_currency": 123,
				"voucher_type": "Journal Entry",
				"voucher_no": "_mcp-JV-UNBALANCED",
				"cost_center": frappe.db.get_value("Cost Center", {"company": self.company, "is_group": 0}),
			}
		)
		gle.set_new_name()
		gle.docstatus = 1
		gle.db_insert()
		after = call_tool("explain_balance_sheet", {"company": self.company})
		self.assertAlmostEqual(after["assets"] - before["assets"], 123, places=2)
		self.assertAlmostEqual(after["difference"] - before["difference"], 123, places=2)
		cause = next(c for c in after["causes"] if c["cause"] == "unbalanced_vouchers")
		self.assertIn("_mcp-JV-UNBALANCED", [v["voucher_no"] for v in cause["vouchers"]])

	def test_figures_add_up(self):
		r = call_tool("explain_balance_sheet", {"company": self.company})
		self.assertAlmostEqual(
			r["assets"] - (r["liabilities"] + r["equity"] + r["provisional_profit"]),
			r["difference"],
			places=2,
		)
		self.assertAlmostEqual(r["provisional_profit"], r["income"] - r["expense"], places=2)
