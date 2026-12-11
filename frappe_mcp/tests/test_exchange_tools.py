"""explain_exchange_gain_loss: the period view against seeded postings in an isolated year, and the invoice view on a
company-currency invoice. Skipped when ERPNext is not installed or the company has no Exchange Gain/Loss account."""

import unittest
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

YEAR = ("2001-01-01", "2001-12-31")


def _company():
	if frappe.db.exists("Company", "EXTRA APPAREL STORE"):
		return "EXTRA APPAREL STORE"
	rows = frappe.get_all("Company", pluck="name", order_by="creation asc", limit=1)
	return rows[0] if rows else None


class TestExplainExchangeGainLoss(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if "erpnext" not in frappe.get_installed_apps():
			raise unittest.SkipTest("ERPNext is not installed")
		frappe.set_user("Administrator")
		cls.company = _company()
		cls.account = cls.company and frappe.get_cached_value(
			"Company", cls.company, "exchange_gain_loss_account"
		)
		if not cls.account:
			raise unittest.SkipTest("needs a Company with an Exchange Gain/Loss account")
		cost_center = frappe.db.get_value("Cost Center", {"company": cls.company, "is_group": 0})
		for voucher_type, subtype, no, debit, credit in (
			("Journal Entry", "Exchange Gain Or Loss", "_mcp-EXG-1", 0, 50),
			("Period Closing Voucher", None, "_mcp-PCV-1", 20, 0),
			("Journal Entry", "Journal Entry", "_mcp-JV-EXG", 0, 5),
		):
			gle = frappe.get_doc(
				{
					"doctype": "GL Entry",
					"company": cls.company,
					"account": cls.account,
					"posting_date": "2001-06-30",
					"debit": debit,
					"credit": credit,
					"debit_in_account_currency": debit,
					"credit_in_account_currency": credit,
					"voucher_type": voucher_type,
					"voucher_subtype": subtype,
					"voucher_no": no,
					"cost_center": cost_center,
				}
			)
			gle.set_new_name()
			gle.docstatus = 1
			gle.db_insert()

	def setUp(self):
		frappe.set_user("Administrator")

	def test_period_split_by_kind(self):
		r = call_tool(
			"explain_exchange_gain_loss", {"company": self.company, "from_date": YEAR[0], "to_date": YEAR[1]}
		)
		kinds = {k: v["amount"] for k, v in r["by_kind"].items()}
		self.assertEqual(kinds, {"realised_on_settlement": 50, "period_closing": -20, "other": 5})
		self.assertEqual(r["total"], 35)
		self.assertIn("manual_postings", [c["cause"] for c in r["causes"]])

	def test_company_currency_invoice_has_none(self):
		currency = frappe.get_cached_value("Company", self.company, "default_currency")
		name = frappe.db.get_value(
			"Sales Invoice",
			{
				"company": self.company,
				"docstatus": 1,
				"currency": currency,
				"party_account_currency": currency,
			},
		)
		if not name:
			self.skipTest("no submitted company-currency invoice")
		r = call_tool("explain_exchange_gain_loss", {"voucher_type": "Sales Invoice", "voucher_no": name})
		self.assertIn("same_currency", [c["cause"] for c in r["causes"]])
		self.assertEqual(r["realised_gain_loss"], 0)

	def test_payment_explains_only_readable_invoices(self):
		from frappe_mcp import exchange_tools

		refs = [frappe._dict(reference_doctype="Sales Invoice", reference_name="_mcp-SI-HIDDEN")]
		with (
			patch.object(exchange_tools, "check_doctype"),
			patch.object(exchange_tools.frappe.db, "exists", return_value=True),
			patch.object(exchange_tools.frappe, "get_all", return_value=refs),
			patch.object(
				exchange_tools.frappe,
				"has_permission",
				side_effect=lambda doctype, *a, **k: doctype == "Payment Entry",
			),
		):
			with self.assertRaisesRegex(ToolError, "No permission"):
				exchange_tools.explain_exchange_gain_loss(voucher_type="Payment Entry", voucher_no="_mcp-PE")

	def test_rejects_other_documents(self):
		with self.assertRaises(ToolError):
			call_tool("explain_exchange_gain_loss", {"voucher_type": "Delivery Note", "voucher_no": "x"})
