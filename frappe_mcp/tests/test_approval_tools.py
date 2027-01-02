import unittest

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from frappe_mcp.guards import ToolError
from frappe_mcp.tests import test_workflow_guard as flow
from frappe_mcp.tests.test_workflow_guard import APPROVED, BOSS_USER, DRAFT, DT, MAKER_USER
from frappe_mcp.tools import call_tool

APPROVER, STAFF = "mcp_inbox_boss@example.com", "mcp_inbox_staff@example.com"
HOLIDAYS, LEAVE = "_MCP Inbox Holidays", "_MCP Inbox Unpaid"


def _inbox():
	return call_tool("waiting_approvals", {})


def _decide(card, action, **kw):
	args = {k: card[k] for k in ("doctype", "name", "modified")}
	return call_tool("decide_approval", {**args, "action": action, **kw})


class TestWorkflowInbox(flow.TestWorkflowGuard):
	"""Workflow documents; the setup (a two-step order workflow) is the workflow guard's."""

	# only this class's own tests
	for _name in [n for n in dir(flow.TestWorkflowGuard) if n.startswith("test_")]:
		locals()[_name] = None
	del _name

	def _card(self, user):
		frappe.set_user(user)
		return next((c for c in _inbox()["approvals"] if c["name"] == self.name), None)

	def test_the_card_has_what_is_needed_to_decide(self):
		card = self._card(BOSS_USER)
		self.assertEqual((card["doctype"], card["state"], card["amount"]), (DT, DRAFT, 100))
		self.assertEqual([a["action"] for a in card["actions"]], ["_MCP Approve"])
		self.assertEqual(card["waiting_days"], 0)
		self.assertTrue(card["open"].endswith(self.name))
		self.assertIsNone(self._card(MAKER_USER))  # nothing he may decide

	def test_one_decision_moves_it_and_it_leaves_the_list(self):
		out = _decide(self._card(BOSS_USER), "_MCP Approve", comment="fine")
		self.assertEqual(out["state"], APPROVED)
		self.assertEqual(self._now("state"), APPROVED)
		self.assertEqual([a["action"] for a in self._card(BOSS_USER)["actions"]], ["_MCP Post"])
		_decide(self._card(BOSS_USER), "_MCP Post")
		self.assertEqual(self._now("docstatus"), 1)
		self.assertIsNone(self._card(BOSS_USER))

	def test_what_changed_after_it_was_shown_is_not_approved(self):
		card = self._card(BOSS_USER)
		frappe.set_user(MAKER_USER)
		doc = frappe.get_doc(DT, self.name)
		doc.amount = 999999
		doc.save()
		frappe.set_user(BOSS_USER)
		with self.assertRaises(ToolError) as refused:
			_decide(card, "_MCP Approve")
		self.assertIn("was changed after you opened it", str(refused.exception))
		self.assertEqual(self._now("state"), DRAFT)

	def test_someone_else_cannot_decide(self):
		card = self._card(BOSS_USER)
		frappe.set_user(MAKER_USER)
		with self.assertRaises(ToolError):
			_decide(card, "_MCP Approve")
		self.assertEqual(self._now("state"), DRAFT)

	def test_drafts_only_and_writes_off_show_but_do_not_decide(self):
		card = self._card(BOSS_USER)
		self.assertIsNone(_inbox()["cannot_decide"])
		for setting in ({"write_mode": "Drafts Only"}, {"allow_write": 0}):
			frappe.set_user("Administrator")
			frappe.db.set_single_value("MCP Settings", setting)
			frappe.clear_document_cache("MCP Settings", "MCP Settings")
			frappe.set_user(BOSS_USER)
			self.assertTrue(_inbox()["cannot_decide"])
			with self.assertRaises(ToolError):
				_decide(card, "_MCP Approve")
		self.assertEqual(self._now("state"), DRAFT)


@unittest.skipUnless("hrms" in frappe.get_installed_apps(), "HRMS is not installed")
class TestHrInbox(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.company = frappe.db.get_value("Company", {"is_group": 0}) or frappe.db.get_value("Company", {})
		if not cls.company:
			raise unittest.SkipTest("needs a Company")
		for user, roles in (
			(APPROVER, ("Leave Approver", "Expense Approver", "Employee", "HR User")),
			(STAFF, ("Employee",)),
		):
			if not frappe.db.exists("User", user):
				frappe.get_doc(
					{"doctype": "User", "email": user, "first_name": user[:14], "send_welcome_email": 0}
				).insert()
			frappe.get_doc("User", user).add_roles(*roles)
		if not frappe.db.exists("Holiday List", HOLIDAYS):
			frappe.get_doc(
				{
					"doctype": "Holiday List",
					"holiday_list_name": HOLIDAYS,
					"from_date": add_days(today(), -180),
					"to_date": add_days(today(), 180),
				}
			).insert()
		if not frappe.db.exists("Leave Type", LEAVE):
			frappe.get_doc(
				{"doctype": "Leave Type", "leave_type_name": LEAVE, "is_lwp": 1, "include_holiday": 1}
			).insert()
		emp = frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": "MCP Inbox",
				"last_name": frappe.generate_hash(length=6),
				"company": cls.company,
				"gender": frappe.db.get_value("Gender", {}) or "Male",
				"date_of_birth": "1990-01-01",
				"date_of_joining": add_days(today(), -400),
				"status": "Active",
				"holiday_list": HOLIDAYS,
				"leave_approver": APPROVER,
				"expense_approver": APPROVER,
			}
		)
		emp.flags.ignore_mandatory = True
		emp.insert()
		cls.employee = emp.name
		if frappe.db.exists("DocType", "Holiday List Assignment"):  # HRMS 16
			frappe.get_doc(
				{
					"doctype": "Holiday List Assignment",
					"applicable_for": "Employee",
					"assigned_to": emp.name,
					"holiday_list": HOLIDAYS,
					"from_date": add_days(today(), -180),
				}
			).insert().submit()

	def setUp(self):
		settings = frappe.get_doc("MCP Settings")
		self.saved = {"allow_write": settings.allow_write, "write_mode": settings.write_mode}
		frappe.db.set_single_value("MCP Settings", {"allow_write": 1, "write_mode": "Full"})
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.set_single_value("MCP Settings", self.saved)
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

	def _leave(self, day):
		try:
			frappe.db.sql("select to_date from `tabLeave Application` limit 1")
		except Exception:
			if frappe.__version__.startswith("15."):
				self.skipTest("this MariaDB reserves to_date, which HRMS 15 uses unquoted")
		doc = frappe.get_doc(
			{
				"doctype": "Leave Application",
				"employee": self.employee,
				"company": self.company,
				"leave_type": LEAVE,
				"from_date": add_days(today(), day),
				"to_date": add_days(today(), day + 1),
				"posting_date": today(),
				"leave_approver": APPROVER,
				"status": "Open",
				"follow_via_email": 0,
				"description": "Family function",
			}
		)
		return doc.insert().name

	def _card(self, name):
		frappe.set_user(APPROVER)
		return next((c for c in _inbox()["approvals"] if c["name"] == name), None)

	def test_leave_is_approved_and_rejected(self):
		for day, action, status in ((20, "Approve", "Approved"), (40, "Reject", "Rejected")):
			frappe.set_user("Administrator")
			name = self._leave(day)
			card = self._card(name)
			self.assertIn("MCP Inbox", card["who"])
			self.assertTrue(
				any(f["value"] == str(add_days(today(), day)) for f in card["facts"]), card["facts"]
			)
			self.assertEqual([a["action"] for a in card["actions"]], ["Approve", "Reject"])
			out = _decide(card, action, comment="ok")
			self.assertEqual(out["state"], status)
			self.assertEqual(
				frappe.db.get_value("Leave Application", name, ["status", "docstatus"]), (status, 1)
			)
			self.assertIsNone(self._card(name))
			with self.assertRaises(ToolError):
				_decide(card, action)

	def test_only_the_named_approver_decides(self):
		name = self._leave(60)
		card = self._card(name)
		frappe.set_user("Administrator")
		with self.assertRaises(ToolError) as refused:
			_decide(card, "Approve")
		self.assertIn("another approver", str(refused.exception))
		with self.assertRaises(ToolError):
			_decide({**card, "doctype": "ToDo", "name": "x"}, "Approve")
		self.assertEqual(frappe.db.get_value("Leave Application", name, "docstatus"), 0)

	def test_expense_claim_shows_its_lines_and_is_rejected_with_a_reason(self):
		account = frappe.db.get_value(
			"Account", {"company": self.company, "root_type": "Expense", "is_group": 0}
		)
		kind = (
			frappe.get_doc(
				{
					"doctype": "Expense Claim Type",
					"expense_type": "_MCP Inbox Travel",
					"accounts": [{"company": self.company, "default_account": account}],
				}
			)
			.insert(ignore_if_duplicate=True)
			.name
		)
		doc = frappe.get_doc(
			{
				"doctype": "Expense Claim",
				"employee": self.employee,
				"company": self.company,
				"expense_approver": APPROVER,
				"approval_status": "Draft",
				"posting_date": today(),
				"payable_account": frappe.db.get_value(
					"Account", {"company": self.company, "account_type": "Payable", "is_group": 0}
				),
				"expenses": [
					{"expense_date": today(), "expense_type": kind, "amount": 450, "sanctioned_amount": 450}
				],
			}
		)
		doc.flags.ignore_mandatory = True
		name = doc.insert().name
		card = self._card(name)
		self.assertEqual((card["amount"], card["lines"]["total"]), (450, 1))
		self.assertEqual(_decide(card, "Reject", comment="no bill")["state"], "Rejected")
		self.assertEqual(
			frappe.db.get_value("Expense Claim", name, ["approval_status", "docstatus"]), ("Rejected", 1)
		)
