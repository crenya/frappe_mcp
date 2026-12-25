"""business_dashboard against submitted invoices and a bank journal, read as Administrator and as a
user without Sales Invoice access. Figures are compared with the site's own before/after, so real
data on the site does not matter. Skipped when ERPNext is not installed."""

import unittest

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, get_first_day, getdate, today

from frappe_mcp import dashboard_tools
from frappe_mcp.dashboard_tools import business_dashboard
from frappe_mcp.tools import available_tools, call_tool

USER = "mcp-dash-limited@example.com"
ROLE = "MCP Dash Reader"
CUSTOMERS = ("_mcp Dash Customer A", "_mcp Dash Customer B")
ITEM = "_mcp Dash Service"
SUPPLIER = "_mcp Dash Supplier"
BANK = "_mcp Dash Bank"
BIG = 77_000_000  # large enough to outrank any real customer this month


def _company():
	if frappe.db.exists("Company", "EXTRA APPAREL STORE"):
		return "EXTRA APPAREL STORE"
	if frappe.db.exists("Company", "Wind Power LLC"):
		return "Wind Power LLC"
	return frappe.get_all("Company", pluck="name", order_by="creation asc", limit=1)[0]


def _fresh(company, user="Administrator"):
	frappe.set_user(user)
	frappe.cache.delete_value(dashboard_tools._cache_key(company, getdate(today())))
	return business_dashboard(company=company)


def _by_key(rows):
	return {r["key"]: r for r in rows}


@unittest.skipUnless("erpnext" in frappe.get_installed_apps(), "ERPNext is not installed")
class TestBusinessDashboard(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.company = _company()
		doc = frappe.get_cached_doc("Company", cls.company)
		cls.abbr, cls.currency = doc.abbr, doc.default_currency
		cls.cost_center = doc.cost_center or frappe.db.get_value(
			"Cost Center", {"company": cls.company, "is_group": 0}
		)
		cls._masters()
		cls._user()
		cls.before = _fresh(cls.company)
		cls._documents()
		cls.after = _fresh(cls.company)

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		super().tearDownClass()

	@classmethod
	def _masters(cls):
		for name in CUSTOMERS:
			if not frappe.db.exists("Customer", name):
				frappe.get_doc(
					{
						"doctype": "Customer",
						"customer_name": name,
						"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
						"territory": frappe.db.get_value("Territory", {"is_group": 0}),
					}
				).insert()
		if not frappe.db.exists("Supplier", SUPPLIER):
			frappe.get_doc(
				{
					"doctype": "Supplier",
					"supplier_name": SUPPLIER,
					"supplier_group": frappe.db.get_value("Supplier Group", {"is_group": 0}),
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
			if item.meta.has_field("gst_hsn_code") and frappe.db.table_exists("GST HSN Code"):
				item.gst_hsn_code = frappe.db.get_value("GST HSN Code", {"name": ["like", "9983%"]}) or (
					frappe.db.get_value("GST HSN Code", {})
				)
			item.insert()
		bank_group = frappe.db.get_value(
			"Account", {"company": cls.company, "account_type": "Bank", "is_group": 1}
		) or frappe.db.get_value("Account", {"company": cls.company, "root_type": "Asset", "is_group": 1})
		cls.bank = f"{BANK} - {cls.abbr}"
		if not frappe.db.exists("Account", cls.bank):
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
		cls.expense = frappe.db.get_value(
			"Account",
			{
				"company": cls.company,
				"root_type": "Expense",
				"is_group": 0,
				"account_type": "Expense Account",
			},
		) or frappe.db.get_value("Account", {"company": cls.company, "root_type": "Expense", "is_group": 0})
		cls.income = frappe.db.get_value(
			"Account", {"company": cls.company, "root_type": "Income", "is_group": 0}
		)

	@classmethod
	def _user(cls):
		"""A user who reads Company and Purchase Invoice but not Sales Invoice."""
		from frappe.permissions import add_permission

		if not frappe.db.exists("Role", ROLE):
			frappe.get_doc({"doctype": "Role", "role_name": ROLE}).insert()
		for doctype in ("Company", "Purchase Invoice", "Account", "GL Entry"):
			add_permission(doctype, ROLE, 0)
		if not frappe.db.exists("User", USER):
			frappe.get_doc(
				{"doctype": "User", "email": USER, "first_name": "Dash", "send_welcome_email": 0}
			).insert()
		frappe.get_doc("User", USER).add_roles(ROLE)
		frappe.clear_cache()

	@classmethod
	def _invoice(cls, customer, posting, due, amount):
		inv = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"customer": customer,
				"company": cls.company,
				"set_posting_time": 1,
				"posting_date": posting,
				"due_date": due,
				"items": [
					{
						"item_code": ITEM,
						"qty": 1,
						"rate": amount,
						"cost_center": cls.cost_center,
						"income_account": cls.income,
					}
				],
			}
		)
		inv.insert()
		inv.submit()
		# payment terms recompute the due date; the dashboard reads the invoice's own
		frappe.db.set_value("Sales Invoice", inv.name, "due_date", due)

	@classmethod
	def _documents(cls):
		t = getdate(today())
		a, b = CUSTOMERS
		cls.today, cls.week_ago = t, add_days(t, -7)
		# (customer, posting, due, amount)
		cls.invoices = [
			(a, t, add_days(t, 10), BIG),  # not yet due, today
			(b, t, add_days(t, 3), BIG - 1_000_000),  # not yet due, today
			(a, add_days(t, -7), add_days(t, -5), 400),  # 1-30 days late, last week
			(b, add_days(t, -40), add_days(t, -35), 250),  # 31-60
			(b, add_days(t, -120), add_days(t, -100), 90),  # over 90
		]
		for row in cls.invoices:
			cls._invoice(*row)

		# due in 3 days and 2 days ago (both count), in 20 days (does not)
		for posting, due, rate in (
			(t, add_days(t, 3), 321),
			(t, add_days(t, 20), 1000),
			(add_days(t, -10), add_days(t, -2), 2000),
		):
			pi = frappe.get_doc(
				{
					"doctype": "Purchase Invoice",
					"supplier": SUPPLIER,
					"company": cls.company,
					"set_posting_time": 1,
					"posting_date": posting,
					"bill_date": posting,
					"due_date": due,
					"items": [
						{
							"item_code": ITEM,
							"qty": 1,
							"rate": rate,
							"cost_center": cls.cost_center,
							"expense_account": cls.expense,
						}
					],
				}
			)
			pi.insert()
			pi.submit()
			frappe.db.set_value("Purchase Invoice", pi.name, "due_date", due)

		# a bank journal 40 days ago (500) and 10 days ago (200)
		for days, amount in ((-40, 500), (-10, 200)):
			frappe.get_doc(
				{
					"doctype": "Journal Entry",
					"company": cls.company,
					"posting_date": add_days(t, days),
					"voucher_type": "Journal Entry",
					"accounts": [
						{"account": cls.bank, "debit_in_account_currency": amount},
						{
							"account": cls.income,
							"credit_in_account_currency": amount,
							"cost_center": cls.cost_center,
						},
					],
				}
			).insert().submit()

	def delta(self, section, key, field="value"):
		before = _by_key(self.before[section]).get(key)
		after = _by_key(self.after[section])[key]
		return round(after[field] - ((before or {}).get(field) or 0), 2)

	def month_total(self, start, end):
		return sum(a for _c, p, _d, a in self.invoices if start <= p <= end)

	# ---------------------------------------------------------------- tests

	def test_offered_and_shape(self):
		self.assertIn("business_dashboard", available_tools())
		out = self.after
		self.assertEqual(
			(out["company"], out["currency"], out["as_of"]), (self.company, self.currency, str(self.today))
		)
		self.assertEqual(
			[c["key"] for c in out["cards"]],
			["sales_today", "sales_mtd", "receivables", "payables_7d", "cash_bank", "stock_below_reorder"],
		)
		for card in out["cards"]:
			self.assertEqual(
				set(card) - {"overdue"},
				{"key", "label", "value", "unit", "previous", "vs", "better", "note", "basis"},
			)
			self.assertIn(card["better"], ("up", "down"))
			self.assertTrue(card["basis"]["doctype"] and card["basis"]["open"])
		for chart in out["charts"]:
			self.assertEqual(
				set(chart), {"key", "type", "title", "unit", "labels", "series", "basis"}, chart["key"]
			)

	def test_sales_today_and_week_ago(self):
		self.assertEqual(self.delta("cards", "sales_today"), 2 * BIG - 1_000_000)
		self.assertEqual(self.delta("cards", "sales_today", "previous"), 400)
		self.assertTrue(_by_key(self.after["cards"])["sales_today"]["basis"]["submitted_only"])

	def test_sales_mtd(self):
		start = get_first_day(self.today)
		self.assertEqual(self.delta("cards", "sales_mtd"), self.month_total(start, self.today))
		card = _by_key(self.after["cards"])["sales_mtd"]
		self.assertRegex(card["note"], r"^\d+ invoices?$")
		self.assertEqual(card["unit"], self.currency)

	def test_receivables_and_overdue(self):
		self.assertEqual(self.delta("cards", "receivables"), 2 * BIG - 1_000_000 + 400 + 250 + 90)
		self.assertEqual(self.delta("cards", "receivables", "overdue"), 400 + 250 + 90)
		self.assertIsNone(_by_key(self.after["cards"])["receivables"]["previous"])

	def test_payables_within_seven_days_include_past_due(self):
		self.assertEqual(self.delta("cards", "payables_7d"), 321 + 2000)
		self.assertIn("already past due", _by_key(self.after["cards"])["payables_7d"]["note"])

	def test_today_and_dashboard_show_the_same_payables(self):
		from frappe_mcp.day_tools import _payables

		companies = frappe.get_all("Company", {"default_currency": self.currency}, pluck="name")
		dashboards = (
			sum(_by_key(_fresh(c)["cards"])["payables_7d"]["value"] for c in companies if c != self.company)
			+ (_by_key(self.after["cards"])["payables_7d"]["value"])
		)
		due = frappe.get_all(
			"Purchase Invoice",
			{"docstatus": 1, "outstanding_amount": [">", 0], "due_date": ["<=", add_days(self.today, 7)]},
			["currency", "outstanding_amount"],
		)
		if {r.currency for r in due} == {self.currency}:
			self.assertEqual(
				round(_payables("Administrator", self.today)[0]["amount"], 2), round(dashboards, 2)
			)

	def test_today_and_dashboard_count_the_same_stock_lines(self):
		"""A line below zero with no reorder level is on both, and both say what the count is made of."""
		from frappe_mcp.day_tools import _stock
		from frappe_mcp.stock_tools import stock_reorder

		code = "MCP Dash Short Item"
		if not frappe.db.exists("Item", code):
			item = frappe.copy_doc(frappe.get_doc("Item", ITEM))
			item.update({"item_code": code, "item_name": code, "is_stock_item": 1})
			item.insert()
		warehouse = frappe.db.get_value("Warehouse", {"company": self.company, "is_group": 0})
		old = _by_key(self.after["cards"])["stock_below_reorder"]["value"]
		old_day = stock_reorder(limit=1)["line_count"]
		bin_doc = frappe.get_doc({"doctype": "Bin", "item_code": code, "warehouse": warehouse}).insert()
		frappe.db.set_value("Bin", bin_doc.name, "projected_qty", -3)
		card = _by_key(_fresh(self.company)["cards"])["stock_below_reorder"]
		day = _stock("Administrator", self.today)[0]
		self.assertEqual((card["value"] - old, day["count"] - old_day), (1, 1))
		self.assertIn("below zero with no reorder level set", card["note"])
		self.assertIn("below zero with no reorder level set", day["detail"])
		self.assertEqual(day["severity"], "high")

	def test_cash_bank_from_gl(self):
		self.assertEqual(self.delta("cards", "cash_bank"), 700)
		self.assertEqual(self.delta("cards", "cash_bank", "previous"), 500)

	def test_ageing_ring(self):
		ring = _by_key(self.after["charts"])["receivables_ageing"]
		self.assertEqual(ring["type"], "ring")
		self.assertEqual(
			ring["labels"],
			["Not yet due", "1\u201330 days", "31\u201360 days", "61\u201390 days", "Over 90 days"],
		)
		before = _by_key(self.before["charts"]).get("receivables_ageing")
		old = before["series"][0]["values"] if before else [0] * 5
		new = ring["series"][0]["values"]
		self.assertEqual(
			[round(n - o, 2) for n, o in zip(new, old, strict=True)],
			[2 * BIG - 1_000_000, 400, 250, 0, 90],
		)
		self.assertTrue(all(v >= 0 for v in new))

	def test_sales_by_month(self):
		bar = _by_key(self.after["charts"])["sales_by_month"]
		self.assertEqual(bar["type"], "bar")
		self.assertEqual(len(bar["labels"]), 12)
		self.assertEqual(bar["labels"][-1], self.today.strftime("%b %y"))
		self.assertEqual(bar["series"][0]["name"], "Sales")
		old = _by_key(self.before["charts"])["sales_by_month"]["series"][0]["values"]
		for i in range(12):
			first = get_first_day(self.today, d_months=i - 11)
			last = add_days(get_first_day(first, d_months=1), -1)
			self.assertEqual(
				round(bar["series"][0]["values"][i] - old[i], 2),
				self.month_total(first, last),
				bar["labels"][i],
			)

	def test_top_customers_sorted(self):
		hbar = _by_key(self.after["charts"])["top_customers_mtd"]
		self.assertEqual(hbar["type"], "hbar")
		values = hbar["series"][0]["values"]
		self.assertLessEqual(len(hbar["labels"]), 5)
		self.assertEqual(values, sorted(values, reverse=True))
		self.assertEqual(hbar["labels"][:2], list(CUSTOMERS))
		self.assertEqual(
			values[0], BIG + (400 if get_first_day(self.week_ago) == get_first_day(self.today) else 0)
		)

	def test_stock_card_counts_reorder_lines(self):
		card = _by_key(self.after["cards"])["stock_below_reorder"]
		self.assertEqual(card["unit"], "")
		self.assertIsInstance(card["value"], float | int)

	def test_user_without_sales_invoice_read_gets_skips(self):
		out = _fresh(self.company, USER)
		frappe.set_user("Administrator")
		skipped = {s["key"]: s["reason"] for s in out["skipped"]}
		for key in ("sales_today", "sales_mtd", "receivables", "sales_by_month", "receivables_ageing"):
			self.assertIn(key, skipped)
			self.assertIn("Sales Invoice", skipped[key])
		self.assertIn("top_customers_mtd", skipped)
		self.assertEqual([c["key"] for c in out["cards"]], ["payables_7d", "cash_bank"])
		self.assertIn("stock_below_reorder", skipped)
		self.assertEqual(self.delta_from(out, "payables_7d"), 321 + 2000)
		self.assertEqual(out["charts"], [])

	def delta_from(self, out, key):
		return round(_by_key(out["cards"])[key]["value"] - _by_key(self.before["cards"])[key]["value"], 2)

	def test_cache_is_per_user(self):
		a = _fresh(self.company)
		b = _fresh(self.company, USER)
		frappe.set_user("Administrator")
		self.assertNotEqual(a["skipped"], b["skipped"])
		key_admin = dashboard_tools._cache_key(self.company, self.today)
		frappe.set_user(USER)
		key_user = dashboard_tools._cache_key(self.company, self.today)
		frappe.set_user("Administrator")
		self.assertNotEqual(key_admin, key_user)
		self.assertIn(USER, key_user)
		# a cached result is served unchanged within its lifetime, and each user keeps their own
		self.assertEqual(business_dashboard(company=self.company), a)
		frappe.set_user(USER)
		self.assertEqual(business_dashboard(company=self.company), b)

	def test_called_through_the_tool_dispatcher(self):
		frappe.set_user("Administrator")
		out = call_tool("business_dashboard", {"company": self.company})
		self.assertEqual(out["company"], self.company)

	def test_unknown_company_is_refused(self):
		frappe.set_user("Administrator")
		with self.assertRaises(Exception):
			business_dashboard(company="No Such Company")
