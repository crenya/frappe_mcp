"""Bank reconciliation through Bank Clearance: listing, matching statement lines, setting clearance dates."""

import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, formatdate, getdate, today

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

	def test_figures_say_where_they_come_from(self):
		day = str(self.t)
		one = call_tool(
			"bank_reconciliation",
			{"action": "entries", "account": self.bank, "from_date": day, "to_date": day},
		)["basis"]
		self.assertEqual(one["filters"], [f"Account: {self.bank}", formatdate(day)])
		url = urlparse(one["open"])
		self.assertEqual(url.path, "/app/query-report/General%20Ledger")
		query = {k: v[0] for k, v in parse_qs(url.query).items()}
		self.assertEqual(json.loads(query["account"]), [self.bank])
		self.assertEqual((query["company"], query["from_date"], query["to_date"]), (self.company, day, day))
		line = {"date": day, "amount": 1, "type": "credit"}
		matched = call_tool(
			"bank_reconciliation", {"action": "match", "account": self.bank, "statement_lines": [line]}
		)
		self.assertIn(self.bank, matched["basis"]["filters"][0])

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


IMPORT_BANK = "MCP Import Bank"
UNLINKED_BANK = "MCP Unlinked Bank"
ACCOUNT_NUMBER = "9876543210123"


class TestBankStatementImport(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.company = frappe.get_all("Company", pluck="name", order_by="creation asc", limit=1)[0]
		abbr = frappe.db.get_value("Company", cls.company, "abbr")
		cls.currency = frappe.db.get_value("Company", cls.company, "default_currency")
		group = frappe.db.get_value(
			"Account", {"company": cls.company, "account_type": "Bank", "is_group": 1}
		) or frappe.db.get_value("Account", {"company": cls.company, "root_type": "Asset", "is_group": 1})
		cls.ledger, cls.unlinked = f"{IMPORT_BANK} - {abbr}", f"{UNLINKED_BANK} - {abbr}"
		for name, full in ((IMPORT_BANK, cls.ledger), (UNLINKED_BANK, cls.unlinked)):
			if not frappe.db.exists("Account", full):
				frappe.get_doc(
					{
						"doctype": "Account",
						"account_name": name,
						"parent_account": group,
						"company": cls.company,
						"account_type": "Bank",
						"account_currency": cls.currency,
					}
				).insert()
		if not frappe.db.exists("Bank", "MCP Test Bank"):
			frappe.get_doc({"doctype": "Bank", "bank_name": "MCP Test Bank"}).insert()
		cls.bank_account = frappe.db.get_value("Bank Account", {"account": cls.ledger})
		if not cls.bank_account:
			cls.bank_account = (
				frappe.get_doc(
					{
						"doctype": "Bank Account",
						"account_name": "MCP Import Account",
						"bank": "MCP Test Bank",
						"account": cls.ledger,
						"is_company_account": 1,
						"company": cls.company,
						"bank_account_no": ACCOUNT_NUMBER,
					}
				)
				.insert()
				.name
			)
		cls.income = frappe.db.get_value(
			"Account", {"company": cls.company, "root_type": "Income", "is_group": 0}
		)
		cls.cost_center = frappe.db.get_value("Company", cls.company, "cost_center") or frappe.db.get_value(
			"Cost Center", {"company": cls.company, "is_group": 0}
		)
		cls.t = getdate(today())

	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.set_single_value("MCP Settings", "allow_write", 1)
		frappe.db.set_single_value("MCP Settings", "write_mode", "Full")
		names = frappe.get_all("Bank Transaction", {"bank_account": self.bank_account}, pluck="name")
		for name in names:
			frappe.db.delete("Bank Transaction Payments", {"parent": name})
			frappe.db.delete("Bank Transaction", {"name": name})
		for je in frappe.get_all(
			"Journal Entry Account", {"account": self.ledger}, pluck="parent", distinct=True
		):
			frappe.db.set_value("Journal Entry", je, "clearance_date", None)

	def lines(self):
		return [
			{
				"date": str(add_days(self.t, -2)),
				"amount": 700,
				"type": "credit",
				"reference": "UTR-700",
				"description": "NEFT from customer",
			},
			{
				"date": str(add_days(self.t, -1)),
				"amount": 123.45,
				"type": "debit",
				"reference": "CHQ 55",
				"description": "Cheque paid",
			},
			{"date": str(self.t), "amount": 42, "type": "debit", "description": "Bank charges"},
		]

	def run_import(self, **extra):
		return call_tool(
			"bank_statement_import",
			{"account": self.ledger, "statement_lines": self.lines(), **extra},
		)

	def journal(self, days, amount, side, ref):
		bank_row = {"account": self.ledger}
		bank_row["debit_in_account_currency" if side == "in" else "credit_in_account_currency"] = amount
		other = {"account": self.income, "cost_center": self.cost_center}
		other["credit_in_account_currency" if side == "in" else "debit_in_account_currency"] = amount
		je = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": self.company,
				"posting_date": add_days(self.t, days),
				"voucher_type": "Bank Entry",
				"cheque_no": ref,
				"cheque_date": add_days(self.t, days),
				"accounts": [bank_row, other],
			}
		).insert()
		je.submit()
		return je.name

	def test_import_creates_submitted_transactions(self):
		out = self.run_import()
		self.assertEqual(len(out["created"]), 3)
		self.assertEqual(out["skipped_duplicates"], [])
		self.assertTrue(out["submitted"])
		self.assertEqual(out["currency"], self.currency)
		first = frappe.get_doc("Bank Transaction", out["created"][0]["bank_transaction"])
		self.assertEqual((first.docstatus, first.status), (1, "Unreconciled"))
		self.assertEqual((first.deposit, first.withdrawal), (700, 0))
		self.assertEqual((first.reference_number, first.description), ("UTR-700", "NEFT from customer"))
		self.assertEqual((first.bank_account, first.company), (self.bank_account, self.company))
		second = frappe.get_doc("Bank Transaction", out["created"][1]["bank_transaction"])
		self.assertEqual((second.deposit, second.withdrawal), (0, 123.45))
		self.assertEqual(out["basis"]["doctype"], "Bank Transaction")
		self.assertEqual(out["basis"]["total"], 3)

	def test_output_holds_no_account_numbers(self):
		text = json.dumps(self.run_import(auto_match=True), default=str)
		self.assertNotIn(ACCOUNT_NUMBER, text)
		self.assertNotIn(self.bank_account, text)
		self.assertNotIn("MCP Import Account", text)

	def test_rerun_skips_duplicates(self):
		self.run_import()
		again = self.run_import()
		self.assertEqual(again["created"], [])
		self.assertEqual([s["line"] for s in again["skipped_duplicates"]], [1, 2, 3])
		self.assertTrue(all(s["existing_bank_transaction"] for s in again["skipped_duplicates"]))
		self.assertEqual(frappe.db.count("Bank Transaction", {"bank_account": self.bank_account}), 3)

	def test_identical_lines_are_each_kept_once(self):
		twin = {"date": str(self.t), "amount": 10, "type": "debit", "description": "ATM"}
		call_tool("bank_statement_import", {"account": self.ledger, "statement_lines": [twin, twin]})
		self.assertEqual(frappe.db.count("Bank Transaction", {"bank_account": self.bank_account}), 2)
		out = call_tool(
			"bank_statement_import", {"account": self.ledger, "statement_lines": [twin, twin, twin]}
		)
		self.assertEqual((len(out["created"]), len(out["skipped_duplicates"])), (1, 2))

	def test_same_amount_other_reference_is_not_a_duplicate(self):
		line = {"date": str(self.t), "amount": 10, "type": "credit", "reference": "A1"}
		call_tool("bank_statement_import", {"account": self.ledger, "statement_lines": [line]})
		out = call_tool(
			"bank_statement_import",
			{"account": self.ledger, "statement_lines": [{**line, "reference": "A2"}]},
		)
		self.assertEqual(len(out["created"]), 1)

	def test_drafts_only_saves_drafts(self):
		frappe.db.set_single_value("MCP Settings", "write_mode", "Drafts Only")
		out = self.run_import(auto_match=True)
		self.assertFalse(out["submitted"])
		self.assertIn("drafts", out["mode"])
		self.assertEqual([c["docstatus"] for c in out["created"]], [0, 0, 0])
		self.assertEqual(out["matched"], [])
		self.assertIn("draft", out["match_note"])

	def test_needs_a_bank_account(self):
		with self.assertRaises(ToolError) as e:
			call_tool("bank_statement_import", {"account": self.unlinked, "statement_lines": self.lines()})
		self.assertIn("Create a Bank Account for", str(e.exception))
		self.assertIn(self.unlinked, str(e.exception))

	def test_two_bank_accounts_are_refused(self):
		other = frappe.get_doc(
			{
				"doctype": "Bank Account",
				"account_name": "MCP Import Twin",
				"bank": "MCP Test Bank",
				"account": self.ledger,
				"is_company_account": 1,
				"company": self.company,
			}
		)
		other.flags.ignore_validate = True
		other.insert()
		try:
			with self.assertRaises(ToolError) as e:
				self.run_import()
			self.assertIn("More than one", str(e.exception))
		finally:
			frappe.delete_doc("Bank Account", other.name, force=True)

	def test_write_access_off_is_refused(self):
		frappe.db.set_single_value("MCP Settings", "allow_write", 0)
		with self.assertRaises(ToolError):
			self.run_import()
		self.assertEqual(frappe.db.count("Bank Transaction", {"bank_account": self.bank_account}), 0)

	def test_line_rules(self):
		with self.assertRaises(ToolError):
			call_tool(
				"bank_statement_import",
				{"account": self.ledger, "statement_lines": [{"date": str(self.t), "amount": 5}]},
			)
		with self.assertRaises(ToolError):
			call_tool(
				"bank_statement_import",
				{
					"account": self.ledger,
					"statement_lines": [{"date": str(self.t), "amount": 1, "type": "credit"}] * 501,
				},
			)
		with self.assertRaises(ToolError):
			self.run_import(currency="XYZ")

	def test_auto_match_reconciles_an_exact_pair_only(self):
		je = self.journal(-2, 700, "in", "UTR-700")
		near = self.journal(-1, 123.40, "out", "CHQ 55")  # 5 paise short: not exact
		out = self.run_import(auto_match=True)
		self.assertEqual([m["payment_entry"] for m in out["matched"]], [je])
		self.assertEqual(out["matched"][0]["status"], "Reconciled")
		self.assertEqual(out["matched"][0]["bank_transaction"], out["created"][0]["bank_transaction"])
		self.assertEqual([u["line"] for u in out["unmatched"]], [2, 3])
		self.assertIn("exactly", out["unmatched"][0]["reason"])
		self.assertEqual(
			str(frappe.db.get_value("Journal Entry", je, "clearance_date")), str(add_days(self.t, -2))
		)
		self.assertFalse(frappe.db.get_value("Journal Entry", near, "clearance_date"))
		bt = frappe.get_doc("Bank Transaction", out["matched"][0]["bank_transaction"])
		self.assertEqual((bt.status, bt.unallocated_amount), ("Reconciled", 0))
		self.assertEqual(bt.payment_entries[0].payment_entry, je)

	def test_without_auto_match_nothing_is_reconciled(self):
		je = self.journal(-2, 700, "in", "UTR-700")
		out = self.run_import()
		self.assertNotIn("matched", out)
		self.assertFalse(frappe.db.get_value("Journal Entry", je, "clearance_date"))
