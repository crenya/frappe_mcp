"""explain_ar_vs_gl and explain_cannot_cancel against seeded documents (figures as before/after deltas, so the
site's own data does not matter). Skipped when ERPNext is not installed or there is no Company."""

import unittest

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, flt, today

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

CUSTOMER = "_mcp Explain Customer"
SERVICE = "_mcp Explain Service"
GROUP = "_mcp Explain Group"


def _company():
	if frappe.db.exists("Company", "EXTRA APPAREL STORE"):
		return "EXTRA APPAREL STORE"
	rows = frappe.get_all("Company", pluck="name", order_by="creation asc", limit=1)
	return rows[0] if rows else None


class _Seeded(FrappeTestCase):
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
		cls.cash = doc.default_cash_account or frappe.db.get_value(
			"Account", {"company": cls.company, "is_group": 0, "account_type": "Cash"}
		)
		cls.debtors = doc.default_receivable_account or frappe.db.get_value(
			"Account", {"company": cls.company, "is_group": 0, "account_type": "Receivable"}
		)
		if not frappe.db.exists("Item Group", GROUP):
			frappe.get_doc(
				{"doctype": "Item Group", "item_group_name": GROUP, "parent_item_group": "All Item Groups"}
			).insert()
		if not frappe.db.exists("Item", SERVICE):
			item = frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": SERVICE,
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

	def _invoice(self, amount=1000, submit=True):
		si = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": self.company,
				"customer": CUSTOMER,
				"posting_date": today(),
				"due_date": today(),
				"debit_to": self.debtors,
				"disable_rounded_total": 1,
				"items": [
					{
						"item_code": SERVICE,
						"qty": 1,
						"rate": amount,
						"income_account": self.income,
						"cost_center": self.cost_center,
					}
				],
			}
		)
		si.insert()
		if submit:
			si.submit()
		return si

	def _payment(self, si, amount):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

		pe = get_payment_entry("Sales Invoice", si.name, bank_account=self.cash)
		pe.reference_no = pe.reference_no or "MCP-TEST"
		pe.reference_date = today()
		pe.paid_amount = pe.received_amount = amount
		pe.references[0].allocated_amount = amount
		pe.insert()
		pe.submit()
		return pe


class TestExplainArVsGl(_Seeded):
	def _row(self, **args):
		r = call_tool("explain_ar_vs_gl", {"company": self.company, **args})
		return next(a for a in r["accounts"] if a["account"] == self.debtors)

	def test_journal_without_party_is_found(self):
		before = self._row()["difference"]
		gle = frappe.get_doc(
			{
				"doctype": "GL Entry",
				"company": self.company,
				"account": self.debtors,
				"posting_date": today(),
				"debit": 250,
				"debit_in_account_currency": 250,
				"voucher_type": "Journal Entry",
				"voucher_no": "_mcp-JV-NOPARTY",
				"cost_center": self.cost_center,
			}
		)
		gle.set_new_name()
		gle.docstatus = 1
		gle.db_insert()
		row = self._row()
		self.assertAlmostEqual(row["difference"] - before, 250, places=2)
		cause = next(c for c in row["causes"] if c["cause"] == "posted_without_party")
		self.assertIn("_mcp-JV-NOPARTY", [v["voucher_no"] for v in cause["vouchers"]])

	def test_missing_payment_ledger_rows_are_found(self):
		si = self._invoice(400)
		before = self._row(party=CUSTOMER)
		frappe.db.delete("Payment Ledger Entry", {"voucher_type": "Sales Invoice", "voucher_no": si.name})
		row = self._row(party=CUSTOMER)
		self.assertAlmostEqual(row["difference"] - before["difference"], 400, places=2)
		cause = next(c for c in row["causes"] if c["cause"] == "payment_ledger_differs")
		self.assertIn(si.name, [v["voucher_no"] for v in cause["vouchers"]])

	def test_party_balance_matches_when_clean(self):
		before = self._row(party=CUSTOMER)
		si = self._invoice(300)
		self._payment(si, 100)
		row = self._row(party=CUSTOMER)
		self.assertAlmostEqual(row["general_ledger"] - before["general_ledger"], 200, places=2)
		self.assertAlmostEqual(row["difference"], before["difference"], places=2)

	def test_rejects_other_party_types(self):
		with self.assertRaises(ToolError):
			call_tool("explain_ar_vs_gl", {"party_type": "Employee"})


class TestExplainCannotCancel(_Seeded):
	def _explain(self, doc):
		return call_tool("explain_cannot_cancel", {"doctype": doc.doctype, "name": doc.name})

	def _causes(self, r):
		return {c["cause"]: c for c in r["causes"]}

	def test_draft_has_nothing_to_cancel(self):
		r = self._explain(self._invoice(submit=False))
		self.assertFalse(r["can_cancel"])
		self.assertIn("not_submitted", self._causes(r))

	def test_nothing_blocks_a_plain_invoice(self):
		frappe.db.set_single_value("Accounts Settings", "unlink_payment_on_cancellation_of_invoice", 0)
		r = self._explain(self._invoice())
		self.assertEqual(r["causes"], [])
		self.assertTrue(r["can_cancel"])

	def test_linked_payment_blocks_unless_unlinked(self):
		si = self._invoice()
		pe = self._payment(si, 1000)
		frappe.db.set_single_value("Accounts Settings", "unlink_payment_on_cancellation_of_invoice", 0)
		r = self._explain(si)
		linked = self._causes(r)["linked_documents"]
		self.assertIn(pe.name, [d["name"] for d in linked["documents"]])
		self.assertIn("Unlink Payment", linked["detail"])
		frappe.db.set_single_value("Accounts Settings", "unlink_payment_on_cancellation_of_invoice", 1)
		r = self._explain(si)
		self.assertNotIn("linked_documents", self._causes(r))
		self.assertIn(pe.name, " ".join(r["notes"]))

	@staticmethod
	def _restore_frozen(value):
		frappe.db.delete("Singles", {"doctype": "Accounts Settings", "field": "acc_frozen_upto"})
		if value is not None:
			frappe.db.sql(
				"insert into tabSingles (doctype, field, value) values ('Accounts Settings', 'acc_frozen_upto', %s)",
				value,
			)

	def test_frozen_accounts(self):
		si = self._invoice()
		if frappe.get_meta("Company").has_field("accounts_frozen_till_date"):
			old = frappe.db.get_value("Company", self.company, "accounts_frozen_till_date")
			self.addCleanup(frappe.clear_document_cache, "Company", self.company)
			self.addCleanup(frappe.db.set_value, "Company", self.company, "accounts_frozen_till_date", old)
			frappe.db.set_value("Company", self.company, "accounts_frozen_till_date", add_days(today(), 1))
			frappe.db.set_value("Company", self.company, "role_allowed_for_frozen_entries", None)
			frappe.clear_document_cache("Company", self.company)
		else:
			# put back the raw row: writing None stores 0001-01-01, which ERPNext reads as a set date
			old = frappe.db.sql(
				"select value from tabSingles where doctype='Accounts Settings' and field='acc_frozen_upto'"
			)
			self.addCleanup(frappe.clear_document_cache, "Accounts Settings", "Accounts Settings")
			self.addCleanup(self._restore_frozen, old[0][0] if old else None)
			frappe.db.set_single_value("Accounts Settings", "acc_frozen_upto", add_days(today(), 1))
			frappe.db.set_single_value("Accounts Settings", "frozen_accounts_modifier", None)
			frappe.clear_document_cache("Accounts Settings", "Accounts Settings")
		self.assertIn("accounts_frozen", self._causes(self._explain(si)))

	def test_not_submittable(self):
		with self.assertRaises(ToolError):
			call_tool("explain_cannot_cancel", {"doctype": "Customer", "name": CUSTOMER})


class TestReceivablesAsOf(_Seeded):
	def test_invoices_dated_later_are_not_owed_yet(self):
		def owed():
			r = call_tool("receivables_summary", {"customer": CUSTOMER})
			return sum(flt(t.get("outstanding")) for t in r["totals_by_currency"].values())

		before = owed()
		si = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": self.company,
				"customer": CUSTOMER,
				"set_posting_time": 1,
				"posting_date": add_days(today(), 30),
				"due_date": add_days(today(), 30),
				"debit_to": self.debtors,
				"items": [
					{
						"item_code": SERVICE,
						"qty": 1,
						"rate": 777,
						"income_account": self.income,
						"cost_center": self.cost_center,
					}
				],
			}
		)
		si.insert()
		si.submit()
		self.assertAlmostEqual(owed(), before, places=2)
