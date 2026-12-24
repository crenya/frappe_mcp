"""A bank line and the bill behind it: what an accountant checks, as the tools report it."""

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
		frappe.db.set_single_value("MCP Settings", "allow_write", 1)
		frappe.db.set_single_value("MCP Settings", "write_mode", "Full")

	def tearDown(self):
		frappe.db.rollback(save_point="settlement_test")
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		super().tearDown()

	def _line(self, amount=14000, side="debit", reference=NARRATION):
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
		line = out["statement_lines_not_in_books"][0]
		self.assertIn(line["step"], out["steps"])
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
		other = self._line(amount=9000)
		self.assertEqual(other["step"], "choose_invoices")
		self.assertEqual(other["about"]["open_invoices"][0]["name"], bill["name"])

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
