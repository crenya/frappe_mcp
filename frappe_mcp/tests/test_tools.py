import json

import frappe
from frappe.permissions import add_permission, reset_perms
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import TOOLS, call_tool

TEST_ROLE = "_MCP Test Reader"
TEST_USER = "mcp_restricted@example.com"


def _call(_tool, **args):
	return call_tool(_tool, args)


class TestToolRegistry(FrappeTestCase):
	def test_registry_shape(self):
		expected = {
			"list_doctypes",
			"describe_doctype",
			"search_documents",
			"get_document",
			"count_documents",
			"aggregate",
			"list_reports",
			"run_report",
		}
		self.assertEqual(set(TOOLS), expected)
		for name, spec in TOOLS.items():
			self.assertTrue(callable(spec["func"]), name)
			self.assertTrue(spec["description"], name)
			schema = spec["inputSchema"]
			self.assertEqual(schema["type"], "object", name)
			self.assertIs(schema["additionalProperties"], False, name)

	def test_unknown_tool(self):
		with self.assertRaises(ToolError):
			call_tool("drop_everything", {})

	def test_unexpected_argument(self):
		with self.assertRaisesRegex(ToolError, "Unexpected argument"):
			_call("count_documents", doctype="ToDo", sql="drop table")

	def test_missing_required_argument(self):
		with self.assertRaisesRegex(ToolError, "doctype"):
			_call("count_documents")


class TestToolsAdmin(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		for i, status in enumerate(["Open", "Open", "Closed"]):
			frappe.get_doc(
				{"doctype": "ToDo", "description": f"_mcp test todo {i}", "status": status}
			).insert()

	def setUp(self):
		frappe.set_user("Administrator")

	def test_result_is_json_serialisable(self):
		res = _call("search_documents", doctype="ToDo", fields=["name", "date", "modified"], limit=5)
		json.dumps(res)

	def test_list_doctypes(self):
		res = _call("list_doctypes", search="todo")
		names = [d["name"] for d in res["doctypes"]]
		self.assertIn("ToDo", names)
		all_names = [d["name"] for d in _call("list_doctypes")["doctypes"]]
		self.assertNotIn("User", all_names)
		self.assertNotIn("DocField", all_names)
		self.assertLessEqual(len(all_names), 300)

	def test_describe_doctype(self):
		res = _call("describe_doctype", doctype="ToDo")
		types = {f["fieldtype"] for f in res["fields"]}
		self.assertFalse(types & {"Section Break", "Column Break", "Tab Break", "HTML", "Button"})
		self.assertIn("status", [f["fieldname"] for f in res["fields"]])
		with self.assertRaisesRegex(ToolError, "not available"):
			_call("describe_doctype", doctype="User")

	def test_describe_omits_password(self):
		# Social Login Key is blocked; test via a non-blocked doctype with Password field if any
		for dt in frappe.get_all("DocField", filters={"fieldtype": "Password"}, pluck="parent"):
			meta = frappe.get_meta(dt)
			if meta.istable:
				continue
			try:
				res = _call("describe_doctype", doctype=dt)
			except ToolError:
				continue
			types = {f["fieldtype"] for f in res["fields"]}
			self.assertNotIn("Password", types)
			return

	def test_search_documents(self):
		res = _call(
			"search_documents",
			doctype="ToDo",
			filters={"description": ["like", "_mcp test todo%"]},
			fields=["name", "status"],
			order_by="creation desc",
			limit=2,
		)
		self.assertEqual(res["limit"], 2)
		self.assertEqual(res["count_returned"], 2)
		self.assertEqual(set(res["rows"][0]), {"name", "status"})

	def test_search_default_fields(self):
		res = _call("search_documents", doctype="ToDo", limit=1)
		self.assertIn("name", res["rows"][0])

	def test_search_rejects_sqlish(self):
		with self.assertRaises(ToolError):
			_call("search_documents", doctype="ToDo", fields=["name; drop"])
		with self.assertRaises(ToolError):
			_call("search_documents", doctype="ToDo", order_by="name; drop table x")
		with self.assertRaises(ToolError):
			_call("search_documents", doctype="ToDo", filters={"name; drop": 1})

	def test_limit_clamped(self):
		res = _call("search_documents", doctype="ToDo", limit=10**7)
		from frappe_mcp.guards import clamp_limit

		self.assertEqual(res["limit"], clamp_limit(None))

	def test_blocked_refused(self):
		for tool, args in [
			("search_documents", {"doctype": "User"}),
			("get_document", {"doctype": "User", "name": "Administrator"}),
			("count_documents", {"doctype": "OAuth Bearer Token"}),
			("aggregate", {"doctype": "User", "metrics": [{"function": "count", "field": "name"}]}),
		]:
			with self.assertRaisesRegex(ToolError, "not available", msg=tool):
				call_tool(tool, args)

	def test_get_document(self):
		name = frappe.get_all("ToDo", filters={"description": "_mcp test todo 0"}, pluck="name")[0]
		res = _call("get_document", doctype="ToDo", name=name)
		self.assertEqual(res["name"], name)
		self.assertNotIn("__onload", res)
		json.dumps(res)
		with self.assertRaisesRegex(ToolError, "not found"):
			_call("get_document", doctype="ToDo", name="does-not-exist-xyz")

	def test_count_documents(self):
		res = _call("count_documents", doctype="ToDo", filters={"description": ["like", "_mcp test todo%"]})
		self.assertEqual(res["count"], 3)

	def test_aggregate_count_by_status(self):
		res = _call(
			"aggregate",
			doctype="ToDo",
			metrics=[{"function": "count", "field": "name"}],
			group_by="status",
			filters={"description": ["like", "_mcp test todo%"]},
			order_by="count_name desc",
		)
		by_status = {r["status"]: r["count_name"] for r in res["rows"]}
		self.assertEqual(by_status, {"Open": 2, "Closed": 1})
		self.assertEqual(res["rows"][0]["status"], "Open")

	def test_aggregate_validation(self):
		with self.assertRaises(ToolError):
			_call("aggregate", doctype="ToDo", metrics=[{"function": "sum", "field": "status"}])
		with self.assertRaises(ToolError):
			_call("aggregate", doctype="ToDo", metrics=[{"function": "sleep", "field": "name"}])
		with self.assertRaises(ToolError):
			_call("aggregate", doctype="ToDo", metrics=[{"function": "count", "field": "name) from x;--"}])
		with self.assertRaises(ToolError):
			_call("aggregate", doctype="ToDo", metrics=[])
		with self.assertRaises(ToolError):
			_call(
				"aggregate",
				doctype="ToDo",
				metrics=[{"function": "count", "field": "name"}],
				group_by="status; drop",
			)

	def test_list_reports(self):
		res = _call("list_reports", search="Addresses And Contacts")
		self.assertIn("Addresses And Contacts", [r["name"] for r in res["reports"]])

	def test_run_report(self):
		res = _call(
			"run_report",
			report_name="Addresses And Contacts",
			filters={"reference_doctype": "ToDo"},
			limit=2,
		)
		self.assertTrue(res["columns"])
		self.assertEqual(set(res["columns"][0]), {"fieldname", "label", "fieldtype"})
		self.assertGreaterEqual(res["total_rows"], 3)
		self.assertEqual(len(res["rows"]), 2)
		json.dumps(res)

	def test_run_report_unknown(self):
		with self.assertRaises(ToolError):
			_call("run_report", report_name="No Such Report Xyz")


class TestToolsRestricted(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.had_custom_perms = bool(frappe.db.exists("Custom DocPerm", {"parent": "ToDo"}))
		if not frappe.db.exists("Role", TEST_ROLE):
			frappe.get_doc({"doctype": "Role", "role_name": TEST_ROLE, "desk_access": 1}).insert()
		add_permission("ToDo", TEST_ROLE, 0, "read")
		frappe.clear_cache(doctype="ToDo")
		if not frappe.db.exists("User", TEST_USER):
			user = frappe.get_doc(
				{
					"doctype": "User",
					"email": TEST_USER,
					"first_name": "MCP Restricted",
					"send_welcome_email": 0,
				}
			).insert()
		else:
			user = frappe.get_doc("User", TEST_USER)
		user.add_roles(TEST_ROLE)
		frappe.get_doc({"doctype": "ToDo", "description": "_mcp restricted todo"}).insert()
		frappe.get_doc(
			{"doctype": "ToDo", "description": "_mcp restricted own todo", "allocated_to": TEST_USER}
		).insert()

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		if not cls.had_custom_perms:
			reset_perms("ToDo")
		else:
			frappe.db.delete("Custom DocPerm", {"parent": "ToDo", "role": TEST_ROLE})
		frappe.clear_cache(doctype="ToDo")
		super().tearDownClass()

	def setUp(self):
		frappe.set_user(TEST_USER)

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_no_permission_refused(self):
		with self.assertRaisesRegex(ToolError, "No permission"):
			_call("search_documents", doctype="Role")
		with self.assertRaisesRegex(ToolError, "No permission"):
			_call("describe_doctype", doctype="Role")

	def test_list_doctypes_filtered(self):
		names = [d["name"] for d in _call("list_doctypes")["doctypes"]]
		self.assertIn("ToDo", names)
		self.assertNotIn("Role", names)

	def test_blocked_refused(self):
		with self.assertRaisesRegex(ToolError, "not available"):
			_call("get_document", doctype="User", name=TEST_USER)

	def test_can_read_todo(self):
		res = _call(
			"search_documents",
			doctype="ToDo",
			filters={"description": ["like", "_mcp restricted%"]},
			fields=["name", "description"],
		)
		self.assertIn("_mcp restricted own todo", [r["description"] for r in res["rows"]])
		count = _call("count_documents", doctype="ToDo", filters={"description": "_mcp restricted own todo"})
		self.assertEqual(count["count"], 1)
		agg = _call(
			"aggregate", doctype="ToDo", metrics=[{"function": "count", "field": "name"}], group_by="status"
		)
		self.assertTrue(agg["rows"])

	def test_get_own_document(self):
		name = frappe.get_all("ToDo", filters={"description": "_mcp restricted own todo"}, pluck="name")[0]
		self.assertEqual(_call("get_document", doctype="ToDo", name=name)["name"], name)

	def test_no_permission_count_and_aggregate(self):
		with self.assertRaisesRegex(ToolError, "No permission"):
			_call("count_documents", doctype="Role")
		with self.assertRaisesRegex(ToolError, "No permission"):
			_call("aggregate", doctype="Role", metrics=[{"function": "count", "field": "name"}])
		with self.assertRaisesRegex(ToolError, "No permission"):
			_call("get_document", doctype="Role", name="System Manager")

	def test_report_not_permitted(self):
		names = [r["name"] for r in _call("list_reports")["reports"]]
		self.assertNotIn("Addresses And Contacts", names)
		with self.assertRaisesRegex(ToolError, "No permission"):
			_call("run_report", report_name="Addresses And Contacts", filters={"reference_doctype": "ToDo"})
