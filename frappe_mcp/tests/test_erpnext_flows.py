"""End-to-end ERPNext flows through the MCP tools, run as a real (non-Administrator) accounts user.

Skipped when ERPNext is not installed: the app itself never imports or depends on it. Uses the
company that erpnext.setup.utils.before_tests creates ("Wind Power LLC") and creates its own
customer, item and bank fixtures, all rolled back with the test class.
"""

import json
import unittest

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, flt, today

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

USER = "mcp-erpnext-accounts@example.com"
ROLES = ("Accounts User", "Accounts Manager", "Sales User")
CUSTOMER = "_mcp ERPNext Customer"
ITEM = "_mcp ERPNext Service"
BANK = "_mcp ERPNext Bank"
SUPPLIER = "_mcp ERPNext Supplier"
BANK_ACCOUNT_NAME = "_mcp Current"

SALES_ORDER_MODULE = "erpnext.selling.doctype.sales_order.sales_order"
PAYMENT_ENTRY_MODULE = "erpnext.accounts.doctype.payment_entry.payment_entry"
BANK_REC_MODULE = "erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool"


def _call(_tool, **args):
	return call_tool(_tool, args)


def _company():
	if frappe.db.exists("Company", "Wind Power LLC"):
		return "Wind Power LLC"
	return frappe.get_all("Company", pluck="name", order_by="creation asc", limit=1)[0]


@unittest.skipUnless("erpnext" in frappe.get_installed_apps(), "ERPNext is not installed")
class TestERPNextFlows(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.company = _company()
		company = frappe.get_cached_doc("Company", cls.company)
		cls.abbr = company.abbr
		cls.currency = company.default_currency
		cls.receivable = company.default_receivable_account
		cls.cost_center = company.cost_center
		cls.cash = company.default_cash_account or frappe.db.get_value(
			"Account", {"company": cls.company, "account_type": "Cash", "is_group": 0}
		)
		cls._make_user()
		cls._make_masters()

	@classmethod
	def _make_user(cls):
		if not frappe.db.exists("User", USER):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": USER,
					"first_name": "MCP Accounts",
					"send_welcome_email": 0,
				}
			).insert()
		user = frappe.get_doc("User", USER)
		user.add_roles(*ROLES)

	@classmethod
	def _make_masters(cls):
		if not frappe.db.exists("Customer", CUSTOMER):
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": CUSTOMER,
					"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
					"territory": frappe.db.get_value("Territory", {"is_group": 0}),
				}
			).insert()
		if not frappe.db.exists("Item", ITEM):
			item = frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": ITEM,
					"item_group": frappe.db.get_value("Item Group", {"is_group": 0}),
					"stock_uom": "Nos",
					"is_stock_item": 0,
				}
			)
			# regional apps (india_compliance) may require an HSN/SAC code on every item
			if item.meta.has_field("gst_hsn_code") and frappe.db.table_exists("GST HSN Code"):
				item.gst_hsn_code = frappe.db.get_value("GST HSN Code", {"name": ["like", "9983%"]}) or (
					frappe.db.get_value("GST HSN Code", {})
				)
			item.insert()

		# a bank ledger, a Bank and the company's Bank Account on that ledger
		bank_group = frappe.db.get_value(
			"Account", {"company": cls.company, "account_type": "Bank", "is_group": 1}
		)
		cls.bank_ledger = f"{BANK} - {cls.abbr}"
		if not frappe.db.exists("Account", cls.bank_ledger):
			frappe.get_doc(
				{
					"doctype": "Account",
					"account_name": BANK,
					"parent_account": bank_group,
					"company": cls.company,
					"account_type": "Bank",
					"account_currency": cls.currency,
				}
			).insert()
		if not frappe.db.exists("Bank", BANK):
			frappe.get_doc({"doctype": "Bank", "bank_name": BANK}).insert()
		cls.bank_account = frappe.db.get_value("Bank Account", {"account": cls.bank_ledger})
		if not cls.bank_account:
			cls.bank_account = (
				frappe.get_doc(
					{
						"doctype": "Bank Account",
						"account_name": BANK_ACCOUNT_NAME,
						"bank": BANK,
						"account": cls.bank_ledger,
						"company": cls.company,
						"is_company_account": 1,
					}
				)
				.insert()
				.name
			)

	def setUp(self):
		frappe.set_user("Administrator")
		settings = frappe.get_doc("MCP Settings")
		orig_allow = settings.allow_write
		orig_roles = [row.role for row in settings.get("write_allowed_roles") or []]
		self.addCleanup(self._settings, orig_allow, orig_roles)
		# writes on, and only for accounts users: proves the role path for a real user
		self._settings(1, ["Accounts User"])
		frappe.set_user(USER)
		self.addCleanup(frappe.set_user, "Administrator")

	def _settings(self, allow_write, roles):
		user = frappe.session.user
		frappe.set_user("Administrator")
		doc = frappe.get_doc("MCP Settings")
		doc.allow_write = allow_write
		doc.set("write_allowed_roles", [{"role": role} for role in roles])
		doc.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		frappe.set_user(user)

	# ------------------------------------------------------------ helpers

	def _submit(self, doctype, name):
		res = _call("submit_document", doctype=doctype, name=name)
		self.assertEqual(res["docstatus"], 1, msg=f"{doctype} {name}")
		return res

	def _gl_rows(self, voucher_type, voucher_no):
		return _call(
			"search_documents",
			doctype="GL Entry",
			filters={"voucher_type": voucher_type, "voucher_no": voucher_no, "is_cancelled": 0},
			fields=["account", "debit", "credit"],
		)["rows"]

	def _create_sales_order(self, rate=150):
		res = _call(
			"create_document",
			doctype="Sales Order",
			values={
				"customer": CUSTOMER,
				"company": self.company,
				"transaction_date": today(),
				"delivery_date": today(),
				"items": [{"item_code": ITEM, "qty": 2, "rate": rate, "delivery_date": today()}],
			},
		)
		self.assertEqual(res["docstatus"], 0)
		self._submit("Sales Order", res["name"])
		return res["name"]

	# ------------------------------------------------------------ flows

	def test_runs_as_non_administrator(self):
		self.assertEqual(frappe.session.user, USER)
		self.assertNotIn("System Manager", frappe.get_roles())

	def test_journal_entry_lifecycle(self):
		created = _call(
			"create_document",
			doctype="Journal Entry",
			values={
				"company": self.company,
				"posting_date": today(),
				"voucher_type": "Journal Entry",
				"user_remark": "_mcp JE lifecycle",
				"accounts": [
					{"account": self.bank_ledger, "debit_in_account_currency": 100},
					{"account": self.cash, "credit_in_account_currency": 100},
				],
			},
		)
		je = created["name"]
		self.assertEqual(created["docstatus"], 0)
		self.assertEqual(flt(created["doc"]["total_debit"]), 100)
		self.assertEqual(flt(created["doc"]["total_credit"]), 100)

		self._submit("Journal Entry", je)
		rows = self._gl_rows("Journal Entry", je)
		by_account = {row["account"]: row for row in rows}
		self.assertEqual(len(rows), 2)
		self.assertEqual(flt(by_account[self.bank_ledger]["debit"]), 100)
		self.assertEqual(flt(by_account[self.cash]["credit"]), 100)

		cancelled = _call("cancel_document", doctype="Journal Entry", name=je)
		self.assertEqual(cancelled["docstatus"], 2)
		self.assertEqual(self._gl_rows("Journal Entry", je), [])

		amended = _call("amend_document", doctype="Journal Entry", name=je)
		self.assertEqual(amended["docstatus"], 0)
		self.assertEqual(amended["doc"]["amended_from"], je)
		self.assertEqual(len(amended["doc"]["accounts"]), 2)

		# the changes were made by the user, and are on the timeline and in the audit log
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("Journal Entry", je, "owner"), USER)
		self.assertTrue(
			frappe.db.exists(
				"Comment",
				{"reference_doctype": "Journal Entry", "reference_name": je, "comment_email": USER},
			)
		)
		self.assertEqual(
			frappe.db.count(
				"MCP Request Log",
				{"reference_doctype": "Journal Entry", "reference_name": je, "status": "Success"},
			),
			3,  # create, submit, cancel
		)

	def test_sales_order_to_invoice_to_payment(self):
		so = self._create_sales_order(rate=150)

		made = _call(
			"run_action",
			method=f"{SALES_ORDER_MODULE}.make_sales_invoice",
			args={"source_name": so},
			save=True,
		)
		invoice = made["result"]
		self.assertEqual(invoice["doctype"], "Sales Invoice")
		self.assertEqual(invoice["docstatus"], 0)
		self.assertEqual(invoice["doc"]["customer"], CUSTOMER)
		self.assertEqual(invoice["doc"]["items"][0]["sales_order"], so)
		self.assertEqual(flt(invoice["doc"]["grand_total"]), 300)
		si = invoice["name"]
		self._submit("Sales Invoice", si)
		self.assertEqual(
			flt(_call("get_document", doctype="Sales Invoice", name=si)["outstanding_amount"]), 300
		)

		paid = _call(
			"run_action",
			method=f"{PAYMENT_ENTRY_MODULE}.get_payment_entry",
			args={"dt": "Sales Invoice", "dn": si},
			save=True,
			values={"reference_no": "_mcp SO flow", "reference_date": today()},
		)["result"]
		self.assertEqual(paid["doctype"], "Payment Entry")
		self.assertEqual(paid["docstatus"], 0)
		self.assertEqual(paid["doc"]["references"][0]["reference_name"], si)
		self.assertEqual(flt(paid["doc"]["paid_amount"]), 300)
		self._submit("Payment Entry", paid["name"])

		invoice = _call("get_document", doctype="Sales Invoice", name=si)
		self.assertEqual(flt(invoice["outstanding_amount"]), 0)
		self.assertEqual(invoice["status"], "Paid")

	def test_bank_reconciliation(self):
		reference = f"_mcp-{frappe.generate_hash(length=8)}"
		amount = 275

		# money received from the customer into the bank account
		pe = _call(
			"create_document",
			doctype="Payment Entry",
			values={
				"payment_type": "Receive",
				"company": self.company,
				"posting_date": today(),
				"party_type": "Customer",
				"party": CUSTOMER,
				"paid_from": self.receivable,
				"paid_to": self.bank_ledger,
				"paid_amount": amount,
				"received_amount": amount,
				"reference_no": reference,
				"reference_date": today(),
			},
		)["name"]
		self._submit("Payment Entry", pe)

		# the matching line of the bank statement
		bt = _call(
			"create_document",
			doctype="Bank Transaction",
			values={
				"date": today(),
				"bank_account": self.bank_account,
				"deposit": amount,
				"currency": self.currency,
				"reference_number": reference,
				"description": "_mcp bank statement line",
			},
		)["name"]
		self._submit("Bank Transaction", bt)
		self.assertEqual(_call("get_document", doctype="Bank Transaction", name=bt)["status"], "Unreconciled")

		linked = _call(
			"run_action",
			method=f"{BANK_REC_MODULE}.get_linked_payments",
			args={
				"bank_transaction_name": bt,
				"document_types": ["payment_entry", "exact_match"],
				"from_date": today(),
				"to_date": today(),
			},
		)["result"]
		match = [row for row in linked if row["doctype"] == "Payment Entry" and row["name"] == pe]
		self.assertEqual(len(match), 1, msg=linked)

		res = _call(
			"run_action",
			method=f"{BANK_REC_MODULE}.reconcile_vouchers",
			args={
				"bank_transaction_name": bt,
				# the Bank Reconciliation Tool page sends the vouchers JSON-encoded
				"vouchers": json.dumps(
					[{"payment_doctype": "Payment Entry", "payment_name": pe, "amount": amount}]
				),
			},
		)
		self.assertEqual(res["result"]["name"], bt)

		transaction = _call("get_document", doctype="Bank Transaction", name=bt)
		self.assertEqual(transaction["status"], "Reconciled")
		self.assertEqual(flt(transaction["unallocated_amount"]), 0)
		self.assertEqual(transaction["payment_entries"][0]["payment_entry"], pe)
		self.assertEqual(_call("get_document", doctype="Payment Entry", name=pe)["clearance_date"], today())

	def test_receivables_summary_ages_overdue_invoice(self):
		frappe.set_user("Administrator")
		cost_center = self.cost_center or frappe.db.get_value(
			"Cost Center", {"company": self.company, "is_group": 0}
		)
		invoice = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"customer": CUSTOMER,
				"company": self.company,
				"set_posting_time": 1,
				"posting_date": add_days(today(), -45),
				"due_date": add_days(today(), -40),
				"items": [{"item_code": ITEM, "qty": 1, "rate": 120, "cost_center": cost_center}],
			}
		)
		invoice.flags.ignore_mandatory = True  # site-specific custom mandatory fields
		invoice.insert()
		invoice.submit()
		# payment terms may recompute due_date on save: pin it so the aging is deterministic
		frappe.db.set_value("Sales Invoice", invoice.name, "due_date", add_days(today(), -40))
		frappe.set_user(USER)

		res = _call("receivables_summary", company=self.company, customer=CUSTOMER)
		row = next(r for r in res["rows"] if r["customer"] == CUSTOMER)
		self.assertGreaterEqual(flt(row["31_60"]), 120)
		self.assertGreaterEqual(row["max_days_overdue"], 40)
		self.assertFalse(res["truncated"])

		later = _call("receivables_summary", customer=CUSTOMER, min_days_overdue=1000)
		self.assertEqual(later["rows"], [])

	def test_overdue_purchase_orders(self):
		frappe.set_user("Administrator")
		if not frappe.db.exists("Supplier", SUPPLIER):
			frappe.get_doc(
				{
					"doctype": "Supplier",
					"supplier_name": SUPPLIER,
					"supplier_group": frappe.db.get_value("Supplier Group", {"is_group": 0}),
				}
			).insert()
		po = frappe.get_doc(
			{
				"doctype": "Purchase Order",
				"supplier": SUPPLIER,
				"company": self.company,
				"transaction_date": add_days(today(), -20),
				"schedule_date": add_days(today(), -10),
				"items": [{"item_code": ITEM, "qty": 3, "rate": 40, "schedule_date": add_days(today(), -10)}],
			}
		)
		po.flags.ignore_mandatory = True  # site-specific custom mandatory fields
		po.insert()
		po.submit()
		frappe.set_user(USER)

		res = _call("overdue_purchase_orders", supplier=SUPPLIER)
		row = next(r for r in res["rows"] if r["name"] == po.name)
		self.assertEqual(row["days_late"], 10)
		self.assertEqual(res["suppliers"][0]["supplier"], SUPPLIER)
		self.assertEqual(_call("overdue_purchase_orders", supplier=SUPPLIER, min_days_late=11)["rows"], [])

	def test_write_role_required(self):
		# the same user without the configured write role is refused
		self._settings(1, ["System Manager"])
		with self.assertRaisesRegex(ToolError, "not allowed to make changes"):
			self._create_sales_order()
