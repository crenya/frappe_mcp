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
		if not frappe.get_all("Company", limit=1):
			import unittest

			raise unittest.SkipTest("ERPNext setup is not finished on this site")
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

	def _set_run_action(self, value):
		frappe.db.set_single_value("MCP Settings", "allow_run_action", value)
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

	def setUp(self):
		frappe.set_user("Administrator")
		settings = frappe.get_doc("MCP Settings")
		orig_allow = settings.allow_write
		orig_roles = [row.role for row in settings.get("write_allowed_roles") or []]
		self.addCleanup(self._settings, orig_allow, orig_roles)
		# bank reconciliation calls the tool page's functions, which only run_action reaches
		orig_run_action = settings.allow_run_action
		frappe.db.set_single_value("MCP Settings", "allow_run_action", 1)
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		self.addCleanup(self._set_run_action, orig_run_action)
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

		made = _call("make_document", from_doctype="Sales Order", from_name=so, to_doctype="Sales Invoice")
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
			"make_document",
			from_doctype="Sales Invoice",
			from_name=si,
			to_doctype="Payment Entry",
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
		# Stock ERPNext gives Accounts roles no read on Purchase Order
		user = frappe.get_doc("User", USER)
		user.add_roles("Purchase User")
		self.addCleanup(user.remove_roles, "Purchase User")
		frappe.set_user(USER)

		res = _call("overdue_purchase_orders", supplier=SUPPLIER)
		row = next(r for r in res["rows"] if r["name"] == po.name)
		self.assertEqual(row["days_late"], 10)
		self.assertEqual(res["suppliers"][0]["supplier"], SUPPLIER)
		self.assertEqual(_call("overdue_purchase_orders", supplier=SUPPLIER, min_days_late=11)["rows"], [])

	def _make(self, values, submit=True):
		"""Insert (and submit) a fixture document as Administrator, then switch back to USER."""
		frappe.set_user("Administrator")
		doc = frappe.get_doc(values)
		doc.flags.ignore_mandatory = True  # site-specific custom mandatory fields
		doc.insert()
		if submit:
			doc.submit()
		frappe.set_user(USER)
		return doc

	def _supplier(self, name):
		if not frappe.db.exists("Supplier", name):
			frappe.set_user("Administrator")
			frappe.get_doc(
				{
					"doctype": "Supplier",
					"supplier_name": name,
					"supplier_group": frappe.db.get_value("Supplier Group", {"is_group": 0}),
				}
			).insert()
			frappe.set_user(USER)
		return name

	def _mcp_settings(self, **values):
		user = frappe.session.user
		frappe.set_user("Administrator")
		before = {k: frappe.db.get_single_value("MCP Settings", k) for k in values}
		for key, value in values.items():
			frappe.db.set_single_value("MCP Settings", key, value)
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		self.addCleanup(self._restore_mcp_settings, before)
		frappe.set_user(user)

	def _restore_mcp_settings(self, before):
		for key, value in before.items():
			frappe.db.set_single_value("MCP Settings", key, value)
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

	def _je_values(self, amount=100):
		return {
			"company": self.company,
			"posting_date": today(),
			"voucher_type": "Journal Entry",
			"user_remark": "_mcp safety",
			"accounts": [
				{"account": self.bank_ledger, "debit_in_account_currency": amount},
				{"account": self.cash, "credit_in_account_currency": amount},
			],
		}

	def test_drafts_only_mode(self):
		self._mcp_settings(write_mode="Drafts Only")
		je = _call("create_document", doctype="Journal Entry", values=self._je_values())
		self.assertEqual(je["docstatus"], 0)
		with self.assertRaisesRegex(ToolError, "drafts only"):
			_call("submit_document", doctype="Journal Entry", name=je["name"])
		self.assertEqual(frappe.db.get_value("Journal Entry", je["name"], "docstatus"), 0)

	def test_amount_limit(self):
		self._mcp_settings(max_document_amount=50)
		with self.assertRaisesRegex(ToolError, "above the MCP limit"):
			_call("create_document", doctype="Journal Entry", values=self._je_values(100))
		self.assertEqual(
			_call("create_document", doctype="Journal Entry", values=self._je_values(40))["docstatus"], 0
		)

	def test_customer_360(self):
		cost_center = self.cost_center or frappe.db.get_value(
			"Cost Center", {"company": self.company, "is_group": 0}
		)
		self._make(
			{
				"doctype": "Sales Invoice",
				"customer": CUSTOMER,
				"company": self.company,
				"set_posting_time": 1,
				"posting_date": add_days(today(), -10),
				"items": [{"item_code": ITEM, "qty": 1, "rate": 75, "cost_center": cost_center}],
			}
		)
		res = _call("customer_360", customer=CUSTOMER)
		self.assertEqual(res["customer"]["name"], CUSTOMER)
		self.assertGreaterEqual(flt(res["sales"]["last_12_months"]["total"]), 75)
		self.assertTrue(any(r["customer"] == CUSTOMER for r in res["receivables"]["rows"]))
		for key in ("recent_sales_orders", "open_quotations", "open_opportunities", "last_payment"):
			self.assertIn(key, res)
		with self.assertRaisesRegex(ToolError, "not found"):
			_call("customer_360", customer="_mcp no such customer")

	def test_crm_pipeline(self):
		lead = self._make({"doctype": "Lead", "lead_name": "_mcp Lead", "status": "Lead"}, submit=False)
		opp = self._make(
			{
				"doctype": "Opportunity",
				"opportunity_from": "Customer",
				"party_name": CUSTOMER,
				"company": self.company,
				"status": "Open",
				"opportunity_amount": 500,
				"expected_closing": add_days(today(), -3),
			},
			submit=False,
		)
		res = _call("crm_pipeline", limit=200)
		overdue = {r["name"]: r for r in res["opportunities"]["past_expected_closing"]}
		self.assertEqual(overdue[opp.name]["days_past_closing"], 3)
		self.assertIn(lead.name, {r["name"] for r in res["leads"]["not_contacted"]})
		self.assertGreaterEqual(sum(s["count"] for s in res["opportunities"]["by_stage"]), 1)

	def test_support_queue(self):
		frappe.set_user("Administrator")
		issue = frappe.get_doc(
			{"doctype": "Issue", "subject": "_mcp printer down", "raised_by": "client@example.com"}
		).insert()
		res = _call("support_queue", limit=500)
		if res["doctype"] != "Issue":
			self.skipTest("Frappe Helpdesk is installed; HD Ticket is used instead of Issue")
		self.assertIn(issue.name, {r["name"] for r in res["unassigned"]})
		self.assertIn(issue.name, {r["name"] for r in res["awaiting_first_response"]})
		self.assertGreaterEqual(res["by_status"].get("Open", 0), 1)

	def test_compare_supplier_quotations_and_three_way_match(self):
		cheap, dear = self._supplier("_mcp Supplier Cheap"), self._supplier("_mcp Supplier Dear")
		for supplier, rate in ((cheap, 35), (dear, 40)):
			self._make(
				{
					"doctype": "Supplier Quotation",
					"supplier": supplier,
					"company": self.company,
					"items": [{"item_code": ITEM, "qty": 3, "rate": rate}],
				}
			)
		frappe.set_user("Administrator")
		res = _call("compare_supplier_quotations", item_code=ITEM)
		item = next(i for i in res["items"] if i["item_code"] == ITEM)
		ours = [q for q in item["quotes"] if q["supplier"] in (cheap, dear)]
		self.assertEqual([q["supplier"] for q in ours], [cheap, dear])
		with self.assertRaisesRegex(ToolError, "Give request_for_quotation"):
			_call("compare_supplier_quotations")

		po = self._make(
			{
				"doctype": "Purchase Order",
				"supplier": cheap,
				"company": self.company,
				"transaction_date": today(),
				"schedule_date": today(),
				"items": [{"item_code": ITEM, "qty": 3, "rate": 35, "schedule_date": today()}],
			}
		)
		frappe.set_user("Administrator")
		from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_invoice

		pi = make_purchase_invoice(po.name)
		pi.flags.ignore_mandatory = True
		pi.insert()
		# the supplier billed 36 instead of 35 (set directly: "maintain same rate" may refuse it on save)
		frappe.db.set_value("Purchase Invoice Item", pi.items[0].name, "rate", 36)
		match = _call("three_way_match", purchase_invoice=pi.name)
		self.assertEqual(match["status"], "mismatch")
		line = match["lines"][0]
		self.assertIn("rate_differs_from_order", line["issues"])
		self.assertIn("billed_more_than_received", line["issues"])
		self.assertNotIn(
			"rate_differs_from_order",
			_call("three_way_match", purchase_invoice=pi.name, rate_tolerance_percent=5)["lines"][0][
				"issues"
			],
		)

	def test_write_role_required(self):
		# the same user without the configured write role is refused
		self._settings(1, ["System Manager"])
		with self.assertRaisesRegex(ToolError, "not allowed to make changes"):
			self._create_sales_order()
