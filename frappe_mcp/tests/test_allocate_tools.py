"""allocate_payment: linking submitted payments, advances and credit notes to invoices through Payment
Reconciliation. Skipped when ERPNext is not installed or there is no Company."""

import frappe
from frappe.utils import flt, today

from frappe_mcp.guards import ToolError
from frappe_mcp.tests import test_explain_tools as base
from frappe_mcp.tools import call_tool

OTHER = "_mcp Allocate Other"


class TestAllocatePayment(base.TestExplainOutstanding):
	def setUp(self):
		super().setUp()
		frappe.db.set_single_value("MCP Settings", "allow_write", 1)
		frappe.db.set_single_value("MCP Settings", "write_mode", "Full")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.set_single_value("MCP Settings", "write_mode", "Full")
		frappe.db.set_single_value("MCP Settings", "allow_write", 0)
		super().tearDown()

	def _pair(self, si, payment, amount=None, payment_type="Payment Entry"):
		row = {
			"payment_type": payment_type,
			"payment_no": payment,
			"invoice_type": "Sales Invoice",
			"invoice_no": si.name,
		}
		return {**row, "amount": amount} if amount is not None else row

	def _allocate(self, *rows, **kwargs):
		return call_tool("allocate_payment", {"action": "allocate", "allocations": list(rows), **kwargs})

	def _outstanding(self, si):
		return flt(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount"), 2)

	def test_list_from_the_invoice(self):
		si = self._invoice()
		pe = self._payment(si, 1000, linked=False)
		for start in (("Sales Invoice", si.name), ("Payment Entry", pe.name)):
			r = call_tool(
				"allocate_payment", {"action": "list", "voucher_type": start[0], "voucher_no": start[1]}
			)
			self.assertEqual(r["party"], si.customer)
			self.assertIn((pe.name, 1000), [(p["payment_no"], p["unallocated"]) for p in r["payments"]])
			self.assertIn((si.name, 1000), [(i["invoice_no"], i["outstanding"]) for i in r["invoices"]])
		self.assertEqual(self._outstanding(si), 1000)

	def test_allocate_in_full(self):
		si = self._invoice()
		pe = self._payment(si, 1000, linked=False)
		r = self._allocate(self._pair(si, pe.name))
		done = r["allocated"][0]
		self.assertEqual((done["allocated"], done["invoice_outstanding_after"]), (1000, 0))
		self.assertEqual(done["payment_unallocated_after"], 0)
		self.assertEqual(done["invoice_status"], "Paid")
		self.assertEqual(self._outstanding(si), 0)
		self.assertEqual(flt(frappe.db.get_value("Payment Entry", pe.name, "unallocated_amount")), 0)
		self.assertEqual(self._explain(si)["outstanding"], 0)

	def test_part_amount_and_one_payment_on_two_invoices(self):
		first, second = self._invoice(), self._invoice(500)
		pe = self._payment(first, 1000, linked=False)
		r = self._allocate(self._pair(first, pe.name, 600), self._pair(second, pe.name))
		self.assertEqual([d["allocated"] for d in r["allocated"]], [600, 400])
		self.assertEqual((self._outstanding(first), self._outstanding(second)), (400, 100))

	def test_too_much_changes_nothing(self):
		si = self._invoice()
		pe = self._payment(si, 1000, linked=False)
		with self.assertRaisesRegex(ToolError, "Cannot allocate"):
			self._allocate(self._pair(si, pe.name, 300), self._pair(si, pe.name, 900))
		self.assertEqual(self._outstanding(si), 1000)
		with self.assertRaises(ToolError):
			self._allocate(self._pair(si, pe.name, -5))

	def test_journal_entry_advance(self):
		si = self._invoice()
		je = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": self.company,
				"posting_date": today(),
				"accounts": [
					{
						"account": si.debit_to,
						"party_type": "Customer",
						"party": si.customer,
						"credit_in_account_currency": 700,
						"is_advance": "Yes",
						"cost_center": self.cost_center,
					},
					{
						"account": self.cash,
						"debit_in_account_currency": 700,
						"cost_center": self.cost_center,
					},
				],
			}
		).insert()
		je.submit()
		self._allocate(self._pair(si, je.name, payment_type="Journal Entry"))
		self.assertEqual(self._outstanding(si), 300)

	def test_credit_note(self):
		si, returned = self._invoice(), self._invoice(200)
		self._payment(returned, 200)
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return

		note = make_sales_return(returned.name)
		note.update_outstanding_for_self = 1
		note.insert()
		note.submit()
		self._allocate(self._pair(si, note.name, payment_type="Sales Invoice"))
		self.assertEqual(self._outstanding(si), 800)

	def test_another_party_is_refused(self):
		si = self._invoice()
		pe = self._payment(si, 1000, linked=False)
		if not frappe.db.exists("Customer", OTHER):
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": OTHER,
					"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
				}
			).insert()
		frappe.db.set_value("Payment Entry", pe.name, "party", OTHER)
		with self.assertRaisesRegex(ToolError, "only within one party"):
			self._allocate(self._pair(si, pe.name))

	def test_drafts_and_paid_invoices_are_refused(self):
		si = self._invoice()
		draft = self._payment(si, 1000, submit=False)
		with self.assertRaisesRegex(ToolError, "a draft"):
			self._allocate(self._pair(si, draft.name))
		loose = self._payment(si, 1000, linked=False)
		self._allocate(self._pair(si, loose.name))
		with self.assertRaisesRegex(ToolError, "nothing left"):
			self._allocate(self._pair(si, loose.name))

	def test_write_settings_and_permission(self):
		si = self._invoice()
		pe = self._payment(si, 1000, linked=False)
		frappe.db.set_single_value("MCP Settings", "write_mode", "Drafts Only")
		with self.assertRaisesRegex(ToolError, "drafts only"):
			self._allocate(self._pair(si, pe.name))
		frappe.db.set_single_value("MCP Settings", "write_mode", "Full")
		frappe.db.set_single_value("MCP Settings", "allow_write", 0)
		with self.assertRaisesRegex(ToolError, "Write access"):
			self._allocate(self._pair(si, pe.name))
		frappe.db.set_single_value("MCP Settings", "allow_write", 1)
		frappe.set_user("Guest")
		with self.assertRaises((ToolError, frappe.PermissionError)):
			self._allocate(self._pair(si, pe.name))
		frappe.set_user("Administrator")
		self.assertEqual(self._outstanding(si), 1000)


# only its helpers are wanted here: its own tests run in test_explain_tools
for _name in [n for n in dir(base.TestExplainOutstanding) if n.startswith("test_")]:
	setattr(TestAllocatePayment, _name, None)
