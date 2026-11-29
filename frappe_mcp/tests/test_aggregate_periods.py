import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import report_defaults
from frappe_mcp.guards import ToolError
from frappe_mcp.tools import _bucket, _period_key, aggregate

MARK = "_mcp period test"


class TestAggregatePeriods(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		for d in ("2026-04-03", "2026-04-20", "2026-05-02"):
			frappe.get_doc({"doctype": "ToDo", "description": f"{MARK} {d}", "date": d}).insert()

	def tearDown(self):
		frappe.db.rollback()

	def _agg(self, **kw):
		return aggregate(
			doctype="ToDo",
			metrics=[{"function": "count", "field": "name"}],
			filters={"description": ["like", f"{MARK}%"]},
			**kw,
		)

	def test_months_fold_days(self):
		res = self._agg(group_by="date", period="month")
		self.assertEqual(res["period"], "month")
		self.assertEqual(
			[(r["period"], r["count_name"]) for r in res["rows"]], [("2026-04", 2), ("2026-05", 1)]
		)

	def test_group_by_as_a_one_item_list(self):
		res = self._agg(group_by=["date"], period="year")
		self.assertEqual([(r["period"], r["count_name"]) for r in res["rows"]], [("2026", 3)])

	def test_limit_keeps_the_latest_periods(self):
		res = self._agg(group_by="date", period="month", limit=1)
		self.assertEqual([r["period"] for r in res["rows"]], ["2026-05"])

	def test_bad_periods_are_explained(self):
		with self.assertRaisesRegex(ToolError, "period must be one of"):
			self._agg(group_by="date", period="fortnight")
		with self.assertRaisesRegex(ToolError, "needs group_by"):
			self._agg(period="month")
		with self.assertRaisesRegex(ToolError, "needs a date field"):
			self._agg(group_by="status", period="month")
		with self.assertRaisesRegex(ToolError, "one field"):
			self._agg(group_by=["date", "status"])

	def test_period_keys_and_true_averages(self):
		self.assertEqual(_period_key("2026-02-11", "quarter"), "2026-Q1")
		self.assertEqual(_period_key("2026-01-01", "week"), "2026-W01")
		rows = [
			{"posting_date": "2026-04-01", "_sum_x": 10, "_count_x": 1},
			{"posting_date": "2026-04-02", "_sum_x": 30, "_count_x": 3},
		]
		# 40 over 4 rows is 10, not the average of the daily averages (20)
		self.assertEqual(_bucket(rows, "posting_date", "month", [("avg", "x", "avg_x")])[0]["avg_x"], 10)


class TestGrossProfitDefaults(FrappeTestCase):
	def test_gross_profit_gets_dates_and_grouping(self):
		from unittest.mock import patch

		with patch.object(
			report_defaults, "_fiscal_year", return_value=("2026-2027", "2026-04-01", "2027-03-31")
		):
			out = report_defaults.fill("Gross Profit", {"company": "X"})
		self.assertEqual(out["from_date"], "2026-04-01")
		self.assertIn("to_date", out)
		self.assertEqual(out["group_by"], "Invoice")
