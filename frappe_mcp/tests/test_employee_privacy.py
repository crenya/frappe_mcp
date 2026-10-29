"""An employee asking for everyone's salary sees only their own records, or nothing.

Payroll DocTypes (Salary Slip, Salary Structure, Salary Structure Assignment) are blocked for every
user by default. Additional Salary is not, so it is the real test of role and user permissions: an
Employee-role user restricted to their own Employee must never see a colleague's row.
"""

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_years, getdate, today

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

STAFF = "mcp-staff@example.com"
HR = "mcp-hr@example.com"


def _user(email, first_name, roles):
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": first_name,
				"send_welcome_email": 0,
				"roles": [{"role": r} for r in roles],
			}
		).insert(ignore_permissions=True)


def _employee(first_name, company, user=None):
	emp = frappe.get_doc(
		{
			"doctype": "Employee",
			"first_name": first_name,
			"gender": "Male",
			"date_of_birth": add_years(today(), -30),
			"date_of_joining": add_years(today(), -2),
			"company": company,
			"status": "Active",
			"user_id": user,
			"create_user_permission": 1,
		}
	)
	emp.flags.ignore_mandatory = True
	emp.insert(ignore_permissions=True)
	return emp.name


class TestEmployeePrivacy(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("DocType", "Additional Salary"):
			raise __import__("unittest").SkipTest("HRMS is not installed")
		company = frappe.db.get_value("Company", {}, "name")
		_user(STAFF, "Staff", ["Employee"])
		_user(HR, "Hr", ["HR Manager", "HR User", "Employee"])
		cls.own = _employee("MCP Staff", company, STAFF)
		cls.other = _employee("MCP Colleague", company)
		component = frappe.db.get_value("Salary Component", {}, "name")
		for emp, amount in ((cls.own, 1000), (cls.other, 99999)):
			doc = frappe.get_doc(
				{
					"doctype": "Additional Salary",
					"employee": emp,
					"company": company,
					"salary_component": component,
					"amount": amount,
					"payroll_date": getdate(today()),
				}
			)
			doc.db_insert()  # no validation: only the rows matter here

	def tearDown(self):
		frappe.set_user("Administrator")

	def _rows(self, doctype):
		try:
			result = call_tool(
				"search_documents", {"doctype": doctype, "fields": ["name", "employee"], "limit": 500}
			)
		except ToolError:
			return None  # refused: nothing shown
		return result.get("rows") or result.get("documents") or result.get("data") or []

	def test_staff_never_sees_a_colleague(self):
		frappe.set_user(STAFF)
		# the staff user does see their own Employee record, so the queries really ran
		self.assertEqual([r["name"] for r in self._rows("Employee")], [self.own])
		for doctype in ("Additional Salary", "Leave Application", "Attendance", "Expense Claim"):
			rows = self._rows(doctype)
			if rows is None:
				continue  # refused outright: nothing shown
			self.assertNotIn(self.other, {r.get("employee") for r in rows}, doctype)

	def test_payroll_doctypes_and_reports_are_refused(self):
		frappe.set_user(STAFF)
		for doctype in ("Salary Slip", "Salary Structure Assignment", "Salary Structure"):
			with self.assertRaisesRegex(ToolError, "not available to the assistant"):
				call_tool("search_documents", {"doctype": doctype})
		with self.assertRaises(ToolError):
			call_tool("run_report", {"report_name": "Salary Register"})
		frappe.set_user(HR)  # managers too: blocked until an administrator unblocks them
		with self.assertRaisesRegex(ToolError, "not available to the assistant"):
			call_tool("search_documents", {"doctype": "Salary Slip"})

	def test_hr_manager_sees_the_team(self):
		frappe.set_user(HR)
		rows = self._rows("Additional Salary")
		self.assertIsNotNone(rows)
		self.assertTrue({self.own, self.other} <= {r.get("employee") for r in rows})
