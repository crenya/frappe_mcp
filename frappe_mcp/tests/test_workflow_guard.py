import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

DT = "MCP Test Workflow Order"
FLOW = "_mcp order workflow"
MAKER, BOSS = "_MCP Flow Maker", "_MCP Flow Boss"
MAKER_USER, BOSS_USER = "mcp_flow_maker@example.com", "mcp_flow_boss@example.com"
DRAFT, APPROVED, POSTED = "_MCP Draft", "_MCP Approved", "_MCP Posted"


def _drop():
	if frappe.db.exists("Workflow", FLOW):
		frappe.delete_doc("Workflow", FLOW, force=True)
	if frappe.db.exists("DocType", DT):
		frappe.delete_doc("DocType", DT, force=True)
	frappe.db.sql_ddl(f"drop table if exists `tab{DT}`")


class TestWorkflowGuard(FrappeTestCase):
	"""A workflow's "Only Allow Edit For" holds in the assistant as it does on the form. Frappe checks it only in
	the browser."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		_drop()
		for role in (MAKER, BOSS):
			if not frappe.db.exists("Role", role):
				frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert()
		for user, role in ((MAKER_USER, MAKER), (BOSS_USER, BOSS)):
			if not frappe.db.exists("User", user):
				frappe.get_doc(
					{"doctype": "User", "email": user, "first_name": role, "send_welcome_email": 0}
				).insert()
			frappe.get_doc("User", user).add_roles(role)
		for state in (DRAFT, APPROVED, POSTED):
			if not frappe.db.exists("Workflow State", state):
				frappe.get_doc({"doctype": "Workflow State", "workflow_state_name": state}).insert()
		for action in ("_MCP Approve", "_MCP Post"):
			if not frappe.db.exists("Workflow Action Master", action):
				frappe.get_doc({"doctype": "Workflow Action Master", "workflow_action_name": action}).insert()
		rights = {"read": 1, "write": 1, "create": 1, "submit": 1, "cancel": 1}
		frappe.get_doc(
			{
				"doctype": "DocType",
				"name": DT,
				"module": "Frappe Mcp",
				"custom": 1,
				"autoname": "hash",
				"is_submittable": 1,
				"fields": [
					{"fieldname": "amount", "label": "Amount", "fieldtype": "Int"},
					{"fieldname": "code", "label": "Code", "fieldtype": "Data", "allow_on_submit": 1},
					{
						"fieldname": "state",
						"label": "State",
						"fieldtype": "Link",
						"options": "Workflow State",
					},
				],
				"permissions": [{"role": r, **rights} for r in (MAKER, BOSS, "System Manager")],
			}
		).insert()
		frappe.get_doc(
			{
				"doctype": "Workflow",
				"workflow_name": FLOW,
				"document_type": DT,
				"is_active": 1,
				"workflow_state_field": "state",
				"states": [
					{"state": DRAFT, "doc_status": "0", "allow_edit": MAKER},
					{"state": APPROVED, "doc_status": "0", "allow_edit": BOSS},
					{"state": POSTED, "doc_status": "1", "allow_edit": BOSS},
				],
				"transitions": [
					{"state": DRAFT, "action": "_MCP Approve", "next_state": APPROVED, "allowed": BOSS},
					{"state": APPROVED, "action": "_MCP Post", "next_state": POSTED, "allowed": BOSS},
				],
			}
		).insert()

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		_drop()
		super().tearDownClass()

	def setUp(self):
		settings = frappe.get_doc("MCP Settings")
		self.saved = {"allow_write": settings.allow_write, "write_mode": settings.write_mode}
		frappe.db.set_single_value("MCP Settings", {"allow_write": 1, "write_mode": "Full"})
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		frappe.set_user(MAKER_USER)
		self.name = frappe.get_doc({"doctype": DT, "amount": 100, "code": "A"}).insert().name

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.set_single_value("MCP Settings", self.saved)
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

	def _update(self, user, **values):
		frappe.set_user(user)
		return call_tool("update_document", {"doctype": DT, "name": self.name, "values": values})

	def _act(self, user, action):
		from frappe.model.workflow import apply_workflow

		frappe.set_user(user)
		apply_workflow(frappe.get_doc(DT, self.name), action)

	def _now(self, field="amount"):
		return frappe.db.get_value(DT, self.name, field)

	def test_an_approved_document_is_changed_only_by_the_role_that_may_edit_it(self):
		self._update(MAKER_USER, amount=120)
		self._act(BOSS_USER, "_MCP Approve")
		with self.assertRaises(ToolError) as refused:
			self._update(MAKER_USER, amount=999999)
		self.assertEqual(self._now(), 120)
		self.assertIn(APPROVED, str(refused.exception))
		self.assertIn(BOSS, str(refused.exception))
		self._update(BOSS_USER, amount=130)
		self.assertEqual(self._now(), 130)

	def test_a_sheet_cannot_change_it_either(self):
		self._act(BOSS_USER, "_MCP Approve")
		frappe.set_user(MAKER_USER)
		rows = [{"row": 2, "values": {"name": self.name, "amount": 5}}]
		out = call_tool("save_rows", {"doctype": DT, "rows": rows, "match_by": ["name"], "apply": True})
		self.assertEqual(out["counts"], {"error": 1})
		self.assertEqual(self._now(), 100)

	def test_moving_the_state_does_not_carry_other_changes_along(self):
		# the boss may approve a draft but not edit it
		with self.assertRaises(ToolError):
			self._update(BOSS_USER, state=APPROVED, amount=7)
		self.assertEqual((self._now(), self._now("state")), (100, DRAFT))
		self._update(BOSS_USER, state=APPROVED)
		self.assertEqual(self._now("state"), APPROVED)

	def test_submitting_goes_through_the_workflow(self):
		for user in (MAKER_USER, BOSS_USER):
			frappe.set_user(user)
			with self.assertRaises(ToolError) as refused:
				call_tool("submit_document", {"doctype": DT, "name": self.name})
			self.assertIn("workflow", str(refused.exception).lower())
		self.assertEqual(self._now("docstatus"), 0)
		self._act(BOSS_USER, "_MCP Approve")
		self._act(BOSS_USER, "_MCP Post")
		self.assertEqual(self._now("docstatus"), 1)
		frappe.set_user(MAKER_USER)
		with self.assertRaises(ToolError):
			call_tool("cancel_document", {"doctype": DT, "name": self.name})
		self.assertEqual(self._now("docstatus"), 1)
		with self.assertRaises(ToolError):
			self._update(MAKER_USER, code="B")
		self._update(BOSS_USER, code="C")
		self.assertEqual(self._now("code"), "C")
		call_tool("cancel_document", {"doctype": DT, "name": self.name})
		self.assertEqual(self._now("docstatus"), 2)

	def _take(self, user, action, **kw):
		frappe.set_user(user)
		return call_tool("workflow_action", {"doctype": DT, "name": self.name, "action": action, **kw})

	def test_workflow_action_moves_it_on_for_who_may(self):
		with self.assertRaises(ToolError) as refused:
			self._take(MAKER_USER, "_MCP Approve")
		self.assertIn("none", str(refused.exception))
		out = self._take(BOSS_USER, "_mcp approve", comment="Good <b>price</b>")
		self.assertEqual((out["workflow"]["from_state"], out["workflow"]["state"]), (DRAFT, APPROVED))
		self.assertEqual(out["workflow"]["next_actions"], [{"action": "_MCP Post", "next_state": POSTED}])
		with self.assertRaises(ToolError) as refused:
			self._take(BOSS_USER, "Reject")
		self.assertIn("_MCP Post", str(refused.exception))
		self._take(BOSS_USER, "_MCP Post")
		self.assertEqual((self._now("state"), self._now("docstatus")), (POSTED, 1))
		frappe.set_user("Administrator")
		comments = frappe.get_all("Comment", {"reference_name": self.name}, pluck="content")
		self.assertTrue(any("&lt;b&gt;price" in (c or "") for c in comments))

	def test_workflow_action_is_refused_in_drafts_only_and_without_a_workflow(self):
		frappe.set_user("Administrator")
		frappe.db.set_single_value("MCP Settings", "write_mode", "Drafts Only")
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		with self.assertRaises(ToolError):
			self._take(BOSS_USER, "_MCP Approve")
		self.assertEqual(self._now("state"), DRAFT)
		frappe.set_user("Administrator")
		frappe.db.set_single_value("MCP Settings", "write_mode", "Full")
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		todo = frappe.get_doc({"doctype": "ToDo", "description": "x"}).insert()
		with self.assertRaises(ToolError) as refused:
			call_tool("workflow_action", {"doctype": "ToDo", "name": todo.name, "action": "Approve"})
		self.assertIn("no active workflow", str(refused.exception))

	def test_without_an_active_workflow_nothing_changes(self):
		self._act(BOSS_USER, "_MCP Approve")
		frappe.set_user("Administrator")
		frappe.db.set_value("Workflow", FLOW, "is_active", 0)
		frappe.cache.hdel("workflow", DT)
		try:
			self._update(MAKER_USER, amount=55)
			self.assertEqual(self._now(), 55)
		finally:
			frappe.set_user("Administrator")
			frappe.db.set_value("Workflow", FLOW, "is_active", 1)
			frappe.cache.hdel("workflow", DT)
