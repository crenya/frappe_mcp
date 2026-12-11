"""explain_outstanding and explain_stock_vs_gl against seeded documents (figures as before/after deltas, so the
site's own data does not matter). Skipped when ERPNext is not installed or there is no Company."""

import unittest

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import today

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

CUSTOMER = "_mcp Explain Customer"
SERVICE = "_mcp Explain Service"
STOCKED = "_mcp Explain Stocked"
GROUP = "_mcp Explain Group"


def _company():
	if frappe.db.exists("Company", "EXTRA APPAREL STORE"):
		return "EXTRA APPAREL STORE"
	rows = frappe.get_all("Company", pluck="name", order_by="creation asc", limit=1)
	return rows[0] if rows else None


def _leaf(company, **filters):
	return frappe.db.get_value("Account", {"company": company, "is_group": 0, **filters})


@unittest.skipUnless("erpnext" in frappe.get_installed_apps(), "ERPNext is not installed")
class TestExplainOutstanding(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.company = _company()
		if not cls.company:
			raise unittest.SkipTest("needs a Company")
		doc = frappe.get_cached_doc("Company", cls.company)
		cls.cost_center = doc.cost_center or frappe.db.get_value(
			"Cost Center", {"company": cls.company, "is_group": 0}
		)
		cls.income = doc.default_income_account or _leaf(cls.company, root_type="Income")
		cls.cash = doc.default_cash_account or _leaf(cls.company, account_type="Cash")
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

	def _invoice(self, amount=1000):
		si = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": self.company,
				"customer": CUSTOMER,
				"posting_date": today(),
				"due_date": today(),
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
		si.disable_rounded_total = 1
		si.insert()
		si.submit()
		return si

	def _payment(self, si, amount, linked=True, submit=True):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

		pe = get_payment_entry("Sales Invoice", si.name, bank_account=self.cash)
		pe.reference_no = pe.reference_no or "MCP-TEST"
		pe.reference_date = today()
		pe.paid_amount = pe.received_amount = amount
		if linked:
			pe.references[0].allocated_amount = amount
		else:
			pe.references = []
		pe.insert()
		if submit:
			pe.submit()
		return pe

	def _explain(self, si):
		return call_tool("explain_outstanding", {"voucher_type": "Sales Invoice", "voucher_no": si.name})

	def _causes(self, result):
		return [c["cause"] for c in result["causes"]]

	def test_payment_not_linked_to_the_invoice(self):
		si = self._invoice()
		pe = self._payment(si, 1000, linked=False)
		r = self._explain(si)
		self.assertEqual(r["outstanding"], 1000)
		self.assertIn("payment_not_linked", self._causes(r))
		linked = next(c for c in r["causes"] if c["cause"] == "payment_not_linked")
		self.assertIn(pe.name, [v["voucher_no"] for v in linked["vouchers"]])
		self.assertIn("payment-reconciliation", linked["link"])

	def test_partly_paid_shows_running_outstanding_and_residue(self):
		si = self._invoice()
		pe = self._payment(si, 999.99)
		r = self._explain(si)
		self.assertEqual(r["outstanding"], 0.01)
		self.assertEqual([m["voucher_no"] for m in r["movements"]], [si.name, pe.name])
		self.assertEqual(r["movements"][-1]["outstanding_after"], 0.01)
		self.assertIn("rounding_residue", self._causes(r))
		self.assertIn("-999.99", " ".join(r["steps"]))

	def test_draft_payment(self):
		si = self._invoice()
		pe = self._payment(si, 1000, submit=False)
		r = self._explain(si)
		draft = next(c for c in r["causes"] if c["cause"] == "payment_in_draft")
		self.assertEqual(draft["vouchers"], [pe.name])

	def test_paid_in_full_has_no_cause(self):
		si = self._invoice()
		self._payment(si, 1000)
		r = self._explain(si)
		self.assertEqual(r["outstanding"], 0)
		self.assertEqual(r["causes"], [])

	def test_stored_outstanding_out_of_date(self):
		si = self._invoice()
		frappe.db.set_value("Sales Invoice", si.name, "outstanding_amount", 500)
		r = self._explain(si)
		self.assertEqual(r["stored_outstanding"], 500)
		self.assertIn("stored_outstanding_out_of_date", self._causes(r))

	def test_only_submitted_invoices(self):
		with self.assertRaises(ToolError):
			call_tool("explain_outstanding", {"voucher_type": "Journal Entry", "voucher_no": "x"})
		si = frappe.copy_doc(self._invoice())
		si.docstatus = 0
		si.insert()
		with self.assertRaises(ToolError):
			self._explain(si)

	def test_needs_permission(self):
		si = self._invoice()
		frappe.set_user("Guest")
		with self.assertRaises((ToolError, frappe.PermissionError)):
			self._explain(si)


@unittest.skipUnless("erpnext" in frappe.get_installed_apps(), "ERPNext is not installed")
class TestExplainStockVsGL(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.company = _company()
		if not cls.company:
			raise unittest.SkipTest("needs a Company")
		if not frappe.get_cached_value("Company", cls.company, "enable_perpetual_inventory"):
			raise unittest.SkipTest("perpetual inventory is off")
		doc = frappe.get_cached_doc("Company", cls.company)
		cls.cost_center = doc.cost_center or frappe.db.get_value(
			"Cost Center", {"company": cls.company, "is_group": 0}
		)
		cls.warehouse = frappe.db.get_value("Warehouse", {"company": cls.company, "is_group": 0})
		from erpnext.stock import get_warehouse_account_map

		cls.account = get_warehouse_account_map(cls.company)[cls.warehouse].account
		cls.expense = doc.stock_adjustment_account or _leaf(cls.company, root_type="Expense")
		if not frappe.db.exists("Item Group", GROUP):
			frappe.get_doc(
				{"doctype": "Item Group", "item_group_name": GROUP, "parent_item_group": "All Item Groups"}
			).insert()
		if not frappe.db.exists("Item", STOCKED):
			item = frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": STOCKED,
					"item_group": GROUP,
					"stock_uom": "Nos",
					"is_stock_item": 1,
				}
			)
			if item.meta.has_field("gst_hsn_code") and frappe.db.table_exists("GST HSN Code"):
				item.gst_hsn_code = frappe.db.get_value("GST HSN Code", {})
			item.insert()

	def setUp(self):
		frappe.set_user("Administrator")

	def _row(self, **args):
		r = call_tool("explain_stock_vs_gl", {"company": self.company, "warehouse": self.warehouse, **args})
		return r, next(a for a in r["accounts"] if a["account"] == self.account)

	def test_manual_journal_on_stock_account_is_named(self):
		_r, before = self._row()
		se = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Receipt",
				"company": self.company,
				"items": [
					{
						"item_code": STOCKED,
						"qty": 10,
						"basic_rate": 100,
						"t_warehouse": self.warehouse,
						"cost_center": self.cost_center,
					}
				],
			}
		)
		se.insert()
		se.submit()
		_r, after_receipt = self._row()
		# a stock movement keeps both sides together
		self.assertAlmostEqual(after_receipt["difference"], before["difference"], places=2)
		je = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": self.company,
				"posting_date": today(),
				"accounts": [
					{
						"account": self.account,
						"debit_in_account_currency": 250,
						"cost_center": self.cost_center,
					},
					{
						"account": self.expense,
						"credit_in_account_currency": 250,
						"cost_center": self.cost_center,
					},
				],
			}
		)
		je.flags.ignore_validate = False
		try:
			je.insert()
			je.submit()
		except frappe.ValidationError as e:
			# ERPNext v16 refuses manual journal entries on a stock account unless the balances agree
			if "can only be updated via Stock Transactions" in str(e):
				self.skipTest("this ERPNext refuses manual journal entries on stock accounts")
			raise
		r, after = self._row()
		self.assertAlmostEqual(after["difference"] - before["difference"], 250, places=2)
		found = next(v for v in after["vouchers"] if v["voucher_no"] == je.name)
		self.assertEqual(found["difference"], 250)
		self.assertIn("without moving any stock", found["why"])
		self.assertNotIn(se.name, [v["voucher_no"] for v in after["vouchers"]])
		self.assertIn("Stock and Account Value Comparison", r["check_in_erpnext"]["comparison_report"])

	def test_stock_account_no_warehouse_uses(self):
		from erpnext.stock import get_warehouse_account_map

		default = frappe.get_cached_value("Company", self.company, "default_inventory_account")
		used = {w.account for w in get_warehouse_account_map(self.company).values() if not w.is_group}
		if not default or default in used:
			self.skipTest("the default inventory account is used by a warehouse")
		je = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": self.company,
				"posting_date": today(),
				"accounts": [
					{"account": default, "debit_in_account_currency": 75, "cost_center": self.cost_center},
					{
						"account": self.expense,
						"credit_in_account_currency": 75,
						"cost_center": self.cost_center,
					},
				],
			}
		)
		je.insert()
		je.submit()
		r = call_tool("explain_stock_vs_gl", {"company": self.company})
		row = next(a for a in r["accounts"] if a["account"] == default)
		self.assertTrue(row["no_warehouse"])
		self.assertIn(je.name, [v["voucher_no"] for v in row["vouchers"]])
		self.assertIn("no warehouse posts to it", " ".join(r["steps"]))
