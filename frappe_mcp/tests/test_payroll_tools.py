"""explain_net_pay against a seeded Salary Slip (stored as HRMS stores one, without building a salary structure).
Salary Slip is blocked by default: one test checks the refusal, the others open it through Payroll Roles.
Skipped when HRMS is not installed or there is no Company."""

import unittest
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, get_first_day, get_last_day, today

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool


def _company():
	if frappe.db.exists("Company", "EXTRA APPAREL STORE"):
		return "EXTRA APPAREL STORE"
	rows = frappe.get_all("Company", pluck="name", order_by="creation asc", limit=1)
	return rows[0] if rows else None


def _detail(component, abbr, full, amount, depends=1, **extra):
	return {
		"salary_component": component,
		"abbr": abbr,
		"default_amount": full,
		"amount": amount,
		"depends_on_payment_days": depends,
		**extra,
	}


@unittest.skipUnless("hrms" in frappe.get_installed_apps(), "HRMS is not installed")
class TestExplainNetPay(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.company = _company()
		if not cls.company:
			raise unittest.SkipTest("needs a Company")
		emp = frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": "MCP Pay",
				"last_name": frappe.generate_hash(length=6),
				"company": cls.company,
				"gender": frappe.db.get_value("Gender", {}) or "Male",
				"date_of_birth": "1990-01-01",
				"date_of_joining": add_days(get_first_day(today()), -400),
				"status": "Active",
			}
		)
		emp.flags.ignore_mandatory = True
		emp.insert()
		cls.employee = emp.name
		# 70,000 basic over 26 working days, 2 days of leave without pay: 70,000 x 24 / 26 = 64,615.38
		slip = frappe.get_doc(
			{
				"doctype": "Salary Slip",
				"employee": cls.employee,
				"employee_name": emp.employee_name,
				"company": cls.company,
				"currency": frappe.get_cached_value("Company", cls.company, "default_currency"),
				"posting_date": today(),
				"start_date": get_first_day(today()),
				"end_date": get_last_day(today()),
				"total_working_days": 26,
				"leave_without_pay": 2,
				"payment_days": 24,
				"absent_days": 0,
				"earnings": [
					_detail("_mcp Basic", "B", 70000, 64615.38),
					_detail("_mcp Allowance", "AL", 5000, 5000, depends=0),
					_detail(
						"_mcp Bonus",
						"BO",
						0,
						3000,
						depends=0,
						additional_salary="_mcp-ADS-1",
						additional_amount=3000,
					),
				],
				"deductions": [_detail("_mcp PF", "PF", 8400, 7753.85)],
				"gross_pay": 72615.38,
				"total_deduction": 7753.85,
				"net_pay": 64861.53,
				"rounded_total": 64862,
				"status": "Draft",
			}
		)
		slip.set_new_name()
		slip.docstatus = 0
		slip.db_insert()
		for row in slip.get_all_children():
			row.parent = slip.name
			row.db_insert()
		cls.slip = slip.name

	def setUp(self):
		frappe.set_user("Administrator")

	def _explain(self, **args):
		with patch("frappe_mcp.guards.has_payroll_access", return_value=True):
			return call_tool("explain_net_pay", args or {"salary_slip": self.slip})

	def test_blocked_without_payroll_roles(self):
		with patch("frappe_mcp.guards.has_payroll_access", return_value=False):
			with self.assertRaises(ToolError):
				call_tool("explain_net_pay", {"salary_slip": self.slip})

	def test_proration_by_payment_days(self):
		r = self._explain()
		basic = next(e for e in r["earnings"] if e["component"] == "_mcp Basic")
		self.assertEqual(basic["how"], "70,000.00 x 24 / 26 = 64,615.38")
		text = " ".join(r["steps"])
		self.assertIn("payment days 24", text)
		self.assertIn("= net pay", text)
		self.assertIn("64,861.53", text)

	def test_causes(self):
		causes = {c["cause"]: c for c in self._explain()["causes"]}
		self.assertIn("2 day(s) of leave without pay", causes["fewer_payment_days"]["detail"])
		self.assertIn("_mcp Allowance", causes["not_prorated"]["detail"])
		self.assertIn("_mcp-ADS-1", causes["additional_salary"]["detail"])

	def test_by_employee_and_date(self):
		r = self._explain(employee=self.employee, date=today())
		self.assertEqual(r["salary_slip"], self.slip)

	def test_no_slip(self):
		with self.assertRaises(ToolError):
			self._explain(employee=self.employee, date="2001-01-15")
