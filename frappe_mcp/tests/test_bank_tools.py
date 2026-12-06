"""Bank reconciliation through Bank Clearance: listing, matching statement lines, setting clearance dates."""

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate, today

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

BANK = "MCP Recon Bank"


class TestBankReconciliation(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.company = frappe.get_all("Company", pluck="name", order_by="creation asc", limit=1)[0]
		abbr = frappe.db.get_value("Company", cls.company, "abbr")
		currency = frappe.db.get_value("Company", cls.company, "default_currency")
		group = frappe.db.get_value(
			"Account", {"company": cls.company, "account_type": "Bank", "is_group": 1}
		) or frappe.db.get_value("Account", {"company": cls.company, "root_type": "Asset", "is_group": 1})
		cls.bank = f"{BANK} - {abbr}"
		if not frappe.db.exists("Account", cls.bank):
			frappe.get_doc(
				{
					"doctype": "Account",
					"account_name": BANK,
					"parent_account": group,
					"company": cls.company,
					"account_type": "Bank",
					"account_currency": currency,
				}
			).insert()
		cls.income = frappe.db.get_value(
			"Account", {"company": cls.company, "root_type": "Income", "is_group": 0}
		)
		cls.expense = frappe.db.get_value(
			"Account", {"company": cls.company, "root_type": "Expense", "is_group": 0}
		)
		cls.cost_center = frappe.db.get_value("Company", cls.company, "cost_center") or frappe.db.get_value(
			"Cost Center", {"company": cls.company, "is_group": 0}
		)
		t = getdate(today())
		cls.t = t
		cls.jes = []
		# money in 1,000.50 three days ago; money out 250 yesterday; money out 99 today (not on the statement)
		for days, amount, side, ref in (
			(-3, 1000.5, "in", "NEFT/ABC123"),
			(-1, 250, "out", "POS/SHOP/1"),
			(0, 99, "out", "CHQ 7"),
		):
			other = cls.income if side == "in" else cls.expense
			bank_row = {"account": cls.bank}
			bank_row["debit_in_account_currency" if side == "in" else "credit_in_account_currency"] = amount
			other_row = {"account": other, "cost_center": cls.cost_center}
			other_row["credit_in_account_currency" if side == "in" else "debit_in_account_currency"] = amount
			je = frappe.get_doc(
				{
					"doctype": "Journal Entry",
					"company": cls.company,
					"posting_date": add_days(t, days),
					"voucher_type": "Bank Entry",
					"cheque_no": ref,
					"cheque_date": add_days(t, days),
					"accounts": [bank_row, other_row],
				}
			).insert()
			je.submit()
			cls.jes.append(je.name)

	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.set_single_value("MCP Settings", "allow_write", 1)
		frappe.db.set_single_value("MCP Settings", "write_mode", "Full")

	def test_entries_lists_uncleared_with_signed_amounts(self):
		out = call_tool(
			"bank_reconciliation",
			{"action": "entries", "account": self.bank, "from_date": str(add_days(self.t, -5))},
		)
		mine = {e["payment_entry"]: e for e in out["entries"] if e["payment_entry"] in self.jes}
		self.assertEqual(len(mine), 3)
		self.assertEqual(mine[self.jes[0]]["amount"], 1000.5)
		self.assertEqual(mine[self.jes[1]]["amount"], -250)
		self.assertIsNone(mine[self.jes[0]]["clearance_date"])

	def test_account_by_part_of_its_name(self):
		out = call_tool("bank_reconciliation", {"action": "entries", "account": BANK})
		self.assertEqual(out["account"], self.bank)

	def test_not_a_bank_account(self):
		with self.assertRaises(ToolError):
			call_tool("bank_reconciliation", {"action": "entries", "account": self.income})

	def test_match_then_clear(self):
		lines = [
			{
				"date": str(add_days(self.t, -2)),
				"amount": 1000.5,
				"type": "credit",
				"reference": "NEFT/ABC123",
			},
			{"date": str(add_days(self.t, -1)), "amount": 250, "type": "debit", "reference": "POS/SHOP/1"},
			{"date": str(self.t), "amount": 42, "type": "debit", "reference": "BANK CHARGES"},
		]
		out = call_tool(
			"bank_reconciliation", {"action": "match", "account": self.bank, "statement_lines": lines}
		)
		matched = {m["payment_entry"]: m for m in out["matched"]}
		self.assertIn(self.jes[0], matched)
		self.assertIn(self.jes[1], matched)
		self.assertEqual(str(matched[self.jes[0]]["clearance_date"]), str(add_days(self.t, -2)))
		self.assertEqual([m["amount"] for m in out["statement_lines_not_in_books"]], [-42])
		self.assertIn(self.jes[2], [e["payment_entry"] for e in out["book_entries_not_on_statement"]])

		cleared = call_tool(
			"bank_reconciliation",
			{
				"action": "clear",
				"account": self.bank,
				"entries": [
					{
						"payment_document": m["payment_document"],
						"payment_entry": m["payment_entry"],
						"clearance_date": str(m["clearance_date"]),
					}
					for m in out["matched"]
				],
			},
		)
		self.assertEqual(len(cleared["cleared"]), 2)
		self.assertEqual(
			str(frappe.db.get_value("Journal Entry", self.jes[0], "clearance_date")),
			str(add_days(self.t, -2)),
		)
		# a cleared voucher no longer shows as uncleared
		again = call_tool(
			"bank_reconciliation",
			{"action": "entries", "account": self.bank, "from_date": str(add_days(self.t, -5))},
		)
		self.assertNotIn(self.jes[0], [e["payment_entry"] for e in again["entries"]])
		# and can be un-cleared
		call_tool(
			"bank_reconciliation",
			{
				"action": "clear",
				"account": self.bank,
				"entries": [{"payment_document": "Journal Entry", "payment_entry": self.jes[0]}],
			},
		)
		self.assertFalse(frappe.db.get_value("Journal Entry", self.jes[0], "clearance_date"))

	def test_clear_needs_write_access(self):
		frappe.db.set_single_value("MCP Settings", "allow_write", 0)
		with self.assertRaises(ToolError):
			call_tool(
				"bank_reconciliation",
				{
					"action": "clear",
					"account": self.bank,
					"entries": [
						{
							"payment_document": "Journal Entry",
							"payment_entry": self.jes[1],
							"clearance_date": str(self.t),
						}
					],
				},
			)

	def test_clear_refused_in_drafts_only(self):
		frappe.db.set_single_value("MCP Settings", "write_mode", "Drafts Only")
		with self.assertRaises(ToolError):
			call_tool(
				"bank_reconciliation",
				{
					"action": "clear",
					"account": self.bank,
					"entries": [
						{
							"payment_document": "Journal Entry",
							"payment_entry": self.jes[1],
							"clearance_date": str(self.t),
						}
					],
				},
			)

	def test_statement_line_needs_direction(self):
		with self.assertRaises(ToolError):
			call_tool(
				"bank_reconciliation",
				{
					"action": "match",
					"account": self.bank,
					"statement_lines": [{"date": str(self.t), "amount": 5}],
				},
			)

	def test_closing_difference(self):
		with patch("frappe_mcp.bank_tools._book_balance", return_value=500.0):
			out = call_tool(
				"bank_reconciliation",
				{
					"action": "match",
					"account": self.bank,
					"statement_lines": [{"date": str(self.t), "amount": 1, "type": "credit"}],
					"statement_closing": 480,
				},
			)
		self.assertEqual(out["difference_books_minus_statement"], 20.0)
