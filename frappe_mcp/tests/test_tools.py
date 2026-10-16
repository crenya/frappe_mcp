import json
from unittest.mock import patch

import frappe
from frappe.permissions import add_permission, reset_perms
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import TOOLS, call_tool

TEST_ROLE = "_MCP Test Reader"
TEST_USER = "mcp_restricted@example.com"
PERM_DOCTYPES = ("ToDo", "Contact")
CASE_VARIANTS = ("user", "USER", "User ", "oauth bearer token")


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
		write = {
			"create_document",
			"update_document",
			"submit_document",
			"cancel_document",
			"amend_document",
			"delete_document",
			"get_new_document_defaults",
		}
		self.assertTrue(expected | write <= set(TOOLS))
		for name in expected:
			self.assertIs(TOOLS[name]["annotations"]["readOnlyHint"], True, name)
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
		from frappe_mcp.tools import _describe_fields

		meta = frappe.get_meta("Email Account")
		self.assertEqual(meta.get_field("password").fieldtype, "Password")
		fields, child_tables = _describe_fields(meta)
		names = [f["fieldname"] for f in fields]
		self.assertTrue(names)
		self.assertNotIn("password", names)
		self.assertNotIn("Password", {f["fieldtype"] for f in fields})
		for child in child_tables:
			self.assertNotIn("Password", {f["fieldtype"] for f in child["fields"]})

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

	def test_list_doctypes_excludes_virtual(self):
		from frappe_mcp import guards

		unblocked = [dt for dt in guards.blocked_doctypes() if dt not in ("RQ Job", "RQ Worker")]
		with patch("frappe_mcp.guards.blocked_doctypes", return_value=unblocked):
			names = [d["name"] for d in _call("list_doctypes", search="RQ ")["doctypes"]]
		self.assertNotIn("RQ Job", names)
		self.assertNotIn("RQ Worker", names)

	def test_run_report_default_filters_only_without_caller_filters(self):
		import frappe.desk.query_report as query_report

		with patch.object(query_report, "run", return_value={"columns": [], "result": []}) as run:
			_call("run_report", report_name="Addresses And Contacts", filters={"reference_doctype": "ToDo"})
			self.assertIs(run.call_args.kwargs["are_default_filters"], False)
			_call("run_report", report_name="Addresses And Contacts")
			self.assertIs(run.call_args.kwargs["are_default_filters"], True)

	def test_prepared_reports_refused_and_not_listed(self):
		frappe.db.set_value("Report", "Addresses And Contacts", "prepared_report", 1)
		try:
			with self.assertRaisesRegex(ToolError, "runs in the background"):
				_call("run_report", report_name="Addresses And Contacts")
			names = [r["name"] for r in _call("list_reports", search="Addresses And Contacts")["reports"]]
			self.assertNotIn("Addresses And Contacts", names)
		finally:
			frappe.db.set_value("Report", "Addresses And Contacts", "prepared_report", 0)

	def test_run_report_unknown(self):
		with self.assertRaises(ToolError):
			_call("run_report", report_name="No Such Report Xyz")

	def test_run_report_rows_projected_on_columns(self):
		res = _call("run_report", report_name="Addresses And Contacts", filters={"reference_doctype": "ToDo"})
		names = {c["fieldname"] for c in res["columns"]}
		for row in res["rows"]:
			self.assertEqual(set(row), names)

	def test_run_report_case_variant_name_refused(self):
		with self.assertRaisesRegex(ToolError, "not found"):
			_call("run_report", report_name="addresses and contacts")
		with self.assertRaisesRegex(ToolError, "not found"):
			_call("run_report", report_name="Addresses And Contacts ")

	def test_run_report_blocked_doctype_filter_any_case(self):
		for value in ("User", "user", "USER ", ["ToDo", "user"]):
			with self.assertRaisesRegex(ToolError, "not available", msg=repr(value)):
				_call(
					"run_report", report_name="Addresses And Contacts", filters={"reference_doctype": value}
				)

	def test_case_variants_of_blocked_doctypes_refused(self):
		for variant in CASE_VARIANTS:
			for tool, extra in [
				("search_documents", {}),
				("count_documents", {}),
				("describe_doctype", {}),
				("aggregate", {"metrics": [{"function": "count", "field": "name"}]}),
				("get_document", {"name": "Administrator"}),
			]:
				with self.assertRaises(ToolError, msg=f"{tool} {variant!r}"):
					call_tool(tool, {"doctype": variant, **extra})

	def test_aggregate_order_by_must_be_group_or_alias(self):
		with self.assertRaisesRegex(ToolError, "order_by"):
			_call(
				"aggregate",
				doctype="ToDo",
				metrics=[{"function": "count", "field": "name"}],
				group_by="status",
				order_by="priority desc",
			)
		res = _call(
			"aggregate",
			doctype="ToDo",
			metrics=[{"function": "count", "field": "name"}],
			group_by="status",
			order_by="status asc",
		)
		self.assertTrue(res["rows"])

	def test_argument_type_mismatch(self):
		for tool, args in [
			("list_doctypes", {"search": 5}),
			("search_documents", {"doctype": "ToDo", "limit": "abc"}),
			("search_documents", {"doctype": "ToDo", "filters": "status = 'Open'"}),
			("search_documents", {"doctype": "ToDo", "fields": "name"}),
			("run_report", {"report_name": "Addresses And Contacts", "filters": []}),
			("get_document", {"doctype": ["ToDo"], "name": "x"}),
			("search_documents", {"doctype": "ToDo", "limit": True}),
		]:
			with self.assertRaisesRegex(ToolError, "must be", msg=f"{tool} {args}"):
				call_tool(tool, args)

	def test_internal_error_is_wrapped(self):
		from unittest.mock import patch

		def boom(args):
			raise RuntimeError("secret traceback detail")

		with patch.dict(TOOLS["list_doctypes"], {"func": boom}):
			with self.assertRaisesRegex(ToolError, "Internal error while running list_doctypes") as ctx:
				call_tool("list_doctypes", {})
		self.assertNotIn("secret", str(ctx.exception))


class TestIndirectLeak(FrappeTestCase):
	"""Rows that reference a blocked DocType (e.g. a Comment on a User) are hidden."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.plain_todo = frappe.get_doc({"doctype": "ToDo", "description": "_mcp leak plain todo"}).insert()
		cls.comment = frappe.get_doc(
			{
				"doctype": "Comment",
				"comment_type": "Comment",
				"reference_doctype": "User",
				"reference_name": "Administrator",
				"content": "_mcp leak comment",
			}
		).insert(ignore_permissions=True)
		cls.ok_comment = frappe.get_doc(
			{
				"doctype": "Comment",
				"comment_type": "Comment",
				"reference_doctype": "ToDo",
				"reference_name": cls.plain_todo.name,
				"content": "_mcp leak ok comment",
			}
		).insert(ignore_permissions=True)
		cls.todo = frappe.get_doc(
			{
				"doctype": "ToDo",
				"description": "_mcp leak todo",
				"reference_type": "User",
				"reference_name": "Administrator",
			}
		).insert()

	def setUp(self):
		frappe.set_user("Administrator")

	def test_default_blocklist_contains_indirect_doctypes(self):
		from frappe_mcp.settings import DEFAULT_BLOCKED

		for dt in (
			"Deleted Document",
			"Version",
			"DocShare",
			"Prepared Report",
			"Data Import",
			"Data Export",
			"Scheduled Job Log",
			"Integration Request",
			"Webhook Request Log",
			"Email Queue",
			"Email Queue Recipient",
			"RQ Job",
			"RQ Worker",
			"Recorder",
			"Console Log",
			"Google Settings",
			"Webhook",
			"Webhook Header",
			"SMS Settings",
			"SMS Parameter",
			"LDAP Settings",
			"Dropbox Settings",
			"S3 Backup Settings",
			"Woocommerce Settings",
		):
			self.assertIn(dt, DEFAULT_BLOCKED)
		self.assertEqual(len(DEFAULT_BLOCKED), len(set(DEFAULT_BLOCKED)))

	def test_comment_on_blocked_doctype_hidden(self):
		res = _call(
			"search_documents",
			doctype="Comment",
			filters={"content": ["like", "_mcp leak%"]},
			fields=["name", "content"],
		)
		self.assertEqual([r["content"] for r in res["rows"]], ["_mcp leak ok comment"])
		count = _call("count_documents", doctype="Comment", filters=[["content", "like", "_mcp leak%"]])
		self.assertEqual(count["count"], 1)
		with self.assertRaisesRegex(ToolError, "not available"):
			_call("get_document", doctype="Comment", name=self.comment.name)
		self.assertEqual(
			_call("get_document", doctype="Comment", name=self.ok_comment.name)["name"], self.ok_comment.name
		)

	def test_todo_on_blocked_doctype_hidden(self):
		filters = {"description": ["like", "_mcp leak%"]}
		res = _call("search_documents", doctype="ToDo", filters=filters, fields=["name", "description"])
		self.assertEqual([r["description"] for r in res["rows"]], ["_mcp leak plain todo"])
		self.assertEqual(_call("count_documents", doctype="ToDo", filters=filters)["count"], 1)
		agg = _call(
			"aggregate",
			doctype="ToDo",
			metrics=[{"function": "count", "field": "name"}],
			group_by="reference_type",
		)
		self.assertNotIn("User", [r["reference_type"] for r in agg["rows"]])
		with self.assertRaisesRegex(ToolError, "not available"):
			_call("get_document", doctype="ToDo", name=self.todo.name)

	def test_reference_fields_detected(self):
		from frappe_mcp.guards import reference_fields

		self.assertIn("reference_doctype", reference_fields(frappe.get_meta("Comment")))
		self.assertIn("reference_doctype", reference_fields(frappe.get_meta("Communication")))
		self.assertIn("attached_to_doctype", reference_fields(frappe.get_meta("File")))
		self.assertIn("reference_type", reference_fields(frappe.get_meta("ToDo")))


class TestToolsRestricted(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.had_custom_perms = {
			dt: bool(frappe.db.exists("Custom DocPerm", {"parent": dt})) for dt in PERM_DOCTYPES
		}
		if not frappe.db.exists("Role", TEST_ROLE):
			frappe.get_doc({"doctype": "Role", "role_name": TEST_ROLE, "desk_access": 1}).insert()
		for dt in PERM_DOCTYPES:
			add_permission(dt, TEST_ROLE, 0, "read")
			frappe.clear_cache(doctype=dt)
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
		for dt in PERM_DOCTYPES:
			if not cls.had_custom_perms[dt]:
				reset_perms(dt)
			else:
				frappe.db.delete("Custom DocPerm", {"parent": dt, "role": TEST_ROLE})
			frappe.clear_cache(doctype=dt)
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

	def test_describe_child_table_fields_for_restricted_user(self):
		res = _call("describe_doctype", doctype="Contact")
		email = [c for c in res["child_tables"] if c["doctype"] == "Contact Email"]
		self.assertTrue(email)
		self.assertIn("email_id", [f["fieldname"] for f in email[0]["fields"]])
