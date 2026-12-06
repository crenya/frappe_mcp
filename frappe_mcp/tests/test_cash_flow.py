"""cash_flow against seeded bank journals in a ledger account of its own, and as a user without GL Entry access."""

import unittest

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, get_first_day, getdate, today

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import available_tools, call_tool

USER = "mcp-flow-limited@example.com"
ROLE = "MCP Flow Reader"
FLOW_BANK = "MCP Flow Bank"
CUSTOMER = "_mcp Flow Customer"


def _month_day(back, day):
	return add_days(get_first_day(getdate(today()), d_months=-back), day - 1)


@unittest.skipUnless("erpnext" in frappe.get_installed_apps(), "ERPNext is not installed")
class TestCashFlow(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.company = frappe.get_all("Company", pluck="name", order_by="creation asc", limit=1)[0]
		doc = frappe.get_cached_doc("Company", cls.company)
		cls.abbr, cls.currency = doc.abbr, doc.default_currency
		cls.t = getdate(today())
		group = frappe.db.get_value(
			"Account", {"company": cls.company, "account_type": "Bank", "is_group": 1}
		) or frappe.db.get_value("Account", {"company": cls.company, "root_type": "Asset", "is_group": 1})
		cls.bank = f"{FLOW_BANK} - {cls.abbr}"
		if not frappe.db.exists("Account", cls.bank):
			frappe.get_doc(
				{
					"doctype": "Account",
					"account_name": FLOW_BANK,
					"parent_account": group,
					"company": cls.company,
					"account_type": "Bank",
					"account_currency": cls.currency,
				}
			).insert()
		cls.income = frappe.db.get_value(
			"Account", {"company": cls.company, "root_type": "Income", "is_group": 0}
		)
		cls.expense = frappe.db.get_value(
			"Account", {"company": cls.company, "root_type": "Expense", "is_group": 0}
		)
		cls.cost_center = doc.cost_center or frappe.db.get_value(
			"Cost Center", {"company": cls.company, "is_group": 0}
		)
		if not frappe.db.exists("Journal Entry Account", {"account": cls.bank}):
			# (months back, day, amount, side): +1000 and -200 in month -4, +500 in -2, -300 in -1, +50 now
			cls.seed = [(4, 3, 1000, "in"), (4, 9, 200, "out"), (2, 5, 500, "in"), (1, 7, 300, "out")]
			cls.seed.append((0, 1, 50, "in"))
			for back, day, amount, side in cls.seed:
				cls._journal(back, day, amount, side)
		cls._user()

	@classmethod
	def _journal(cls, back, day, amount, side):
		posting = min(_month_day(back, day), cls.t)
		bank = {"account": cls.bank}
		bank["debit_in_account_currency" if side == "in" else "credit_in_account_currency"] = amount
		other = {"account": cls.income if side == "in" else cls.expense, "cost_center": cls.cost_center}
		other["credit_in_account_currency" if side == "in" else "debit_in_account_currency"] = amount
		frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": cls.company,
				"posting_date": posting,
				"voucher_type": "Journal Entry",
				"accounts": [bank, other],
			}
		).insert().submit()

	@classmethod
	def _user(cls):
		"""A user who reads Company and Account but not GL Entry."""
		from frappe.permissions import add_permission

		if not frappe.db.exists("Role", ROLE):
			frappe.get_doc({"doctype": "Role", "role_name": ROLE}).insert()
		for doctype in ("Company", "Account"):
			add_permission(doctype, ROLE, 0)
		if not frappe.db.exists("User", USER):
			frappe.get_doc(
				{"doctype": "User", "email": USER, "first_name": "Flow", "send_welcome_email": 0}
			).insert()
		frappe.get_doc("User", USER).add_roles(ROLE)
		frappe.clear_cache()

	def setUp(self):
		frappe.set_user("Administrator")

	def flow(self, **extra):
		return call_tool(
			"cash_flow", {"company": self.company, "accounts": [self.bank], "months": 6, **extra}
		)

	def sql_balance(self, on):
		value = frappe.db.sql(
			"""select sum(debit) - sum(credit) from `tabGL Entry`
			where is_cancelled = 0 and company = %s and account = %s and posting_date <= %s""",
			(self.company, self.bank, on),
		)[0][0]
		return round(float(value or 0), 2)

	def test_offered(self):
		self.assertIn("cash_flow", available_tools())

	def test_shape(self):
		out = self.flow()
		self.assertEqual(
			set(out) - {"basis", "accounts"}, {"company", "currency", "months", "top_in", "top_out", "chart"}
		)
		self.assertEqual((out["company"], out["currency"]), (self.company, self.currency))
		self.assertEqual(out["accounts"], [self.bank])
		self.assertEqual(len(out["months"]), 6)
		for m in out["months"]:
			self.assertEqual(set(m), {"label", "from", "to", "opening", "in", "out", "net", "closing"})
		self.assertEqual(out["months"][-1]["label"], self.t.strftime("%b %y"))
		self.assertEqual(out["months"][-1]["to"], str(self.t))
		self.assertTrue(out["basis"]["doctype"] == "GL Entry" and out["basis"]["open"])

	def test_months_follow_the_ledger(self):
		months = self.flow()["months"]
		# six months: -5 .. 0
		by_back = {5 - i: m for i, m in enumerate(months)}
		self.assertEqual((by_back[5]["in"], by_back[5]["out"], by_back[5]["closing"]), (0, 0, 0))
		self.assertEqual(
			(by_back[4]["in"], by_back[4]["out"], by_back[4]["net"], by_back[4]["closing"]),
			(1000, 200, 800, 800),
		)
		self.assertEqual((by_back[3]["net"], by_back[3]["closing"]), (0, 800))
		self.assertEqual((by_back[2]["net"], by_back[2]["closing"]), (500, 1300))
		self.assertEqual((by_back[1]["net"], by_back[1]["closing"]), (-300, 1000))
		self.assertEqual((by_back[0]["net"], by_back[0]["closing"]), (50, 1050))

	def test_closing_is_the_ledger_balance_and_in_minus_out_is_net(self):
		prev = None
		for m in self.flow(months=12)["months"]:
			self.assertEqual(m["closing"], self.sql_balance(m["to"]), m["label"])
			self.assertAlmostEqual(m["in"] - m["out"], m["net"], places=2)
			self.assertAlmostEqual(m["opening"] + m["net"], m["closing"], places=2)
			if prev:
				self.assertEqual(m["opening"], prev["closing"])
			prev = m

	def test_opening_counts_earlier_months(self):
		first = self.flow(months=2)["months"][0]
		self.assertEqual(first["opening"], 1300)
		self.assertEqual(first["opening"], self.sql_balance(add_days(getdate(first["from"]), -1)))

	def test_top_sources_per_month(self):
		out = self.flow()
		self.assertEqual([t["month"] for t in out["top_in"]], [m["label"] for m in out["months"]])
		busy = out["top_in"][1]["sources"]  # month -4
		self.assertEqual(busy, [{"source": self.income, "type": "Account", "amount": 1000.0}])
		self.assertEqual(
			out["top_out"][1]["sources"], [{"source": self.expense, "type": "Account", "amount": 200.0}]
		)
		self.assertEqual(out["top_in"][0]["sources"], [])
		for t in out["top_in"] + out["top_out"]:
			self.assertLessEqual(len(t["sources"]), 5)

	def test_chart_spec(self):
		out = self.flow()
		chart = out["chart"]
		self.assertEqual(set(chart), {"type", "title", "unit", "labels", "series", "start", "end", "basis"})
		self.assertEqual(
			(chart["type"], chart["title"], chart["unit"]), ("waterfall", "Cash flow", self.currency)
		)
		self.assertEqual(chart["labels"], [m["label"] for m in out["months"]])
		self.assertEqual(chart["series"], [{"name": "Net", "values": [m["net"] for m in out["months"]]}])
		self.assertEqual(
			(chart["start"], chart["end"]), (out["months"][0]["opening"], out["months"][-1]["closing"])
		)
		self.assertAlmostEqual(chart["start"] + sum(chart["series"][0]["values"]), chart["end"], places=2)
		self.assertTrue(chart["basis"]["doctype"])

	def test_default_accounts_are_all_bank_and_cash(self):
		out = call_tool("cash_flow", {"company": self.company, "months": 3})
		self.assertIn(self.bank, out["accounts"])
		self.assertEqual(
			sorted(out["accounts"]),
			sorted(
				frappe.get_all(
					"Account",
					{"company": self.company, "is_group": 0, "account_type": ["in", ["Bank", "Cash"]]},
					pluck="name",
				)
			),
		)

	def test_account_by_part_of_its_name_and_unknown_account(self):
		out = call_tool("cash_flow", {"company": self.company, "accounts": [FLOW_BANK], "months": 1})
		self.assertEqual(out["accounts"], [self.bank])
		with self.assertRaises(ToolError):
			call_tool("cash_flow", {"company": self.company, "accounts": ["No Such Bank"]})

	def test_months_are_limited(self):
		for bad in (0, 25, "x"):
			with self.assertRaises(ToolError):
				self.flow(months=bad)
		self.assertEqual(len(self.flow(months=24)["months"]), 24)

	def test_user_without_gl_entry_read_is_refused(self):
		frappe.set_user(USER)
		with self.assertRaises(ToolError) as e:
			call_tool("cash_flow", {"company": self.company})
		self.assertIn("GL Entry", str(e.exception))
