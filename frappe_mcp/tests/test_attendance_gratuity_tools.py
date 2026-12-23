"""explain_attendance (seeded shift, check-ins inserted the HRMS way) and explain_gratuity (seeded rule and slip,
checked against HRMS's own calculation). Skipped when HRMS is not installed or there is no Company."""

import datetime
import unittest
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, add_years, get_datetime, getdate, now_datetime, today

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

SHIFT = "_mcp Explain Shift"
HOLIDAYS = "_mcp Explain Attendance Holidays"
COMPONENT = "_mcp Gratuity Basic"
RULE = "_mcp Explain Gratuity Rule"


def _company():
	if frappe.db.exists("Company", "EXTRA APPAREL STORE"):
		return "EXTRA APPAREL STORE"
	rows = frappe.get_all("Company", pluck="name", order_by="creation asc", limit=1)
	return rows[0] if rows else None


def _employee(company, joined, **extra):
	emp = frappe.get_doc(
		{
			"doctype": "Employee",
			"first_name": "MCP Explain",
			"last_name": frappe.generate_hash(length=6),
			"company": company,
			"gender": frappe.db.get_value("Gender", {}) or "Male",
			"date_of_birth": "1990-01-01",
			"date_of_joining": joined,
			"status": "Active",
			**extra,
		}
	)
	emp.flags.ignore_mandatory = True
	emp.insert()
	return emp.name


class _HR(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if "hrms" not in frappe.get_installed_apps():
			raise unittest.SkipTest("HRMS is not installed")
		frappe.set_user("Administrator")
		cls.company = _company()
		if not cls.company:
			raise unittest.SkipTest("needs a Company")

	def setUp(self):
		frappe.set_user("Administrator")


class TestExplainAttendance(_HR):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Holiday List", HOLIDAYS):
			frappe.get_doc(
				{
					"doctype": "Holiday List",
					"holiday_list_name": HOLIDAYS,
					"from_date": add_days(today(), -60),
					"to_date": add_days(today(), 60),
				}
			).insert()
		if not frappe.db.exists("Shift Type", SHIFT):
			frappe.get_doc(
				{
					"doctype": "Shift Type",
					"name": SHIFT,
					"start_time": "09:00:00",
					"end_time": "17:00:00",
					"holiday_list": HOLIDAYS,
					"enable_auto_attendance": 1,
					"process_attendance_after": add_days(today(), -60),
					"last_sync_of_checkin": now_datetime(),
					"begin_check_in_before_shift_start_time": 60,
					"allow_check_out_after_shift_end_time": 60,
					"working_hours_threshold_for_absent": 4,
					"working_hours_threshold_for_half_day": 6,
					"determine_check_in_and_check_out": "Alternating entries as IN and OUT during the same shift",
					"working_hours_calculation_based_on": "First Check-in and Last Check-out",
					"enable_late_entry_marking": 1,
					"late_entry_grace_period": 15,
				}
			).insert()
		cls.employee = _employee(
			cls.company, add_days(today(), -400), default_shift=SHIFT, holiday_list=HOLIDAYS
		)

	def _checkin(self, day, hhmm, log_type):
		h, m = hhmm.split(":")
		frappe.get_doc(
			{
				"doctype": "Employee Checkin",
				"employee": self.employee,
				"time": datetime.datetime.combine(getdate(day), datetime.time(int(h), int(m))),
				"log_type": log_type,
			}
		).insert()

	def _explain(self, day):
		return call_tool("explain_attendance", {"employee": self.employee, "date": str(day)})

	def _causes(self, r):
		return {c["cause"]: c for c in r["causes"]}

	def test_short_day_is_absent_and_late(self):
		day = add_days(today(), -3)
		self._checkin(day, "09:30", "IN")
		self._checkin(day, "12:00", "OUT")
		r = self._explain(day)
		self.assertEqual(r["shift_type"], SHIFT)
		causes = self._causes(r)
		self.assertIn("4", causes["below_threshold"]["detail"])
		self.assertIn("late_entry", causes)
		self.assertIn("Worked 2:30", " ".join(r["steps"]))

	def test_single_checkin(self):
		day = add_days(today(), -4)
		self._checkin(day, "09:05", "IN")
		self.assertIn("single_checkin", self._causes(self._explain(day)))

	def test_no_checkins(self):
		self.assertIn("no_checkins", self._causes(self._explain(add_days(today(), -5))))

	def test_checkin_outside_the_shift(self):
		day = add_days(today(), -6)
		self._checkin(day, "09:00", "IN")
		self._checkin(day, "17:30", "OUT")
		self._checkin(day, "21:00", "IN")
		causes = self._causes(self._explain(day))
		self.assertTrue({"checkin_without_shift", "checkin_in_other_shift_day"} & set(causes))

	def test_not_processed_yet(self):
		day = add_days(today(), -2)
		self._checkin(day, "09:00", "IN")
		self._checkin(day, "17:00", "OUT")
		frappe.db.set_value("Shift Type", SHIFT, "last_sync_of_checkin", get_datetime(add_days(today(), -3)))
		frappe.clear_document_cache("Shift Type", SHIFT)
		self.assertIn("not_processed_yet", self._causes(self._explain(day)))


class TestExplainGratuity(_HR):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Salary Component", COMPONENT):
			frappe.get_doc(
				{
					"doctype": "Salary Component",
					"salary_component": COMPONENT,
					"salary_component_abbr": "MGB",
					"type": "Earning",
				}
			).insert()
		if not frappe.db.exists("Gratuity Rule", RULE):
			frappe.get_doc(
				{
					"doctype": "Gratuity Rule",
					"name": RULE,
					"calculate_gratuity_amount_based_on": "Sum of all previous slabs",
					"work_experience_calculation_function": "Round off Work Experience",
					"total_working_days_per_year": 365,
					"minimum_year_for_gratuity": 1,
					"applicable_earnings_component": [{"salary_component": COMPONENT}],
					"gratuity_rule_slabs": [
						{"from_year": 0, "to_year": 5, "fraction_of_applicable_earnings": 0.5},
						{"from_year": 5, "to_year": 0, "fraction_of_applicable_earnings": 1},
					],
				}
			).insert()
		cls.employee = _employee(cls.company, add_years(today(), -7), relieving_date=today())
		slip = frappe.get_doc(
			{
				"doctype": "Salary Slip",
				"employee": cls.employee,
				"company": cls.company,
				"posting_date": today(),
				"start_date": add_days(today(), -30),
				"end_date": today(),
				"earnings": [
					{"salary_component": COMPONENT, "abbr": "MGB", "default_amount": 1000, "amount": 1000}
				],
				"status": "Submitted",
			}
		)
		slip.set_new_name()
		slip.docstatus = 1
		slip.db_insert()
		for row in slip.get_all_children():
			row.parent = slip.name
			row.db_insert()

	def _explain(self, **args):
		with patch("frappe_mcp.guards.has_payroll_access", return_value=True):
			return call_tool("explain_gratuity", {"employee": self.employee, "gratuity_rule": RULE, **args})

	def test_sum_of_slabs_matches_hrms(self):
		r = self._explain()
		self.assertEqual(r["years"], 7)
		# 5 years at 0.5 + 2 years at 1, on 1,000
		self.assertAlmostEqual(r["amount"], 4500, places=2)
		self.assertEqual([s["amount"] for s in r["slabs"]], [2500, 2000])
		g = frappe.new_doc("Gratuity")
		g.employee, g.gratuity_rule = self.employee, RULE
		self.assertAlmostEqual(g.get_gratuity_amount(7), r["amount"], places=2)

	def test_estimate_before_relieving(self):
		r = self._explain(relieving_date=str(add_years(today(), -6)))
		self.assertEqual(r["years"], 1)
		self.assertAlmostEqual(r["amount"], 500, places=2)

	def test_needs_permission_on_the_salary_slip(self):
		real = frappe.has_permission

		def no_slips(doctype, *args, **kwargs):
			return (
				False
				if doctype == "Salary Slip" and args[:1] == ("read",) and len(args) > 1
				else real(doctype, *args, **kwargs)
			)

		with patch("frappe_mcp.gratuity_tools.frappe.has_permission", side_effect=no_slips):
			with self.assertRaisesRegex(ToolError, "Salary Slip"):
				self._explain()

	def test_needs_payroll_access(self):
		with patch("frappe_mcp.guards.has_payroll_access", return_value=False):
			with self.assertRaises(ToolError):
				call_tool("explain_gratuity", {"employee": self.employee, "gratuity_rule": RULE})
