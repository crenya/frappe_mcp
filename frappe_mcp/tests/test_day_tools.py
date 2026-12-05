from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate, today

from frappe_mcp import day_tools
from frappe_mcp.tools import available_tools, call_tool

USER = "mcp-day@example.com"


class TestMyDay(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("User", USER):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": USER,
					"first_name": "Asha",
					"last_name": "Day",
					"send_welcome_email": 0,
				}
			).insert(ignore_permissions=True)

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_offered(self):
		self.assertIn("my_day", available_tools())

	def test_user_without_roles_sees_own_tasks_and_skips_the_rest(self):
		frappe.get_doc(
			{
				"doctype": "ToDo",
				"description": "Call Al Noor about the October invoice",
				"allocated_to": USER,
				"date": add_days(today(), -1),
			}
		).insert(ignore_permissions=True)
		frappe.set_user(USER)
		result = day_tools.my_day()
		self.assertEqual(result["user"]["first_name"], "Asha")
		todo = next(i for i in result["items"] if i["key"] == "todos_due")
		self.assertEqual(todo["severity"], "high")
		self.assertIn("Al Noor", todo["records"][0]["label"])
		self.assertIn("receivables", result["skipped"])
		self.assertFalse([i for i in result["items"] if i["department"] == "Accounts"])

	def test_administrator_runs_every_check(self):
		result = day_tools.my_day()
		# payroll DocTypes may be blocked in MCP Settings
		blocked = [c for c in result["skipped"] if c != "salary_structures"]
		self.assertFalse(blocked)
		self.assertIn("receivables", result["checked"])
		self.assertIn("holidays", result["checked"])
		severities = [day_tools.SEVERITY_ORDER[i["severity"]] for i in result["items"]]
		self.assertEqual(severities, sorted(severities))
		for item in result["items"]:
			self.assertTrue(item["prompt"])
			self.assertLessEqual(len(item["records"]), day_tools.RECORDS_PER_ITEM)

	def test_a_blocked_doctype_hides_only_its_own_check(self):
		# Salary Structure Assignment and Leave Application are HRMS's; without it my_day leaves the checks out
		if not frappe.db.exists("DocType", "Salary Structure Assignment"):
			self.skipTest("HRMS is not installed")
		real = day_tools.query

		def blocking(doctype, *args, **kwargs):
			if doctype == "Salary Structure Assignment":
				raise day_tools.ToolError("blocked")
			return real(doctype, *args, **kwargs)

		with patch.object(day_tools, "query", blocking):
			result = day_tools.my_day()
		self.assertIn("salary_structures", result["skipped"])
		self.assertIn("holidays", result["checked"])
		self.assertIn("open_leave", result["checked"])

	def test_through_call_tool(self):
		result = call_tool("my_day", {"limit": 3})
		self.assertLessEqual(len(result["items"]), 3)

	def test_holiday_list_ending(self):
		as_of = getdate("2026-10-29")
		employees = [frappe._dict(name="E1", company="C1", holiday_list=None)]

		def fake_query(doctype, filters, fields, order_by=None, limit=None):
			if doctype == "Company":
				return [frappe._dict(name="C1", default_holiday_list="HL 2026")]
			return [frappe._dict(name="HL 2026", to_date=getdate("2026-12-31"))]

		with patch.object(day_tools, "query", fake_query):
			items = day_tools._holiday_lists(employees, as_of)
		self.assertEqual([i["key"] for i in items], [])  # ends in 63 days: not yet

		with patch.object(day_tools, "query", fake_query):
			items = day_tools._holiday_lists(employees, getdate("2026-11-20"))
		self.assertEqual(items[0]["key"], "holiday_list_ending")
		self.assertEqual(items[0]["severity"], "medium")
		self.assertEqual(items[0]["records"][0]["name"], "HL 2026")


class TestMyDayActions(FrappeTestCase):
	"""Fix buttons on every item, the new checks, and one broken check never hiding the rest."""

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_every_action_is_a_do_or_a_site_path(self):
		result = day_tools.my_day()
		for item in result["items"]:
			for action in item["actions"]:
				self.assertTrue(action["label"], item["key"])
				self.assertEqual(len(set(action) & {"do", "open"}), 1, action)
				if "open" in action:
					self.assertTrue(action["open"].startswith("/app/"), action)
					self.assertNotIn(" ", action["open"])

	def test_items_get_default_buttons(self):
		frappe.get_doc(
			{
				"doctype": "ToDo",
				"description": "_mcp day buttons",
				"allocated_to": "Administrator",
				"date": add_days(today(), -1),
			}
		).insert(ignore_permissions=True)
		todo = next(i for i in day_tools.my_day()["items"] if i["key"] == "todos_due")
		self.assertEqual(todo["actions"][0]["open"], "/app/todo?status=Open")
		frappe.db.rollback()

	def test_a_crashing_check_is_logged_and_skipped(self):
		def broken(user, as_of):
			raise RuntimeError("a customised site")

		checks = (*day_tools.CHECKS, (broken, (), ()))
		with patch.object(day_tools, "CHECKS", checks):
			result = day_tools.my_day()
		self.assertIn("broken", result["skipped"])
		self.assertIn("todos", result["checked"])

	def test_new_checks_shape(self):
		as_of = getdate(today())
		rows = [
			frappe._dict(name="PINV-1", supplier="S", bill_no="B1"),
			frappe._dict(name="PINV-1", supplier="S", bill_no="B1"),
		]
		with patch.object(day_tools, "query", lambda *a, **k: rows):
			bills = day_tools._bill_lines_without_item("Administrator", as_of)
		self.assertEqual(bills[0]["count"], 1)  # one bill, two lines
		self.assertEqual(bills[0]["key"], "bill_lines_without_item")
		self.assertTrue(any("do" in a for a in bills[0]["actions"]))
		late = [frappe._dict(name="SO-1", customer_name="C", delivery_date=add_days(as_of, -10))]
		with patch.object(day_tools, "query", lambda *a, **k: late):
			item = day_tools._late_deliveries("Administrator", as_of)[0]
		self.assertEqual((item["severity"], item["count"]), ("high", 1))
		with patch.object(day_tools, "query", lambda *a, **k: []):
			self.assertEqual(day_tools._bank_unreconciled("Administrator", as_of), [])


def _it(key, count, title=None, amount=None, ref=None):
	item = {"key": key, "count": count, "title": title or key}
	if amount is not None:
		item["amount"] = amount
	if ref:
		item["ref"] = ref
	return item


class TestSinceYesterday(FrappeTestCase):
	"""The delta between two morning summaries, as pure functions."""

	def test_snapshot_keeps_key_count_amount_and_title(self):
		snapshot = day_tools.snapshot_of(
			[
				_it("overdue_receivables", 4, "4 overdue", 1200.5),
				_it("todos_due", 2),
				_it("metric_alert", 1, ref="A1"),
			]
		)
		self.assertEqual(
			snapshot,
			{
				"overdue_receivables": {"count": 4, "amount": 1200.5, "title": "4 overdue"},
				"todos_due": {"count": 2, "amount": None, "title": "todos_due"},
				"metric_alert:A1": {"count": 1, "amount": None, "title": "metric_alert"},
			},
		)

	def test_new_up_down_same_and_cleared(self):
		previous = {
			"a": {"count": 2, "amount": None, "title": "A items"},
			"b": {"count": 5, "amount": None, "title": "B items"},
			"c": {"count": 1, "amount": None, "title": "C items"},
			"gone": {"count": 3, "amount": None, "title": "Gone items"},
		}
		items = [_it("a", 5), _it("b", 3), _it("c", 1), _it("fresh", 4)]
		changes, cleared = day_tools.changes_since(previous, items)
		self.assertEqual(changes["a"], {"status": "up", "delta": 3})
		self.assertEqual(changes["b"], {"status": "down", "delta": -2})
		self.assertEqual(changes["c"], {"status": "same", "delta": 0})
		self.assertEqual(changes["fresh"], {"status": "new", "delta": 4})
		self.assertEqual(cleared, [{"key": "gone", "title": "Gone items"}])

	def test_no_earlier_snapshot_compares_nothing(self):
		self.assertEqual(day_tools.changes_since(None, [_it("a", 1)]), ({}, []))
		# an earlier summary that listed nothing makes everything new
		changes, cleared = day_tools.changes_since({}, [_it("a", 1)])
		self.assertEqual((changes["a"]["status"], cleared), ("new", []))

	def test_items_that_share_a_key_are_told_apart_by_ref(self):
		previous = day_tools.snapshot_of([_it("metric_alert", 1, ref="A1")])
		changes, cleared = day_tools.changes_since(previous, [_it("metric_alert", 1, ref="A2")])
		self.assertEqual(changes["metric_alert:A2"]["status"], "new")
		self.assertEqual([c["key"] for c in cleared], ["metric_alert:A1"])

	def test_my_day_without_since_is_unchanged(self):
		result = day_tools.my_day()
		self.assertNotIn("cleared", result)
		self.assertFalse([i for i in result["items"] if "change" in i])

	def test_my_day_with_since_marks_items_and_lists_cleared(self):
		result = day_tools.my_day(since={"vanished": {"count": 2, "amount": None, "title": "Old news"}})
		self.assertEqual(result["cleared"], [{"key": "vanished", "title": "Old news"}])
		for item in result["items"]:
			self.assertEqual(item["change"]["status"], "new")
