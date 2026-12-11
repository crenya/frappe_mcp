"""The accuracy check against seeded invoices, a credit note, a late purchase order and a bank
journal: every case must agree with the independent route. Also proves that a wrong expectation is
reported as a mismatch. Skipped when ERPNext is not installed."""

import unittest

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate, today

from frappe_mcp import accuracy
from frappe_mcp.tests import test_dashboard_tools as dash

SEEDED = dash.TestBusinessDashboard


class TestComparison(FrappeTestCase):
	def test_amounts_use_a_cent_tolerance(self):
		self.assertTrue(accuracy.same(100.004, 100.0))
		self.assertTrue(accuracy.same(-5.0, -5.009))
		self.assertFalse(accuracy.same(100.02, 100.0))

	def test_counts_are_exact(self):
		self.assertTrue(accuracy.same(7, 7, exact=True))
		self.assertFalse(accuracy.same(7.004, 7, exact=True))
		self.assertFalse(accuracy.same(8, 7, exact=True))

	def test_lists_and_dicts_compare_item_by_item(self):
		self.assertTrue(accuracy.same({"a": [1.0, 2.0]}, {"a": [1.001, 2.0]}))
		self.assertFalse(accuracy.same({"a": [1.0, 2.0]}, {"a": [1.0, 2.5]}))
		self.assertFalse(accuracy.same({"a": 1.0}, {"a": 1.0, "b": 0.0}))
		self.assertFalse(accuracy.same([1.0], [1.0, 2.0]))
		self.assertFalse(accuracy.same(None, 0.0))
		self.assertFalse(accuracy.same(True, 1.0))

	def test_a_deliberately_wrong_expectation_is_reported(self):
		right = accuracy.Case("t.right", "test", "q", "aggregate", lambda: 10.0, lambda: 10.0).run()
		wrong = accuracy.Case("t.wrong", "test", "q", "aggregate", lambda: 10.0, lambda: 10.5).run()
		self.assertTrue(right["ok"])
		self.assertFalse(wrong["ok"])
		self.assertEqual((wrong["got"], wrong["expected"]), (10.0, 10.5))
		wrong_count = accuracy.Case("t.count", "test", "q", "count_documents", lambda: 3, lambda: 4, True)
		self.assertFalse(wrong_count.run()["ok"])

	def test_a_tool_error_is_a_failed_case_not_a_crash(self):
		def boom():
			raise ValueError("no such thing")

		row = accuracy.Case("t.err", "test", "q", "aggregate", boom, lambda: 1.0).run()
		self.assertFalse(row["ok"])
		self.assertIn("no such thing", row["note"])

	def test_a_top_five_matcher_accepts_tied_customers_but_not_wrong_totals(self):
		totals = {"a": 10.0, "b": 5.0, "c": 5.0}
		compare = accuracy._top_matcher(lambda: totals, n=2)
		self.assertTrue(compare({"a": 10.0, "b": 5.0}, None))
		self.assertTrue(compare({"a": 10.0, "c": 5.0}, None))
		self.assertFalse(compare({"a": 10.0, "b": 6.0}, None))
		self.assertFalse(compare({"a": 10.0}, None))


@unittest.skipUnless("erpnext" in frappe.get_installed_apps(), "ERPNext is not installed")
class TestAccuracyCheck(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.company = dash._company()
		doc = frappe.get_cached_doc("Company", cls.company)
		cls.abbr, cls.currency = doc.abbr, doc.default_currency
		cls.cost_center = doc.cost_center or frappe.db.get_value(
			"Cost Center", {"company": cls.company, "is_group": 0}
		)
		for name in ("_masters", "_user", "_invoice", "_documents"):
			setattr(cls, name, classmethod(getattr(SEEDED, name).__func__))
		cls._masters()
		cls._user()
		cls._documents()
		cls._credit_note_and_late_order()
		cls.result = accuracy.run(company=cls.company)

	@classmethod
	def _credit_note_and_late_order(cls):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		original = frappe.get_all(
			"Sales Invoice",
			filters={"customer": dash.CUSTOMERS[1], "docstatus": 1, "is_return": 0, "posting_date": today()},
			pluck="name",
			limit=1,
		)[0]
		note = make_return_doc("Sales Invoice", original)
		note.items[0].qty = -1
		note.items[0].rate = 1000
		note.insert()
		note.submit()
		po = frappe.get_doc(
			{
				"doctype": "Purchase Order",
				"supplier": dash.SUPPLIER,
				"company": cls.company,
				"transaction_date": add_days(today(), -20),
				"schedule_date": add_days(today(), -5),
				"items": [
					{
						"item_code": dash.ITEM,
						"qty": 1,
						"rate": 10,
						"schedule_date": add_days(today(), -5),
						"cost_center": cls.cost_center,
					}
				],
			}
		)
		if po.meta.has_field("bill_no"):  # this site's own mandatory field
			po.bill_no = "_mcp accuracy"
		po.insert()
		po.submit()

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		super().tearDownClass()

	def case(self, id):
		return next(c for c in self.result["cases"] if c["id"] == id)

	def test_every_case_agrees_with_the_books(self):
		failed = [c for c in self.result["cases"] if not c["ok"]]
		self.assertEqual(failed, [])
		self.assertEqual(self.result["failed"], 0)
		self.assertEqual(self.result["passed"], len(self.result["cases"]))

	def test_shape_and_size(self):
		out = self.result
		self.assertEqual(set(out), {"site", "company", "as_of", "passed", "failed", "cases"})
		self.assertEqual((out["company"], out["as_of"]), (self.company, today()))
		self.assertTrue(30 <= len(out["cases"]) <= 120)
		ids = [c["id"] for c in out["cases"]]
		self.assertEqual(len(ids), len(set(ids)))
		for c in out["cases"]:
			self.assertEqual(set(c), {"id", "area", "question", "tool", "got", "expected", "ok", "note"})
		self.assertEqual(
			{c["area"] for c in out["cases"]},
			{
				"sales",
				"receivables",
				"payables",
				"cash",
				"stock",
				"buying",
				"basis",
				"dashboard",
				"compare",
				"report files",
				"cash_flow",
				"department",
				"hr",
				"accounts",
			},
		)

	def test_the_seeded_figures_are_in_the_answers(self):
		# the checks are not vacuous: the data seeded here shows up in what the tools said
		self.assertGreaterEqual(self.case("receivables.total")["got"], 2 * dash.BIG - 1_000_000)
		self.assertGreaterEqual(self.case("receivables.ageing.over_90")["got"], 90)
		self.assertGreaterEqual(self.case("payables.due_7d")["got"], 321)
		self.assertGreaterEqual(
			self.case("cash.balance.today")["got"] - self.case("cash.balance.30d_ago")["got"], 200
		)
		self.assertGreaterEqual(self.case("buying.late_purchase_orders")["got"], 1)

	def test_credit_notes_are_netted(self):
		got = self.case("sales.credit_notes_netted")["got"]
		self.assertLessEqual(got["credit_notes"], -1000)  # the note seeded today
		self.assertGreater(got["invoices"], 0)
		self.assertAlmostEqual(got["net"], got["invoices"] + got["credit_notes"], places=2)

	def test_report_is_for_system_managers_only(self):
		frappe.flags.in_test = False  # only_for lets everyone through while testing
		try:
			frappe.set_user(dash.USER)
			with self.assertRaises(frappe.PermissionError):
				accuracy.report(company=self.company)
			frappe.set_user("Administrator")
			out = accuracy.report(company=self.company)
		finally:
			frappe.flags.in_test = True
		self.assertEqual(out["company"], self.company)
		self.assertEqual(out["failed"], 0)

	def test_a_wrong_figure_in_a_real_case_is_caught(self):
		case = next(
			c for c in accuracy.build_cases(self.company, getdate(today())) if c.id == "payables.total"
		)
		case.truth = lambda: 1.0
		self.assertFalse(case.run()["ok"])
