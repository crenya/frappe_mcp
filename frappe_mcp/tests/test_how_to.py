from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import howto_tools
from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool


class TestHowTo(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")

	def tearDown(self):
		frappe.db.rollback()

	def _how(self, **kw):
		with patch.object(howto_tools, "_official_guide", return_value=None):
			return call_tool("how_to", kw)

	def test_links_steps_and_fields_for_a_core_doctype(self):
		r = self._how(doctype="ToDo")
		self.assertTrue(r["links"]["new"].endswith("/app/todo/new"))
		self.assertTrue(r["links"]["list"].endswith("/app/todo"))
		self.assertIn("create", r["you_can"])
		self.assertEqual(r["steps"], ["Fill the required fields and save; it can be edited later."])

	def test_custom_required_field_is_listed_and_marked(self):
		# a Custom Field changes the table, which commits: remove it explicitly afterwards
		cf = frappe.get_doc(
			{
				"doctype": "Custom Field",
				"dt": "ToDo",
				"label": "MCP How Field",
				"fieldtype": "Data",
				"reqd": 1,
			}
		).insert()
		try:
			r = self._how(doctype="ToDo")
			field = next(f for f in r["you_fill"] if f["field"] == cf.fieldname)
			self.assertTrue(field["custom"])
		finally:
			in_test, frappe.flags.in_test = frappe.flags.in_test, True
			frappe.delete_doc("Custom Field", cf.name, force=True, ignore_permissions=True)
			frappe.flags.in_test = in_test
			frappe.db.commit()

	def test_existing_document_link_and_unknown_one(self):
		todo = frappe.get_doc({"doctype": "ToDo", "description": "how to link"}).insert()
		r = self._how(doctype="ToDo", name=todo.name)
		self.assertTrue(r["links"]["document"].endswith(f"/app/todo/{todo.name}"))
		with self.assertRaisesRegex(ToolError, "not found"):
			self._how(doctype="ToDo", name="no-such-todo")

	def test_workflow_states_and_who_approves(self):
		for state in ("Open MCP", "Approved MCP"):
			if not frappe.db.exists("Workflow State", state):
				frappe.get_doc({"doctype": "Workflow State", "workflow_state_name": state}).insert()
		if not frappe.db.exists("Workflow Action Master", "Approve MCP"):
			frappe.get_doc(
				{"doctype": "Workflow Action Master", "workflow_action_name": "Approve MCP"}
			).insert()
		# a Workflow adds its state field to the DocType, which commits: remove both afterwards
		self.addCleanup(self._remove_workflow)
		frappe.get_doc(
			{
				"doctype": "Workflow",
				"workflow_name": "_mcp how workflow",
				"document_type": "ToDo",
				"is_active": 1,
				"workflow_state_field": "mcp_wf_state",
				"states": [
					{"state": "Open MCP", "doc_status": "0", "allow_edit": "System Manager"},
					{"state": "Approved MCP", "doc_status": "0", "allow_edit": "System Manager"},
				],
				"transitions": [
					{
						"state": "Open MCP",
						"action": "Approve MCP",
						"next_state": "Approved MCP",
						"allowed": "System Manager",
					}
				],
			}
		).insert()
		r = self._how(doctype="ToDo")
		self.assertEqual(r["workflow"]["states"], ["Open MCP", "Approved MCP"])
		t = r["workflow"]["transitions"][0]
		self.assertEqual((t["action"], t["role"], t["you_can"]), ("Approve MCP", "System Manager", True))

	def _remove_workflow(self):
		in_test, frappe.flags.in_test = frappe.flags.in_test, True
		frappe.set_user("Administrator")
		if frappe.db.exists("Workflow", "_mcp how workflow"):
			frappe.delete_doc("Workflow", "_mcp how workflow", force=True, ignore_permissions=True)
		for name in frappe.get_all("Custom Field", {"dt": "ToDo", "fieldname": "mcp_wf_state"}, pluck="name"):
			frappe.delete_doc("Custom Field", name, force=True, ignore_permissions=True)
		frappe.flags.in_test = in_test
		frappe.db.commit()

	def test_automatic_fields_are_not_asked(self):
		if not frappe.db.exists("DocType", "Sales Invoice"):
			self.skipTest("needs ERPNext")
		r = self._how(doctype="Sales Invoice")
		fill = [f["field"] for f in r["you_fill"]]
		self.assertIn("customer", fill)
		for auto in ("currency", "conversion_rate", "base_grand_total", "grand_total"):
			self.assertNotIn(auto, fill)
		self.assertTrue(r["steps"][0].startswith("Fill the required fields and save: it is saved as a Draft"))

	def test_blocked_doctype_refused(self):
		with self.assertRaisesRegex(ToolError, "not available"):
			self._how(doctype="OAuth Bearer Token")

	def test_official_guide_checked_once_and_skipped_offline(self):
		import requests

		class Ok:
			status_code = 200

		store = {}
		fake_cache = patch.multiple(
			frappe.cache,
			get_value=lambda key, *a, **k: store.get(key),
			set_value=lambda key, value, *a, **k: store.__setitem__(key, value),
		)
		with fake_cache, patch.object(requests, "head", return_value=Ok()) as head:
			self.assertEqual(
				howto_tools._official_guide("erpnext", "Sales Invoice"),
				"https://docs.frappe.io/erpnext/sales-invoice",
			)
			self.assertEqual(
				howto_tools._official_guide("erpnext", "Sales Invoice"),
				"https://docs.frappe.io/erpnext/sales-invoice",
			)
			self.assertEqual(head.call_count, 1)
		store.clear()
		with fake_cache, patch.object(requests, "head", side_effect=requests.ConnectionError()):
			self.assertIsNone(howto_tools._official_guide("erpnext", "Sales Invoice"))
		self.assertIsNone(howto_tools._official_guide("my_custom_app", "Thing"))


class TestHowToReport(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_statement_from_general_ledger(self):
		out = call_tool(
			"how_to",
			{
				"report_name": "general ledger",
				"filters": {"party_type": "Customer", "party": "C 1", "company": "X"},
			},
		)
		self.assertEqual(out["report"], "General Ledger")
		self.assertTrue(out["you_can_run_it"])
		self.assertIn(
			"/app/query-report/General%20Ledger?party_type=Customer&party=C+1&company=X", out["link"]
		)
		self.assertIn("party", out["filters_it_takes"])
		self.assertTrue(any("Categorize by Voucher (Consolidated)" in n for n in out["notes"]))
		self.assertTrue(any("Print or PDF" in s for s in out["steps"]))

	def test_unknown_report_suggests(self):
		with self.assertRaises(ToolError) as e:
			call_tool("how_to", {"report_name": "General Ledgr"})
		self.assertIn("not found", str(e.exception))

	def test_needs_doctype_or_report(self):
		with self.assertRaises(ToolError):
			call_tool("how_to", {})

	def test_report_the_user_may_not_run(self):
		with patch("frappe.core.doctype.report.report.Report.is_permitted", return_value=False):
			out = call_tool("how_to", {"report_name": "Accounts Receivable"})
		self.assertFalse(out["you_can_run_it"])
		self.assertIsNone(out["link"])
