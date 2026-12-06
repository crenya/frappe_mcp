"""business_dashboard(department=...) against seeded documents. Figures are compared with the site's own
before/after, so real data on the site does not matter. Skipped when ERPNext is not installed."""

import unittest
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, get_first_day, getdate, today

from frappe_mcp import dashboard_tools
from frappe_mcp.dashboard_tools import business_dashboard
from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

USER = "mcp-dept-limited@example.com"
ROLE = "MCP Dept Reader"
GROUP = "_mcp Dept Group"
SERVICE, STOCK_A, STOCK_B = "_mcp Dept Service", "_mcp Dept Stock A", "_mcp Dept Stock B"
CUSTOMER, SUPPLIER = "_mcp Dept Customer", "_mcp Dept Supplier"
SOURCE = "_mcp Dept Source"
BIG = 66_000_000
CARD_FIELDS = {"key", "label", "value", "unit", "previous", "vs", "better", "note", "basis"}
CHART_FIELDS = {"key", "type", "title", "unit", "labels", "series", "basis"}
CARD_KEYS = {
	"sales": ["orders_mtd", "quotations_open", "orders_to_deliver", "avg_invoice_mtd"],
	"buying": ["purchases_mtd", "open_pos", "pos_late", "payables_7d"],
	"stock": ["stock_value", "stock_below_reorder", "stock_received_mtd", "stock_issued_mtd", "slow_movers"],
	"hr": [
		"active_employees",
		"present_today",
		"on_leave_today",
		"leave_to_approve",
		"joiners_mtd",
		"leavers_mtd",
	],
	"crm": ["open_opportunities", "won_mtd", "new_leads_mtd", "new_opportunities_mtd"],
	"support": ["open_tickets", "past_sla", "opened_7d", "closed_7d"],
}


def _company():
	if frappe.db.exists("Company", "EXTRA APPAREL STORE"):
		return "EXTRA APPAREL STORE"
	return frappe.get_all("Company", pluck="name", order_by="creation asc", limit=1)[0]


def _fresh(company, department, user="Administrator"):
	frappe.set_user(user)
	frappe.cache.delete_value(dashboard_tools._cache_key(company, getdate(today()), department))
	return business_dashboard(company=company, department=department)


def _by_key(rows):
	return {r["key"]: r for r in rows}


@unittest.skipUnless("erpnext" in frappe.get_installed_apps(), "ERPNext is not installed")
class TestDepartmentDashboards(FrappeTestCase):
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
		cls.t = getdate(today())
		cls.income = frappe.db.get_value(
			"Account", {"company": cls.company, "root_type": "Income", "is_group": 0}
		)
		cls.expense = frappe.db.get_value(
			"Account",
			{
				"company": cls.company,
				"root_type": "Expense",
				"is_group": 0,
				"account_type": "Expense Account",
			},
		) or frappe.db.get_value("Account", {"company": cls.company, "root_type": "Expense", "is_group": 0})
		cls.warehouse = frappe.db.get_value("Warehouse", {"company": cls.company, "is_group": 0})
		cls._masters()
		cls._user()
		cls.departments = [d for d in CARD_KEYS if cls._offered(d)]
		cls.before = {d: _fresh(cls.company, d) for d in cls.departments}
		cls._documents()
		cls.after = {d: _fresh(cls.company, d) for d in cls.departments}

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		super().tearDownClass()

	@classmethod
	def _offered(cls, department):
		try:
			from frappe_mcp.department_dashboards import check_available

			check_available(department)
		except ToolError:
			return False
		return True

	@classmethod
	def _item(cls, code, stock):
		if frappe.db.exists("Item", code):
			return
		item = frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": code,
				"item_group": GROUP,
				"stock_uom": "Nos",
				"is_stock_item": int(stock),
			}
		)
		if item.meta.has_field("gst_hsn_code") and frappe.db.table_exists("GST HSN Code"):
			item.gst_hsn_code = frappe.db.get_value("GST HSN Code", {"name": ["like", "9983%"]}) or (
				frappe.db.get_value("GST HSN Code", {})
			)
		item.insert()

	@classmethod
	def _masters(cls):
		if not frappe.db.exists("Item Group", GROUP):
			frappe.get_doc(
				{"doctype": "Item Group", "item_group_name": GROUP, "parent_item_group": "All Item Groups"}
			).insert()
		cls._item(SERVICE, False)
		cls._item(STOCK_A, True)
		cls._item(STOCK_B, True)
		if not frappe.db.exists("Customer", CUSTOMER):
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": CUSTOMER,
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
		if frappe.db.exists("DocType", "Lead Source") and not frappe.db.exists("Lead Source", SOURCE):
			frappe.get_doc({"doctype": "Lead Source", "source_name": SOURCE}).insert()

	@classmethod
	def _user(cls):
		"""A user who reads Company, Sales Order, Employee and Purchase Order only."""
		from frappe.permissions import add_permission

		if not frappe.db.exists("Role", ROLE):
			frappe.get_doc({"doctype": "Role", "role_name": ROLE}).insert()
		for doctype in ("Company", "Sales Order", "Employee", "Purchase Order", "Item"):
			add_permission(doctype, ROLE, 0)
		if not frappe.db.exists("User", USER):
			frappe.get_doc(
				{"doctype": "User", "email": USER, "first_name": "Dept", "send_welcome_email": 0}
			).insert()
		frappe.get_doc("User", USER).add_roles(ROLE)
		frappe.clear_cache()

	# ---------------------------------------------------------------- seeding

	@classmethod
	def _documents(cls):
		t = cls.t
		cls._selling(t)
		cls._buying(t)
		cls._stocking(t)
		cls._people(t)
		cls._crm(t)
		cls._support(t)

	@classmethod
	def _selling(cls, t):
		# 2 x 1,000 to deliver, today
		so = frappe.get_doc(
			{
				"doctype": "Sales Order",
				"customer": CUSTOMER,
				"company": cls.company,
				"transaction_date": t,
				"delivery_date": add_days(t, 5),
				"items": [
					{
						"item_code": STOCK_A,
						"qty": 2,
						"rate": 1000,
						"delivery_date": add_days(t, 5),
						"warehouse": cls.warehouse,
					}
				],
			}
		)
		so.insert()
		so.submit()
		frappe.get_doc(
			{
				"doctype": "Quotation",
				"quotation_to": "Customer",
				"party_name": CUSTOMER,
				"company": cls.company,
				"transaction_date": t,
				"valid_till": add_days(t, 20),
				"items": [{"item_code": SERVICE, "qty": 1, "rate": 700}],
			}
		).insert().submit()
		cls.invoice_amount = BIG
		inv = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"customer": CUSTOMER,
				"company": cls.company,
				"set_posting_time": 1,
				"posting_date": t,
				"due_date": add_days(t, 10),
				"items": [
					{
						"item_code": SERVICE,
						"qty": 1,
						"rate": BIG,
						"cost_center": cls.cost_center,
						"income_account": cls.income,
					}
				],
			}
		)
		inv.insert()
		inv.submit()

	@classmethod
	def _buying(cls, t):
		po = frappe.get_doc(
			{
				"doctype": "Purchase Order",
				"supplier": SUPPLIER,
				**({"bill_no": "DEPT-PO"} if frappe.get_meta("Purchase Order").has_field("bill_no") else {}),
				"company": cls.company,
				"transaction_date": add_days(t, -10),
				"schedule_date": add_days(t, -1),
				"items": [
					{
						"item_code": STOCK_A,
						"qty": 3,
						"rate": 100,
						"schedule_date": add_days(t, -1),
						"warehouse": cls.warehouse,
					}
				],
			}
		)
		po.insert()
		po.submit()
		for rate, due in ((BIG, add_days(t, 3)),):
			pi = frappe.get_doc(
				{
					"doctype": "Purchase Invoice",
					"supplier": SUPPLIER,
					"company": cls.company,
					"set_posting_time": 1,
					"posting_date": t,
					"bill_date": t,
					"due_date": due,
					"items": [
						{
							"item_code": SERVICE,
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

	@classmethod
	def _stock_entry(cls, kind, item, qty, rate):
		row = {"item_code": item, "qty": qty, "basic_rate": rate, "cost_center": cls.cost_center}
		row["t_warehouse" if kind == "Material Receipt" else "s_warehouse"] = cls.warehouse
		se = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": kind,
				"company": cls.company,
				"posting_date": cls.t,
				"set_posting_time": 1,
				"items": [row],
			}
		)
		se.insert()
		se.submit()

	@classmethod
	def _stocking(cls, t):
		cls._stock_entry("Material Receipt", STOCK_A, 10, 50)
		cls._stock_entry("Material Issue", STOCK_A, 4, 50)
		cls._stock_entry("Material Receipt", STOCK_B, 5, 20)

	@classmethod
	def _people(cls, t):
		if not (frappe.db.exists("DocType", "Attendance") and frappe.db.exists("DocType", "Employee")):
			return
		emp = frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": "Dept",
				"last_name": "Tester",
				"gender": frappe.db.get_value("Gender", {}),
				"date_of_birth": add_days(t, -9000),
				"date_of_joining": t,
				"company": cls.company,
				"status": "Active",
			}
		)
		if emp.meta.has_field("employee_number"):
			emp.employee_number = f"DEPT-{frappe.generate_hash(length=6)}"
		emp.insert()
		cls.employee = emp.name
		frappe.get_doc(
			{
				"doctype": "Attendance",
				"employee": emp.name,
				"attendance_date": t,
				"status": "Present",
				"company": cls.company,
			}
		).insert().submit()
		leave_type = "_mcp Dept Leave"
		if not frappe.db.exists("Leave Type", leave_type):
			frappe.get_doc({"doctype": "Leave Type", "leave_type_name": leave_type, "is_lwp": 1}).insert()
		cls.leave_type = leave_type
		# written without validation: hrms checks overlaps with a query some MariaDB versions refuse
		for status, docstatus in (("Open", 0), ("Approved", 1)):
			app = frappe.get_doc(
				{
					"doctype": "Leave Application",
					"employee": emp.name,
					"leave_type": leave_type,
					"from_date": t,
					"to_date": t,
					"total_leave_days": 1,
					"company": cls.company,
					"status": status,
					"leave_approver": "Administrator",
				}
			)
			app.flags.ignore_validate = True
			app.flags.ignore_mandatory = True
			app.insert()
			frappe.db.set_value("Leave Application", app.name, "docstatus", docstatus)

	@classmethod
	def _crm(cls, t):
		if not frappe.db.exists("DocType", "Opportunity"):
			return
		lead = frappe.get_doc(
			{"doctype": "Lead", "first_name": "Dept", "last_name": "Lead", "company": cls.company}
		)
		if frappe.get_meta("Lead").has_field("source") and frappe.db.exists("Lead Source", SOURCE):
			lead.source = SOURCE
		lead.insert()
		cls.lead = lead.name
		for amount, status in ((3000, "Open"), (1000, "Converted")):
			opp = frappe.get_doc(
				{
					"doctype": "Opportunity",
					"opportunity_from": "Lead",
					"party_name": lead.name,
					"company": cls.company,
					"opportunity_amount": amount,
					"currency": cls.currency,
					"conversion_rate": 1,
					"probability": 50,
					"sales_stage": "Prospecting",
				}
			)
			opp.insert()
			if status != "Open":
				frappe.db.set_value("Opportunity", opp.name, "status", status)

	@classmethod
	def _support(cls, t):
		if not frappe.db.exists("DocType", "Issue"):
			return
		make = lambda **kw: frappe.get_doc({"doctype": "Issue", "company": cls.company, **kw}).insert()  # noqa: E731
		a = make(subject="Dept ticket A", priority="High")
		b = make(subject="Dept ticket B", priority="Low")
		c = make(subject="Dept ticket C", priority="Low")
		frappe.db.set_value("Issue", a.name, "agreement_status", "Failed")
		frappe.db.set_value(
			"Issue",
			b.name,
			{"first_responded_on": f"{t} 10:00:00", "first_response_time": 7200},
		)
		frappe.db.set_value("Issue", c.name, "status", "Closed")

	def delta(self, department, section, key, field="value"):
		before = _by_key(self.before[department][section]).get(key)
		after = _by_key(self.after[department][section])[key]
		return round(after[field] - ((before or {}).get(field) or 0), 2)

	def need(self, department):
		if department not in self.departments:
			self.skipTest(f"{department} is not offered on this site")

	# ---------------------------------------------------------------- shape

	def test_every_department_has_its_cards_charts_and_bases(self):
		for department in self.departments:
			out = self.after[department]
			self.assertEqual(
				(out["company"], out["currency"], out["as_of"], out["department"]),
				(self.company, self.currency, str(self.t), department),
			)
			got = [c["key"] for c in out["cards"]]
			skipped = {s["key"] for s in out["skipped"]}
			for key in CARD_KEYS[department]:
				self.assertTrue(key in got or key in skipped, f"{department}.{key}")
			self.assertTrue(4 <= len(CARD_KEYS[department]) + 1 <= 8)
			for card in out["cards"]:
				self.assertEqual(set(card) - {"count", "amount", "weighted", "overdue"}, CARD_FIELDS)
				self.assertIn(card["better"], ("up", "down"))
				self.assertTrue(card["basis"]["doctype"] and card["basis"]["open"], card["key"])
			for chart in out["charts"]:
				self.assertEqual(set(chart), CHART_FIELDS, chart["key"])
				self.assertEqual(len(chart["labels"]), len(chart["series"][0]["values"]))
				self.assertTrue(chart["basis"]["doctype"])
			for s in out["skipped"]:
				self.assertTrue(s["reason"])
			keys = got + [c["key"] for c in out["charts"]] + sorted(skipped)
			self.assertEqual(len(keys), len(set(keys)), f"{department} lists a key twice")

	def test_business_view_is_unchanged_by_default(self):
		frappe.set_user("Administrator")
		out = _fresh(self.company, "business")
		self.assertEqual(out["department"], "business")
		self.assertEqual(
			[c["key"] for c in out["cards"]],
			["sales_today", "sales_mtd", "receivables", "payables_7d", "cash_bank", "stock_below_reorder"],
		)
		self.assertEqual(
			dashboard_tools._cache_key("C", self.t), f"frappe_mcp:dashboard:{frappe.session.user}:C:{self.t}"
		)

	# ---------------------------------------------------------------- sales

	def test_sales_cards(self):
		self.need("sales")
		self.assertEqual(self.delta("sales", "cards", "orders_mtd"), 2000)
		self.assertEqual(self.delta("sales", "cards", "quotations_open"), 700)
		self.assertEqual(self.delta("sales", "cards", "quotations_open", "count"), 1)
		self.assertEqual(self.delta("sales", "cards", "orders_to_deliver"), 1)
		self.assertEqual(self.delta("sales", "cards", "orders_to_deliver", "amount"), 2000)
		card = _by_key(self.after["sales"]["cards"])["avg_invoice_mtd"]
		start = get_first_day(self.t)
		total, n = frappe.db.sql(
			"""select sum(base_net_total), count(*) from `tabSales Invoice`
			where docstatus = 1 and is_return = 0 and company = %s and posting_date between %s and %s""",
			(self.company, start, self.t),
		)[0]
		self.assertEqual(card["value"], round(float(total) / n, 2))

	def test_sales_charts(self):
		self.need("sales")
		groups = _by_key(self.after["sales"]["charts"])["sales_by_item_group_mtd"]
		self.assertEqual(groups["type"], "hbar")
		self.assertEqual(groups["labels"][0], GROUP)
		self.assertEqual(groups["series"][0]["values"][0], BIG)
		self.assertEqual(groups["series"][0]["values"], sorted(groups["series"][0]["values"], reverse=True))
		months = _by_key(self.after["sales"]["charts"])["orders_by_month"]
		self.assertEqual((months["type"], len(months["labels"])), ("bar", 12))
		self.assertEqual(months["labels"][-1], self.t.strftime("%b %y"))
		old = _by_key(self.before["sales"]["charts"])["orders_by_month"]["series"][0]["values"]
		self.assertEqual(round(months["series"][0]["values"][-1] - old[-1], 2), 2000)

	# ---------------------------------------------------------------- buying

	def test_buying_cards(self):
		self.need("buying")
		self.assertEqual(self.delta("buying", "cards", "purchases_mtd"), BIG)
		self.assertEqual(self.delta("buying", "cards", "open_pos"), 300)
		self.assertEqual(self.delta("buying", "cards", "open_pos", "count"), 1)
		self.assertEqual(self.delta("buying", "cards", "pos_late"), 1)
		self.assertEqual(self.delta("buying", "cards", "pos_late", "amount"), 300)
		self.assertEqual(self.delta("buying", "cards", "payables_7d"), BIG)

	def test_buying_charts(self):
		self.need("buying")
		hbar = _by_key(self.after["buying"]["charts"])["purchases_by_supplier_mtd"]
		self.assertEqual(
			(hbar["type"], hbar["labels"][0], hbar["series"][0]["values"][0]), ("hbar", SUPPLIER, BIG)
		)
		self.assertLessEqual(len(hbar["labels"]), 5)
		bar = _by_key(self.after["buying"]["charts"])["purchases_by_month"]
		old = _by_key(self.before["buying"]["charts"])["purchases_by_month"]["series"][0]["values"]
		self.assertEqual(round(bar["series"][0]["values"][-1] - old[-1], 2), BIG)

	# ---------------------------------------------------------------- stock

	def test_stock_cards(self):
		self.need("stock")
		self.assertEqual(self.delta("stock", "cards", "stock_value"), 500 - 200 + 100)
		self.assertEqual(self.delta("stock", "cards", "stock_received_mtd"), 500 + 100)
		self.assertEqual(self.delta("stock", "cards", "stock_issued_mtd"), 200)
		self.assertEqual(self.delta("stock", "cards", "slow_movers"), 1)
		self.assertEqual(self.delta("stock", "cards", "slow_movers", "amount"), 100)
		value = _by_key(self.after["stock"]["cards"])["stock_value"]["value"]
		bins = frappe.db.sql(
			"""select sum(b.stock_value) from `tabBin` b join `tabWarehouse` w on w.name = b.warehouse
			where w.company = %s""",
			self.company,
		)[0][0]
		self.assertAlmostEqual(
			value, float(bins or 0), places=2
		)  # the figure the Stock Balance report agrees with

	def test_stock_charts(self):
		self.need("stock")
		bar = _by_key(self.after["stock"]["charts"])["stock_in_out_by_month"]
		self.assertEqual([s["name"] for s in bar["series"]], ["Received", "Issued"])
		old = _by_key(self.before["stock"]["charts"])["stock_in_out_by_month"]["series"]
		self.assertEqual(round(bar["series"][0]["values"][-1] - old[0]["values"][-1], 2), 600)
		self.assertEqual(round(bar["series"][1]["values"][-1] - old[1]["values"][-1], 2), 200)
		hbar = _by_key(self.after["stock"]["charts"])["stock_by_warehouse"]
		self.assertEqual(hbar["type"], "hbar")
		self.assertIn(self.warehouse, hbar["labels"])
		self.assertEqual(hbar["series"][0]["values"], sorted(hbar["series"][0]["values"], reverse=True))

	# ---------------------------------------------------------------- hr

	def test_hr_cards(self):
		self.need("hr")
		self.assertEqual(self.delta("hr", "cards", "active_employees"), 1)
		self.assertEqual(self.delta("hr", "cards", "present_today"), 1)
		self.assertEqual(self.delta("hr", "cards", "joiners_mtd"), 1)
		self.assertEqual(self.delta("hr", "cards", "leave_to_approve"), 1)
		self.assertEqual(self.delta("hr", "cards", "on_leave_today"), 1)
		self.assertEqual(self.delta("hr", "cards", "leavers_mtd"), 0)

	def test_hr_shows_no_salary(self):
		self.need("hr")
		text = str(self.after["hr"]).lower()
		for word in ("salary", "payroll", "net pay"):
			self.assertNotIn(word, text)

	def test_hr_headcount_chart(self):
		self.need("hr")
		hbar = _by_key(self.after["hr"]["charts"])["headcount_by_department"]
		self.assertEqual(hbar["type"], "hbar")
		self.assertEqual(
			sum(hbar["series"][0]["values"]), _by_key(self.after["hr"]["cards"])["active_employees"]["value"]
		)

	# ---------------------------------------------------------------- crm

	def test_crm_cards(self):
		self.need("crm")
		self.assertEqual(self.delta("crm", "cards", "open_opportunities"), 3000)
		self.assertEqual(self.delta("crm", "cards", "open_opportunities", "weighted"), 1500)
		self.assertEqual(self.delta("crm", "cards", "new_leads_mtd"), 1)
		self.assertEqual(self.delta("crm", "cards", "new_opportunities_mtd"), 2)
		self.assertEqual(self.delta("crm", "cards", "won_mtd"), 1)
		self.assertEqual(self.delta("crm", "cards", "won_mtd", "amount"), 1000)

	def test_crm_charts(self):
		self.need("crm")
		stages = _by_key(self.after["crm"]["charts"])["opportunities_by_stage"]
		self.assertEqual(stages["type"], "hbar")
		self.assertIn("Prospecting", stages["labels"])
		won = _by_key(self.after["crm"]["charts"])["won_by_month"]
		self.assertEqual((won["type"], len(won["labels"])), ("bar", 12))
		self.assertGreaterEqual(won["series"][0]["values"][-1], 1000)
		sources = _by_key(self.after["crm"]["charts"])["leads_by_source"]
		self.assertIn(sources["type"], ("ring", "hbar"))
		self.assertEqual(sources["type"], "ring" if 2 <= len(sources["labels"]) <= 5 else "hbar")

	# ---------------------------------------------------------------- support

	def test_support_cards(self):
		self.need("support")
		self.assertEqual(self.delta("support", "cards", "open_tickets"), 2)
		self.assertEqual(self.delta("support", "cards", "past_sla"), 1)
		self.assertEqual(self.delta("support", "cards", "opened_7d"), 3)
		self.assertEqual(self.delta("support", "cards", "closed_7d"), 1)
		card = _by_key(self.after["support"]["cards"])["avg_first_response"]
		self.assertEqual(card["unit"], "hours")
		seconds = frappe.db.sql(
			"""select avg(first_response_time) from `tabIssue` where company = %s
			and opening_date between %s and %s and first_responded_on is not null""",
			(self.company, add_days(self.t, -29), self.t),
		)[0][0]
		self.assertEqual(card["value"], round(float(seconds) / 3600, 2))

	def test_support_charts(self):
		self.need("support")
		ring = _by_key(self.after["support"]["charts"])["open_by_priority"]
		self.assertEqual(ring["type"], "ring" if 2 <= len(ring["labels"]) <= 5 else "hbar")
		old = _by_key(self.before["support"]["charts"]).get("open_by_priority")
		old_low = (
			dict(zip(old["labels"], old["series"][0]["values"], strict=True)).get("Low", 0) if old else 0
		)
		self.assertEqual(
			dict(zip(ring["labels"], ring["series"][0]["values"], strict=True))["Low"] - old_low, 1
		)
		weeks = _by_key(self.after["support"]["charts"])["opened_vs_closed_by_week"]
		self.assertEqual([s["name"] for s in weeks["series"]], ["Opened", "Closed"])
		self.assertEqual(len(weeks["labels"]), 8)
		old = _by_key(self.before["support"]["charts"])["opened_vs_closed_by_week"]["series"]
		self.assertEqual(weeks["series"][0]["values"][-1] - old[0]["values"][-1], 3)
		self.assertEqual(weeks["series"][1]["values"][-1] - old[1]["values"][-1], 1)

	# ---------------------------------------------------------------- permissions, availability, cache

	def test_user_missing_permission_gets_skips(self):
		self.need("sales")
		out = _fresh(self.company, "sales", USER)
		frappe.set_user("Administrator")
		skipped = {s["key"]: s["reason"] for s in out["skipped"]}
		self.assertIn("Quotation", skipped["quotations_open"])
		self.assertIn("Sales Invoice", skipped["avg_invoice_mtd"])
		self.assertIn("sales_by_item_group_mtd", skipped)
		self.assertEqual([c["key"] for c in out["cards"]], ["orders_mtd", "orders_to_deliver"])
		self.assertEqual([c["key"] for c in out["charts"]], ["orders_by_month"])

	def test_hr_skips_what_the_user_cannot_read(self):
		self.need("hr")
		out = _fresh(self.company, "hr", USER)
		frappe.set_user("Administrator")
		skipped = {s["key"]: s["reason"] for s in out["skipped"]}
		self.assertIn("Attendance", skipped["present_today"])
		self.assertIn("Leave Application", skipped["on_leave_today"])
		self.assertIn("active_employees", [c["key"] for c in out["cards"]])

	def test_department_without_its_app_is_refused(self):
		real = frappe.db.exists

		def missing(*names):
			def exists(doctype, name=None, *args, **kwargs):
				if doctype == "DocType" and name in names:
					return False
				return real(doctype, name, *args, **kwargs)

			return exists

		frappe.set_user("Administrator")
		cases = (
			("hr", ("Attendance", "Leave Application"), "HRMS"),
			("crm", ("Opportunity",), "ERPNext CRM"),
			("support", ("Issue", "HD Ticket"), "Helpdesk"),
			("stock", ("Bin",), "Bin"),
		)
		for department, names, hint in cases:
			with patch.object(frappe.db, "exists", missing(*names)):
				with self.assertRaises(ToolError) as e:
					business_dashboard(company=self.company, department=department)
			self.assertIn(f"The {department} dashboard needs", str(e.exception))
			self.assertIn(hint, str(e.exception))

	def test_unknown_department_is_refused(self):
		with self.assertRaises(ToolError):
			business_dashboard(company=self.company, department="payroll")

	def test_cache_is_per_department(self):
		self.need("sales")
		frappe.set_user("Administrator")
		keys = {dashboard_tools._cache_key(self.company, self.t, d) for d in CARD_KEYS} | {
			dashboard_tools._cache_key(self.company, self.t)
		}
		self.assertEqual(len(keys), len(CARD_KEYS) + 1)
		first = _fresh(self.company, "sales")
		self.assertEqual(business_dashboard(company=self.company, department="sales"), first)
		self.assertNotEqual(business_dashboard(company=self.company, department="buying"), first)

	def test_called_through_the_tool_dispatcher(self):
		self.need("support")
		frappe.set_user("Administrator")
		out = call_tool("business_dashboard", {"company": self.company, "department": "support"})
		self.assertEqual(out["department"], "support")
