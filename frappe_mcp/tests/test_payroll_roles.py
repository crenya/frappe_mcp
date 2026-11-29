import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.guards import is_blocked

HR_USER = "mcp_payroll_hr@example.com"
STAFF = "mcp_payroll_staff@example.com"


def _user(email, role):
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": email.split("@")[0],
				"send_welcome_email": 0,
				"roles": [{"role": role}],
			}
		).insert(ignore_permissions=True)


class TestPayrollRoles(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Role", "HR Manager"):
			frappe.get_doc({"doctype": "Role", "role_name": "HR Manager"}).insert(ignore_permissions=True)
		_user(HR_USER, "HR Manager")
		_user(STAFF, "Desk User" if frappe.db.exists("Role", "Desk User") else "Blogger")

	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.set_user, "Administrator")
		settings = frappe.get_doc("MCP Settings")
		self.original = (
			[r.document_type for r in settings.blocked_doctypes],
			[r.role for r in settings.payroll_roles],
		)
		self.addCleanup(self._restore)
		self._settings(blocked=sorted({*self.original[0], "Salary Slip"}), payroll=[])

	def _settings(self, blocked=None, payroll=None):
		frappe.set_user("Administrator")
		doc = frappe.get_doc("MCP Settings")
		if blocked is not None:
			doc.set("blocked_doctypes", [{"document_type": dt} for dt in blocked])
		if payroll is not None:
			doc.set("payroll_roles", [{"role": r} for r in payroll])
		doc.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

	def _restore(self):
		self._settings(blocked=self.original[0], payroll=self.original[1])

	def test_blocked_for_everyone_without_payroll_roles(self):
		frappe.set_user(HR_USER)
		self.assertTrue(is_blocked("Salary Slip"))

	def test_open_only_to_the_chosen_roles(self):
		self._settings(payroll=["HR Manager"])
		frappe.set_user(HR_USER)
		self.assertFalse(is_blocked("Salary Slip"))
		frappe.set_user(STAFF)
		self.assertTrue(is_blocked("Salary Slip"))

	def test_other_blocked_doctypes_stay_blocked(self):
		self._settings(payroll=["HR Manager"])
		frappe.set_user(HR_USER)
		self.assertTrue(is_blocked("User"))
