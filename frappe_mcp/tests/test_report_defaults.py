import unittest
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import report_defaults
from frappe_mcp.guards import ToolError
from frappe_mcp.tools import run_report

HAS_ERPNEXT = "erpnext" in frappe.get_installed_apps()


class TestReportDefaults(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")

	def test_given_filters_are_kept(self):
		with patch.object(
			report_defaults, "_fiscal_year", return_value=("2026-2027", "2026-04-01", "2027-03-31")
		):
			out = report_defaults.fill(
				"Profit and Loss Statement",
				{
					"company": "X",
					"period_start_date": "2026-04-01",
					"period_end_date": "2026-11-28",
					"periodicity": "Monthly",
				},
			)
		self.assertEqual(out["company"], "X")
		self.assertEqual(out["periodicity"], "Monthly")
		self.assertEqual(out["filter_based_on"], "Date Range")
		self.assertEqual(out["period_end_date"], "2026-11-28")

	def test_defaults_for_financial_and_ageing_reports(self):
		with patch.object(
			report_defaults, "_fiscal_year", return_value=("2026-2027", "2026-04-01", "2027-03-31")
		):
			bs = report_defaults.fill("Balance Sheet", {"company": "X"})
			ar = report_defaults.fill("Accounts Receivable", {"company": "X"})
		self.assertEqual(bs["filter_based_on"], "Fiscal Year")
		self.assertEqual(bs["from_fiscal_year"], "2026-2027")
		self.assertEqual(bs["periodicity"], "Yearly")
		self.assertEqual(bs["accumulated_values"], 1)
		self.assertEqual(ar["ageing_based_on"], "Due Date")
		self.assertEqual(ar["range"], "30, 60, 90, 120")

	def test_other_reports_untouched(self):
		self.assertEqual(report_defaults.fill("Stock Balance", {"item_code": "A"}), {"item_code": "A"})

	@unittest.skipUnless(HAS_ERPNEXT, "needs ERPNext's accounting reports")
	def test_profit_and_loss_runs_with_only_dates(self):
		company = frappe.db.get_value("Company", {}, "name")
		if not company:
			self.skipTest("no Company on this site")
		result = run_report(
			report_name="Profit and Loss Statement",
			filters={"company": company, "period_start_date": "2026-04-01", "period_end_date": "2026-11-28"},
			limit=5,
		)
		self.assertEqual(result["report_name"], "Profit and Loss Statement")

	@unittest.skipUnless(HAS_ERPNEXT, "needs ERPNext's accounting reports")
	def test_report_code_error_is_explained(self):
		company = frappe.db.get_value("Company", {}, "name")
		if not company:
			self.skipTest("no Company on this site")
		with patch("frappe.desk.query_report.run", side_effect=KeyError(None)):
			with self.assertRaisesRegex(ToolError, "needs a filter its form normally fills in"):
				run_report(report_name="Profit and Loss Statement", filters={"company": company}, limit=5)
