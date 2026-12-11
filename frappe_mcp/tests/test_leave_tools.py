"""explain_leave_balance against a seeded employee, leave type, allocation and applications. Skipped when
HRMS is not installed or there is no Company."""

import unittest

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

LEAVE = "_mcp Explain Leave"
OTHER = "_mcp Explain Other Leave"
HOLIDAYS = "_mcp Explain Holidays"
EMAIL = "mcp_explain_leave@example.com"


def _company():
	if frappe.db.exists("Company", "EXTRA APPAREL STORE"):
		return "EXTRA APPAREL STORE"
	rows = frappe.get_all("Company", pluck="name", order_by="creation asc", limit=1)
	return rows[0] if rows else None


@unittest.skipUnless("hrms" in frappe.get_installed_apps(), "HRMS is not installed")
class TestExplainLeaveBalance(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.company = _company()
		if not cls.company:
			raise unittest.SkipTest("needs a Company")
		start, end = add_days(today(), -180), add_days(today(), 180)
		if not frappe.db.exists("Holiday List", HOLIDAYS):
			frappe.get_doc(
				{"doctype": "Holiday List", "holiday_list_name": HOLIDAYS, "from_date": start, "to_date": end}
			).insert()
		for name in (LEAVE, OTHER):
			if not frappe.db.exists("Leave Type", name):
				frappe.get_doc(
					{
						"doctype": "Leave Type",
						"leave_type_name": name,
						"include_holiday": 1,
						"max_leaves_allowed": 0,
					}
				).insert()
		emp = frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": "MCP Leave",
				"last_name": frappe.generate_hash(length=6),
				"company": cls.company,
				"gender": frappe.db.get_value("Gender", {}) or "Male",
				"date_of_birth": "1990-01-01",
				"date_of_joining": add_days(today(), -400),
				"status": "Active",
				"holiday_list": HOLIDAYS,
			}
		)
		emp.flags.ignore_mandatory = True  # sites add their own mandatory fields
		emp.insert()
		cls.employee = emp.name
		# seeded as submitted documents with their ledger rows, the way HRMS writes them, without HRMS's
		# validations (they need site setup the test cannot assume)
		cls.allocation = cls._submitted(
			"Leave Allocation",
			from_date=start,
			to_date=end,
			new_leaves_allocated=10,
			total_leaves_allocated=10,
		)
		cls._ledger_row("Leave Allocation", cls.allocation, 10, start, end)
		cls.past = cls._leave(-10, -10, "Approved", submit=True)
		cls.future = cls._leave(10, 11, "Approved", submit=True)
		cls.open = cls._leave(20, 20, "Open")
		cls.unsubmitted = cls._leave(30, 30, "Approved")

	@classmethod
	def _submitted(cls, doctype, docstatus=1, **fields):
		doc = frappe.get_doc(
			{
				"doctype": doctype,
				"employee": cls.employee,
				"leave_type": LEAVE,
				"company": cls.company,
				**fields,
			}
		)
		doc.set_new_name()
		doc.docstatus = docstatus
		doc.db_insert()
		return doc.name

	@classmethod
	def _ledger_row(cls, transaction_type, name, leaves, from_date, to_date):
		row = frappe.get_doc(
			{
				"doctype": "Leave Ledger Entry",
				"employee": cls.employee,
				"leave_type": LEAVE,
				"company": cls.company,
				"transaction_type": transaction_type,
				"transaction_name": name,
				"leaves": leaves,
				"from_date": from_date,
				"to_date": to_date,
				"holiday_list": HOLIDAYS,
			}
		)
		row.set_new_name()
		row.docstatus = 1
		row.db_insert()

	@classmethod
	def _leave(cls, start, end, status, submit=False):
		from_date, to_date = add_days(today(), start), add_days(today(), end)
		days = end - start + 1
		name = cls._submitted(
			"Leave Application",
			docstatus=1 if submit else 0,
			from_date=from_date,
			to_date=to_date,
			status=status,
			total_leave_days=days,
			posting_date=today(),
		)
		if submit:
			cls._ledger_row("Leave Application", name, -days, from_date, to_date)
		return name

	def setUp(self):
		frappe.set_user("Administrator")

	def _one(self, **args):
		r = call_tool("explain_leave_balance", {"employee": self.employee, **args})
		return r["leave_types"][0]

	def test_balance_traced_through_the_ledger(self):
		t = self._one(leave_type=LEAVE)
		self.assertEqual(t["allocated"], 10)
		self.assertEqual(t["taken"], 3)
		self.assertEqual(t["balance"], 7)
		names = [m["transaction_name"] for m in t["movements"]]
		self.assertIn(self.allocation, names)
		self.assertIn(self.past, names)
		self.assertIn(self.future, names)
		self.assertEqual(t["movements"][-1]["balance_after"], 7)
		self.assertIn("10 allocated - 3 taken - 0 expired = 7", " ".join(t["steps"]))

	def test_causes_name_the_applications(self):
		t = self._one(leave_type=LEAVE)
		causes = {c["cause"]: c for c in t["causes"]}
		self.assertIn(self.future, causes["future_leave_counted"]["detail"])
		self.assertEqual(causes["pending_approval"]["vouchers"], [self.open])
		self.assertIn("becomes 6", causes["pending_approval"]["detail"])
		self.assertEqual(causes["approved_not_submitted"]["vouchers"], [self.unsubmitted])

	def test_all_types_without_leave_type(self):
		r = call_tool("explain_leave_balance", {"employee": self.employee})
		self.assertEqual([t["leave_type"] for t in r["leave_types"]], [LEAVE])
		self.assertIn("Employee Leave Balance", r["check_in_erpnext"]["employee_leave_balance"])

	def test_no_allocation(self):
		t = self._one(leave_type=OTHER)
		self.assertEqual(t["balance"], 0)
		self.assertIn("no_allocation", [c["cause"] for c in t["causes"]])

	def test_unknown_employee(self):
		with self.assertRaises(ToolError):
			call_tool("explain_leave_balance", {"employee": "_mcp nobody at all"})

	def test_uses_hrms_figures_when_hrms_computes_them(self):
		from unittest.mock import patch

		figures = {
			LEAVE: {
				"total_leaves": 10,
				"leaves_taken": 3,
				"expired_leaves": 0,
				"leaves_pending_approval": 1,
				"remaining_leaves": 7,
			}
		}
		with patch(
			"hrms.hr.doctype.leave_application.leave_application.get_leave_details",
			return_value={"leave_allocation": figures},
		):
			r = call_tool("explain_leave_balance", {"employee": self.employee})
		self.assertEqual(r["computed_by"], "hrms")
		self.assertEqual(r["leave_types"][0]["balance"], 7)
		self.assertEqual(r["leave_types"][0]["pending_approval"], 1)
