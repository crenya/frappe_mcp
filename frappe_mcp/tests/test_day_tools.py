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
