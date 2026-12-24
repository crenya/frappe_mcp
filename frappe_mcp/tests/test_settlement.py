"""A bank line and the bill behind it: what an accountant checks, as the tools report it."""

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, flt, getdate, today

from frappe_mcp import settlement
from frappe_mcp.tests import test_explain_tools as base
from frappe_mcp.tools import call_tool

SUPPLIER = "S K Mcptest Electronics Pvt Ltd"
NARRATION = "INB/NEFT/AXODH35023335840/S K MCPTEST ELECTRONICS/KERALA GRAMEENA BANK"


class TestNames(FrappeTestCase):
	def _find(self, narration, money_in=False, own="OURS"):
		rows = [
			("Supplier", "S1", "S K Electronics", settlement._compact("S K Electronics Pvt. Ltd.")),
			("Supplier", "S2", "Kerala Grameena Bank", settlement._compact("Kerala Grameena Bank")),
			("Customer", "C1", "Al Noor Trading", settlement._compact("Al Noor Trading LLC")),
			("Supplier", "S3", "Al Noor Trading", settlement._compact("Al Noor Trading LLC")),
			("Supplier", "S4", "Our own", "OURS"),
		]
		return settlement._find_party(narration, money_in, rows, own)

	def test_the_payee_not_its_bank(self):
		party, others = self._find("INB/NEFT/AXODH35/S K ELECTRONICS/KERALA GRAMEENA BANK")
		self.assertEqual(party["party"], "S1")
		self.assertEqual([o["party"] for o in others], ["S2"])

	def test_a_name_cut_short_by_the_bank(self):
		self.assertEqual(self._find("NEFT/AL NOOR TRA/HDFC")[0]["party"], "S3")
		self.assertEqual(self._find("NEFT/AL NOOR TRA/HDFC", money_in=True)[0]["party"], "C1")

	def test_nobody(self):
		self.assertEqual(self._find("CHARGES FOR DEC"), (None, []))
		self.assertEqual(self._find("TRANSFER OURS"), (None, []))


class TestSettlement(base.TestExplainOutstanding):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.expense = base._leaf(cls.company, root_type="Expense", account_type=["in", ["", None]]) or (
			base._leaf(cls.company, root_type="Expense")
		)
		if not frappe.db.exists("Supplier", {"supplier_name": SUPPLIER}):
			frappe.get_doc(
				{
					"doctype": "Supplier",
					"supplier_name": SUPPLIER,
					"supplier_group": frappe.db.get_value("Supplier Group", {"is_group": 0}),
				}
			).insert()
		cls.supplier = frappe.db.get_value("Supplier", {"supplier_name": SUPPLIER})

	def setUp(self):
		super().setUp()
		# each test starts from the same books: the bank narration means whatever they hold
		frappe.db.savepoint("settlement_test")
		self.day = add_days(getdate(today()), -3)
		frappe.db.set_single_value("MCP Settings", "allow_write", 1)
		frappe.db.set_single_value("MCP Settings", "write_mode", "Full")

	def tearDown(self):
		frappe.db.rollback(save_point="settlement_test")
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		super().tearDown()

	def _match(self, amount=14000, side="debit", reference=NARRATION):
		out = call_tool(
			"bank_reconciliation",
			{
				"action": "match",
				"account": self.cash,
				"statement_lines": [
					{"date": today(), "amount": amount, "type": side, "reference": reference}
				],
			},
		)
		self.assertIn(out["statement_lines_not_in_books"][0]["step"], out["steps"])
		return out

	def _line(self, *args, **kwargs):
		out = self._match(*args, **kwargs)
		line = out["statement_lines_not_in_books"][0]
		return {**line, "about": next(iter(out["parties"]), {})}

	def _bill(self, amount, submit=True):
		doc = call_tool(
			"create_document",
			{
				"doctype": "Purchase Invoice",
				"values": {
					"company": self.company,
					"supplier": self.supplier,
					"posting_date": today(),
					"bill_no": frappe.generate_hash(length=8),
					"bill_date": today(),
					"disable_rounded_total": 1,
					"items": [
						{
							"item_code": base.SERVICE,
							"qty": 1,
							"rate": amount,
							"amount": amount,
							"expense_account": self.expense,
							"cost_center": self.cost_center,
						}
					],
				},
			},
		)
		return (
			call_tool("submit_document", {"doctype": "Purchase Invoice", "name": doc["name"]})
			if submit
			else doc
		)

	def _pay(self, amount, bill=None):
		values = {
			"payment_type": "Pay",
			"company": self.company,
			"party_type": "Supplier",
			"party": self.supplier,
			"posting_date": add_days(today(), -20),
			"paid_from": self.cash,
			"paid_to": frappe.db.get_value("Company", self.company, "default_payable_account"),
			"paid_amount": amount,
			"received_amount": amount,
			"reference_no": "UTR1",
			"reference_date": today(),
		}
		if bill:
			return call_tool(
				"make_document",
				{
					"from_doctype": "Purchase Invoice",
					"from_name": bill,
					"to_doctype": "Payment Entry",
					"save": True,
					"values": {
						k: values[k] for k in ("paid_from", "reference_no", "reference_date", "posting_date")
					},
				},
			)["result"]
		return call_tool("create_document", {"doctype": "Payment Entry", "values": values})

	def test_missing_bill_comes_before_the_payment(self):
		line = self._line()
		self.assertEqual((line["party"], line["step"]), (self.supplier, "bill_missing"))
		old = self._bill(500)
		self._settle(old["name"], 500)
		self.assertEqual(self._line()["about"]["last_bill"]["items"][0]["item_code"], base.SERVICE)

	def _settle(self, bill, amount):
		pay = self._pay(amount, bill)
		call_tool("submit_document", {"doctype": "Payment Entry", "name": pay["name"]})

	def test_open_bill_is_named(self):
		bill = self._bill(14000)
		line = self._line()
		self.assertEqual(line["step"], "pay_invoice")
		self.assertEqual(line["invoice"], bill["name"])
		other = self._line(amount=9000)  # less than the open bill: part of it, or another bill
		self.assertEqual(other["step"], "choose_invoices")
		self.assertEqual(other["about"]["open_invoices"][0]["name"], bill["name"])

	def test_more_paid_than_all_open_bills_means_a_missing_bill(self):
		bill = self._bill(1890)
		line = self._line()
		self.assertEqual(line["step"], "bill_missing")
		self.assertEqual(line["about"]["open_invoices"][0]["name"], bill["name"])

	def _book(self, submit=True, **line):
		"""book_bank_lines with one line of three days ago; its result for that line."""
		row = {"date": str(self.day), "type": "debit", "reference": NARRATION, "amount": 14000, **line}
		out = call_tool("book_bank_lines", {"account": self.cash, "submit": submit, "statement_lines": [row]})
		return out["lines"][0]

	def _names(self, line, doctype):
		return [d["name"] for d in line.get("documents", []) if d["doctype"] == doctype]

	def test_one_call_books_the_bill_and_its_payment(self):
		done = self._book(bill_no="MCPT-881", item_name="Packing material", ledger=self.expense)
		self.assertEqual(done["result"], "booked", done)
		bill = frappe.get_doc("Purchase Invoice", self._names(done, "Purchase Invoice")[0])
		pay = frappe.get_doc("Payment Entry", self._names(done, "Payment Entry")[0])
		self.assertEqual((bill.docstatus, str(bill.posting_date), bill.status), (1, str(self.day), "Paid"))
		self.assertEqual(
			(bill.items[0].item_name, bill.items[0].expense_account), ("Packing material", self.expense)
		)
		self.assertEqual((pay.docstatus, pay.reference_no), (1, "AXODH35023335840"))
		self.assertEqual(pay.references[0].reference_name, bill.name)
		self.assertEqual(str(pay.clearance_date), str(self.day))
		# again: nothing new
		again = self._book(bill_no="MCPT-881", item_name="Packing material")
		self.assertEqual(again["result"], "already_booked", again)
		self.assertEqual(
			frappe.db.count("Purchase Invoice", {"supplier": self.supplier, "bill_no": "MCPT-881"}), 1
		)

	def test_no_bill_number_leaves_a_draft_and_asks_then_finishes_it(self):
		first = self._book()
		self.assertEqual(first["result"], "needs_answer", first)
		self.assertIn("bill number", first["question"])
		name = self._names(first, "Purchase Invoice")[0]
		self.assertFalse(frappe.db.get_value("Purchase Invoice", name, "bill_no"))
		self.assertEqual(self._names(self._book(), "Purchase Invoice"), [name])
		done = self._book(bill_no="MCPT-882", item_name="Boxes")
		self.assertEqual((done["result"], self._names(done, "Purchase Invoice")), ("booked", [name]), done)
		doc = frappe.get_doc("Purchase Invoice", name)
		self.assertEqual(
			(doc.docstatus, doc.items[0].item_name, flt(doc.outstanding_amount)), (1, "Boxes", 0)
		)

	def test_drafts_then_posted(self):
		self._bill(14000)
		draft = self._book(submit=False)
		self.assertEqual(draft["result"], "draft", draft)
		name = self._names(draft, "Payment Entry")
		done = self._book()
		self.assertEqual((done["result"], self._names(done, "Payment Entry")), ("booked", name), done)
		charge = self._book(submit=False, reference="SMS CHARGES QTR", amount=118.5)
		self.assertEqual(charge["result"], "draft", charge)
		je = self._names(charge, "Journal Entry")
		done = self._book(reference="SMS CHARGES QTR", amount=118.5)
		self.assertEqual(self._names(done, "Journal Entry"), je)
		doc = frappe.get_doc("Journal Entry", je[0])
		self.assertEqual(
			(doc.docstatus, doc.accounts[1].account, flt(doc.accounts[1].credit)), (1, self.cash, 118.5)
		)
		self.assertEqual(self._book(reference="SMS CHARGES QTR", amount=118.5)["result"], "already_booked")

	def test_two_equal_lines_are_two_payments(self):
		row = {"date": str(self.day), "type": "debit", "amount": 59}
		lines = [{**row, "reference": "SMS CHARGES A"}, {**row, "reference": "SMS CHARGES B"}]
		args = {"account": self.cash, "submit": True, "statement_lines": lines}
		made = [self._names(d, "Journal Entry")[0] for d in call_tool("book_bank_lines", args)["lines"]]
		self.assertEqual(len(set(made)), 2)
		again = call_tool("book_bank_lines", args)["lines"]
		self.assertEqual([d["result"] for d in again], ["already_booked"] * 2)

	def test_one_invoice_is_not_paid_twice(self):
		self._bill(14000)
		row = {"date": str(self.day), "type": "debit", "amount": 14000, "reference": NARRATION}
		out = call_tool(
			"bank_reconciliation", {"action": "match", "account": self.cash, "statement_lines": [row, row]}
		)
		steps = [d["step"] for d in out["statement_lines_not_in_books"]]
		self.assertEqual(steps, ["pay_invoice", "bill_missing"])

	def test_part_payment_and_advance_when_the_user_says_so(self):
		bill = self._bill(14000)["name"]
		self.assertEqual(self._book(amount=9000)["result"], "needs_answer")
		done = self._book(amount=9000, invoice=bill)
		self.assertEqual(done["result"], "booked", done)
		self.assertEqual(flt(frappe.db.get_value("Purchase Invoice", bill, "outstanding_amount")), 5000)
		done = self._book(amount=700, advance=True)
		self.assertEqual(done["result"], "booked", done)
		pay = self._names(done, "Payment Entry")[0]
		self.assertEqual(flt(frappe.db.get_value("Payment Entry", pay, "unallocated_amount")), 700)

	def test_payment_alone_gets_its_bill(self):
		"""The user's case in one call: the payment is there, the bill is not."""
		pay = self._pay(14000)["name"]
		call_tool("submit_document", {"doctype": "Payment Entry", "name": pay})
		self.assertEqual(self._book()["result"], "needs_answer")
		done = self._book(bill_no="MCPT-883", item_name="Cable")
		self.assertEqual(done["result"], "booked", done)
		self.assertFalse(self._names(done, "Payment Entry"))
		bill = self._names(done, "Purchase Invoice")[0]
		self.assertEqual(flt(frappe.db.get_value("Purchase Invoice", bill, "outstanding_amount")), 0)
		self.assertEqual(flt(frappe.db.get_value("Payment Entry", pay, "unallocated_amount")), 0)

	def test_a_bill_number_used_before_is_asked(self):
		bill = self._bill(300)["name"]
		number = frappe.db.get_value("Purchase Invoice", bill, "bill_no")
		done = self._book(bill_no=number)
		self.assertEqual(done["result"], "needs_answer")
		self.assertIn(bill, done["question"])

	def test_a_taxed_supplier_is_asked(self):
		self._settle(self._bill(500)["name"], 500)
		with patch.object(settlement, "_tax_expected", return_value=True):
			done = self._book(bill_no="MCPT-884")
		self.assertIn("tax", done["question"])
		self.assertNotIn("documents", done)

	def test_named_party_and_ledger(self):
		done = self._book(reference="UPI 88120011", amount=640, party=SUPPLIER, bill_no="MCPT-885")
		self.assertEqual((done["party"], done["result"]), (self.supplier, "booked"), done)
		self.assertEqual(self._book(reference="ZZQX VVKW", amount=12.34)["result"], "needs_answer")
		done = self._book(reference="ZZQX VVKW", amount=12.34, ledger=self.expense)
		self.assertEqual(done["result"], "booked", done)

	def test_drafts_only_makes_drafts(self):
		frappe.db.set_single_value("MCP Settings", "write_mode", "Drafts Only")
		done = self._book(bill_no="MCPT-886")
		self.assertEqual(done["result"], "draft", done)
		self.assertFalse(self._names(done, "Payment Entry"))

	def test_a_company_without_a_default_cost_center(self):
		frappe.db.set_value("Company", self.company, "cost_center", None)
		frappe.clear_document_cache("Company", self.company)
		self._bill(300)  # the ledger's last cost center
		try:
			done = self._book(reference="SMS CHARGES", amount=59, ledger=self.expense)
			self.assertEqual(done["result"], "booked", done)
			je = self._names(done, "Journal Entry")[0]
			self.assertEqual(frappe.get_doc("Journal Entry", je).accounts[0].cost_center, self.cost_center)
		finally:
			frappe.clear_document_cache("Company", self.company)

	def test_a_failed_line_does_not_stop_the_others(self):
		frappe.db.set_single_value("MCP Settings", "max_document_amount", 1000)
		rows = [
			{
				"date": str(self.day),
				"type": "debit",
				"amount": 14000,
				"reference": NARRATION,
				"bill_no": "X9",
			},
			{"date": str(self.day), "type": "debit", "amount": 59, "reference": "SMS CHARGES"},
		]
		out = call_tool("book_bank_lines", {"account": self.cash, "submit": True, "statement_lines": rows})
		self.assertEqual([d["result"] for d in out["lines"]], ["failed", "booked"], out)

	def test_the_same_bill_twice_is_said(self):
		frappe.db.set_single_value("Accounts Settings", "check_supplier_invoice_uniqueness", 0)
		first = self._bill(300)
		self.assertNotIn("settlement", first)
		again = call_tool(
			"create_document",
			{
				"doctype": "Purchase Invoice",
				"values": {
					"company": self.company,
					"supplier": self.supplier,
					"bill_no": frappe.db.get_value("Purchase Invoice", first["name"], "bill_no"),
					"items": [
						{
							"item_name": "Same",
							"qty": 1,
							"uom": "Nos",
							"rate": 300,
							"expense_account": self.expense,
						}
					],
				},
			},
		)
		self.assertEqual(again["settlement"]["same_bill_no"][0]["name"], first["name"])

	def test_drafts_only_is_said_before_trying(self):
		self.assertNotIn("drafts_only", self._match())
		frappe.db.set_single_value("MCP Settings", "write_mode", "Drafts Only")
		self.assertIn("drafts only", self._match()["drafts_only"])

	def test_the_only_bank_account_is_used(self):
		filters = {"account_type": "Bank", "is_group": 0, "disabled": 0, "company": self.company}
		banks = frappe.get_all("Account", filters=filters, pluck="name")
		args = {
			"action": "match",
			"company": self.company,
			"statement_lines": [{"date": today(), "amount": 5, "type": "debit", "reference": "X"}],
		}
		if not banks:
			parent = frappe.db.get_value("Account", self.cash, "parent_account")
			new = {"account_name": "Mcptest Bank", "parent_account": parent, "company": self.company}
			banks = [frappe.get_doc({"doctype": "Account", "account_type": "Bank", **new}).insert().name]
		frappe.db.set_value("Account", {"name": ["in", banks[1:]]}, "disabled", 1)
		self.assertEqual(call_tool("bank_reconciliation", args)["account"], banks[0])

	def test_payment_first_then_bill_then_allocate(self):
		"""The user's case: the payment is booked alone, then the bill; no second payment, nothing cancelled."""
		pay = self._pay(14000)
		self.assertIn("only an advance", pay["settlement"]["note"])
		call_tool("submit_document", {"doctype": "Payment Entry", "name": pay["name"]})
		line = self._line()
		self.assertEqual(line["step"], "already_paid_needs_invoice")
		self.assertEqual(line["voucher"], pay["name"])
		bill = self._bill(14000)
		self.assertEqual(bill["settlement"]["unallocated_payments"][0]["voucher_no"], pay["name"])
		done = call_tool(
			"allocate_payment",
			{
				"action": "allocate",
				"allocations": [
					{
						"payment_type": "Payment Entry",
						"payment_no": pay["name"],
						"invoice_type": "Purchase Invoice",
						"invoice_no": bill["name"],
					}
				],
			},
		)
		self.assertEqual(done["allocated"][0]["invoice_status"], "Paid")
		self.assertEqual(self._line()["step"], "already_booked")

	def test_a_payment_against_its_bill_needs_no_note(self):
		bill = self._bill(300)
		self.assertNotIn("settlement", self._pay(300, bill["name"]))

	def test_unknown_line_is_asked(self):
		line = self._line(reference="ZZQX 991 VVKW", amount=12.34)
		self.assertEqual(line["step"], "ask")

	def test_booked_the_same_way_before(self):
		je = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": self.company,
				"posting_date": add_days(today(), -30),
				"user_remark": "Mcptest quarterly locker rent",
				"accounts": [
					{"account": self.cash, "credit_in_account_currency": 77, "cost_center": self.cost_center},
					{
						"account": self.expense,
						"debit_in_account_currency": 77,
						"cost_center": self.cost_center,
					},
				],
			}
		).insert()
		je.submit()
		line = self._line(reference="MCPTEST QUARTERLY LOCKER RENT 4431", amount=80)
		self.assertEqual((line["step"], line["booked_before_as"]["voucher_no"]), ("same_as_before", je.name))
		self.assertIn(self.expense, line["booked_before_as"]["against"])

	def test_profile_says_how_the_company_books(self):
		self._bill(100)
		frappe.cache.delete_keys("frappe_mcp:site_profile:")
		profile = call_tool("site_profile", {})
		mine = next(b for b in profile["business"] if b["company"] == self.company)
		self.assertGreaterEqual(mine["purchases"]["invoices"], 1)
		self.assertTrue(mine["in_short"])
		self.assertEqual(flt(getdate(profile["as_of"]) == getdate(today())), 1)


# only its helpers are wanted here: its own tests run in test_explain_tools
for _name in [n for n in dir(base.TestExplainOutstanding) if n.startswith("test_")]:
	setattr(TestSettlement, _name, None)
