from unittest.mock import patch

import frappe
from frappe.model.document import Document
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import api
from frappe_mcp.guards import ToolError
from frappe_mcp.tools import TOOLS, call_tool

PARENT_DT = "MCP Test Submittable"
CHILD_DT = "MCP Test Item"
READ_ROLE = "_MCP Test Write Reader"
READ_USER = "mcp_write_reader@example.com"
CATEGORY_DT = "MCP Test Category"
WRITE_ROLE = "_MCP Test Restricted Writer"
WRITE_USER = "mcp_restricted_writer@example.com"
SECRET_CATEGORY = "Hidden Category Zeta"
OPEN_CATEGORY = "Open Category"
WRITE_TOOLS = (
	"create_document",
	"update_document",
	"submit_document",
	"cancel_document",
	"amend_document",
	"delete_document",
)


def _call(_tool, **args):
	return call_tool(_tool, args)


NO_PERMS = {"write": 0, "create": 0, "delete": 0, "submit": 0, "cancel": 0, "amend": 0}


def _drop_doctypes():
	for dt in (PARENT_DT, CHILD_DT, CATEGORY_DT):
		if frappe.db.exists("DocType", dt):
			frappe.delete_doc("DocType", dt, force=True)
		# deleting a DocType keeps its table; drop it so no test data is left behind
		frappe.db.sql_ddl(f"drop table if exists `tab{dt}`")


def _make_doctypes():
	_drop_doctypes()
	frappe.get_doc(
		{
			"doctype": "DocType",
			"name": CATEGORY_DT,
			"module": "Frappe Mcp",
			"custom": 1,
			"autoname": "field:category_name",
			"fields": [
				{"fieldname": "category_name", "label": "Category Name", "fieldtype": "Data", "unique": 1}
			],
			"permissions": [
				{"role": "System Manager", "read": 1, "write": 1, "create": 1, "delete": 1},
				{"role": WRITE_ROLE, "read": 1, **NO_PERMS},
			],
		}
	).insert()
	frappe.get_doc(
		{
			"doctype": "DocType",
			"name": CHILD_DT,
			"module": "Frappe Mcp",
			"custom": 1,
			"istable": 1,
			"fields": [
				{"fieldname": "row_value", "label": "Row Value", "fieldtype": "Data"},
				{"fieldname": "secret", "label": "Secret", "fieldtype": "Password"},
				{"fieldname": "ref_type", "label": "Ref Type", "fieldtype": "Link", "options": "DocType"},
				{
					"fieldname": "ref_name",
					"label": "Ref Name",
					"fieldtype": "Dynamic Link",
					"options": "ref_type",
				},
			],
		}
	).insert()
	frappe.get_doc(
		{
			"doctype": "DocType",
			"name": PARENT_DT,
			"module": "Frappe Mcp",
			"custom": 1,
			"is_submittable": 1,
			"autoname": "hash",
			"fields": [
				{"fieldname": "subject", "label": "Test Subject", "fieldtype": "Data", "reqd": 1},
				{"fieldname": "remarks", "label": "Remarks", "fieldtype": "Small Text", "allow_on_submit": 1},
				{"fieldname": "items", "label": "Items", "fieldtype": "Table", "options": CHILD_DT},
				{"fieldname": "category", "label": "Category", "fieldtype": "Link", "options": CATEGORY_DT},
				{"fieldname": "computed", "label": "Computed", "fieldtype": "Data", "read_only": 1},
			],
			"permissions": [
				{
					"role": "System Manager",
					"read": 1,
					"write": 1,
					"create": 1,
					"delete": 1,
					"submit": 1,
					"cancel": 1,
					"amend": 1,
				},
				# DocPerm defaults write/create to 1: spell out the read-only row
				{"role": READ_ROLE, "read": 1, **NO_PERMS},
				{"role": WRITE_ROLE, "read": 1, **NO_PERMS, "write": 1},
			],
		}
	).insert()


class TestWriteTools(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		for role in (READ_ROLE, WRITE_ROLE):
			if not frappe.db.exists("Role", role):
				frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert()
		_make_doctypes()
		for user, role in ((READ_USER, READ_ROLE), (WRITE_USER, WRITE_ROLE)):
			if not frappe.db.exists("User", user):
				frappe.get_doc(
					{
						"doctype": "User",
						"email": user,
						"first_name": "MCP Test",
						"send_welcome_email": 0,
						"user_type": "System User",
					}
				).insert()
			frappe.get_doc("User", user).add_roles(role)
		for category in (SECRET_CATEGORY, OPEN_CATEGORY):
			frappe.get_doc({"doctype": CATEGORY_DT, "category_name": category}).insert(
				ignore_if_duplicate=True
			)
		frappe.db.delete("User Permission", {"user": WRITE_USER})
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": WRITE_USER,
				"allow": CATEGORY_DT,
				"for_value": OPEN_CATEGORY,
			}
		).insert()
		frappe.clear_cache(user=WRITE_USER)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.db.delete("User Permission", {"user": WRITE_USER})
		_drop_doctypes()
		frappe.clear_cache(user=WRITE_USER)
		frappe.db.commit()
		super().tearDownClass()

	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.set_user, "Administrator")
		settings = frappe.get_doc("MCP Settings")
		self._orig = (
			settings.allow_write,
			[r.document_type for r in settings.blocked_doctypes],
			[r.document_type for r in settings.write_blocked_doctypes],
		)
		self._settings(allow_write=1)
		self.addCleanup(self._restore)

	def _restore(self):
		frappe.set_user("Administrator")
		self._settings(allow_write=self._orig[0], blocked=self._orig[1], write_blocked=self._orig[2])

	def _settings(self, allow_write=None, blocked=None, write_blocked=None):
		doc = frappe.get_doc("MCP Settings")
		if allow_write is not None:
			doc.allow_write = allow_write
		if blocked is not None:
			doc.set("blocked_doctypes", [{"document_type": dt} for dt in blocked])
		if write_blocked is not None:
			doc.set("write_blocked_doctypes", [{"document_type": dt} for dt in write_blocked])
		doc.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

	def _new_parent(self, **values):
		return _call("create_document", doctype=PARENT_DT, values={"subject": "s", **values})

	def _log(self, tool, name):
		return frappe.get_all(
			"MCP Request Log",
			filters={"tool": tool, "reference_name": name},
			fields=["status", "reference_doctype", "error"],
		)

	def _has_comment(self, doctype, name, action):
		return frappe.db.exists(
			"Comment",
			{
				"reference_doctype": doctype,
				"reference_name": name,
				"comment_type": "Info",
				"content": f"{action} via MCP by Administrator",
			},
		)

	# ------------------------------------------------------------ lifecycle

	def test_create_update_delete_todo(self):
		res = _call("create_document", doctype="ToDo", values={"description": "_mcp write todo"})
		self.assertEqual(set(res), {"doctype", "name", "docstatus", "modified", "doc"})
		name = res["name"]
		self.assertEqual(res["doctype"], "ToDo")
		self.assertEqual(res["docstatus"], 0)
		self.assertEqual(res["doc"]["description"], "_mcp write todo")
		self.assertEqual(frappe.db.get_value("ToDo", name, "description"), "_mcp write todo")
		self.assertTrue(self._has_comment("ToDo", name, "Created"))
		self.assertEqual(self._log("create_document", name)[0].status, "Success")

		res = _call("update_document", doctype="ToDo", name=name, values={"description": "changed"})
		self.assertEqual(res["doc"]["description"], "changed")
		self.assertEqual(frappe.db.get_value("ToDo", name, "description"), "changed")
		self.assertTrue(self._has_comment("ToDo", name, "Updated"))
		self.assertEqual(self._log("update_document", name)[0].status, "Success")

		res = _call("delete_document", doctype="ToDo", name=name)
		self.assertEqual(res, {"doctype": "ToDo", "name": name, "deleted": True})
		self.assertFalse(frappe.db.exists("ToDo", name))
		self.assertEqual(self._log("delete_document", name)[0].status, "Success")

	def test_submit_cancel_amend(self):
		res = self._new_parent(items=[{"row_value": "a"}])
		name = res["name"]
		res = _call("submit_document", doctype=PARENT_DT, name=name)
		self.assertEqual(res["docstatus"], 1)
		res = _call("cancel_document", doctype=PARENT_DT, name=name)
		self.assertEqual(res["docstatus"], 2)
		res = _call("amend_document", doctype=PARENT_DT, name=name, values={"subject": "amended"})
		self.assertEqual(res["name"], f"{name}-1")
		self.assertEqual(res["docstatus"], 0)
		self.assertEqual(res["doc"]["amended_from"], name)
		self.assertEqual(res["doc"]["subject"], "amended")
		self.assertEqual([r["row_value"] for r in res["doc"]["items"]], ["a"])
		for action in ("Created", "Submitted", "Cancelled"):
			self.assertTrue(self._has_comment(PARENT_DT, name, action), action)
		self.assertTrue(self._has_comment(PARENT_DT, f"{name}-1", "Amended"))
		for tool in ("submit_document", "cancel_document"):
			self.assertEqual(self._log(tool, name)[0].status, "Success", tool)

	def test_amend_requires_cancelled(self):
		name = self._new_parent()["name"]
		with self.assertRaisesRegex(ToolError, "cancelled"):
			_call("amend_document", doctype=PARENT_DT, name=name)

	def test_get_new_document_defaults(self):
		res = _call("get_new_document_defaults", doctype="ToDo")
		self.assertEqual(res["doctype"], "ToDo")
		self.assertEqual(res["status"], "Open")
		self.assertFalse([k for k in res if k.startswith("__")])

	# ------------------------------------------------------------ guards

	def test_write_disabled(self):
		self._settings(allow_write=0)
		for tool, args in (
			("create_document", {"doctype": "ToDo", "values": {"description": "x"}}),
			("delete_document", {"doctype": "ToDo", "name": "x"}),
		):
			with self.assertRaisesRegex(ToolError, "Write access is disabled in MCP Settings"):
				call_tool(tool, args)

	def test_permission_refused(self):
		draft = self._new_parent()["name"]
		submitted = self._new_parent()["name"]
		_call("submit_document", doctype=PARENT_DT, name=submitted)
		cancelled = self._new_parent()["name"]
		_call("submit_document", doctype=PARENT_DT, name=cancelled)
		_call("cancel_document", doctype=PARENT_DT, name=cancelled)
		frappe.set_user(READ_USER)
		cases = (
			("create_document", {"values": {"subject": "x"}}),
			("update_document", {"name": draft, "values": {"subject": "x"}}),
			("submit_document", {"name": draft}),
			("cancel_document", {"name": submitted}),
			("amend_document", {"name": cancelled}),
			("delete_document", {"name": draft}),
		)
		for tool, args in cases:
			with self.assertRaisesRegex(ToolError, "No permission", msg=tool):
				call_tool(tool, {"doctype": PARENT_DT, **args})
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value(PARENT_DT, draft, "docstatus"), 0)
		self.assertTrue(frappe.db.exists(PARENT_DT, draft))
		self.assertEqual(self._log("submit_document", draft)[0].status, "Error")

	def test_case_variant_doctype_refused(self):
		for dt in ("todo", "TODO", "ToDo ", " ToDo"):
			with self.assertRaisesRegex(ToolError, "Unknown DocType"):
				_call("create_document", doctype=dt, values={"description": "x"})
		name = _call("create_document", doctype="ToDo", values={"description": "x"})["name"]
		with self.assertRaisesRegex(ToolError, "not found"):
			_call("update_document", doctype="ToDo", name=name.upper(), values={"description": "y"})

	def test_blocked_doctype_refused(self):
		with self.assertRaisesRegex(ToolError, "not available to the assistant"):
			_call("create_document", doctype="User", values={"email": "x@example.com", "first_name": "x"})

	def test_unknown_and_forbidden_fields_refused(self):
		with self.assertRaisesRegex(ToolError, "Unknown field"):
			_call("create_document", doctype="ToDo", values={"description": "x", "nope": 1})
		for key in ("docstatus", "owner", "amended_from", "modified"):
			with self.assertRaises(ToolError, msg=key):
				_call("create_document", doctype="ToDo", values={"description": "x", key: "1"})

	def test_update_submitted_non_allow_on_submit_refused(self):
		name = self._new_parent()["name"]
		_call("submit_document", doctype=PARENT_DT, name=name)
		with self.assertRaisesRegex(ToolError, "subject.*cannot be changed after submission"):
			_call("update_document", doctype=PARENT_DT, name=name, values={"subject": "changed"})
		with self.assertRaisesRegex(ToolError, "items.*cannot be changed after submission"):
			_call("update_document", doctype=PARENT_DT, name=name, values={"items": [{"row_value": "b"}]})
		self.assertEqual(frappe.db.get_value(PARENT_DT, name, "subject"), "s")
		res = _call("update_document", doctype=PARENT_DT, name=name, values={"remarks": "allowed"})
		self.assertEqual(res["doc"]["remarks"], "allowed")
		self.assertEqual(res["docstatus"], 1)

	def test_update_cancelled_refused(self):
		name = self._new_parent()["name"]
		_call("submit_document", doctype=PARENT_DT, name=name)
		_call("cancel_document", doctype=PARENT_DT, name=name)
		with self.assertRaisesRegex(ToolError, "amend_document"):
			_call("update_document", doctype=PARENT_DT, name=name, values={"remarks": "x"})

	def test_child_table_password_field_refused(self):
		with self.assertRaisesRegex(ToolError, "secret"):
			self._new_parent(items=[{"row_value": "a", "secret": "hunter2"}])
		name = self._new_parent(items=[{"row_value": "a"}])["name"]
		with self.assertRaisesRegex(ToolError, "secret"):
			_call(
				"update_document",
				doctype=PARENT_DT,
				name=name,
				values={"items": [{"row_value": "b", "secret": "hunter2"}]},
			)
		# the refused secret is not written to the audit log either
		self.assertFalse(frappe.db.exists("MCP Request Log", {"arguments": ["like", "%hunter2%"]}))

	def test_blocked_child_table_refused(self):
		self._settings(blocked=[*self._orig[1], CHILD_DT])
		with self.assertRaisesRegex(ToolError, "items"):
			self._new_parent(items=[{"row_value": "a"}])

	def test_child_rows_replace_and_append(self):
		res = self._new_parent(items=[{"row_value": "a"}, {"row_value": "b"}])
		name = res["name"]
		first = res["doc"]["items"][0]["name"]
		res = _call(
			"update_document",
			doctype=PARENT_DT,
			name=name,
			values={"items": [{"name": first, "row_value": "a2"}, {"row_value": "c"}]},
		)
		self.assertEqual([r["row_value"] for r in res["doc"]["items"]], ["a2", "c"])
		self.assertEqual(res["doc"]["items"][0]["name"], first)
		self.assertEqual([r["idx"] for r in res["doc"]["items"]], [1, 2])
		res = _call(
			"update_document",
			doctype=PARENT_DT,
			name=name,
			values={"items": [{"row_value": "d"}]},
			child_tables_mode="append",
		)
		self.assertEqual([r["row_value"] for r in res["doc"]["items"]], ["a2", "c", "d"])

	def test_child_row_of_other_document_refused(self):
		other = self._new_parent(items=[{"row_value": "theirs"}])
		row = other["doc"]["items"][0]["name"]
		mine = self._new_parent()["name"]
		with self.assertRaisesRegex(ToolError, "row"):
			_call(
				"update_document",
				doctype=PARENT_DT,
				name=mine,
				values={"items": [{"name": row, "row_value": "stolen"}]},
			)
		self.assertEqual(
			frappe.db.get_value(CHILD_DT, row, ["parent", "row_value"]), (other["name"], "theirs")
		)
		with self.assertRaises(ToolError):
			self._new_parent(items=[{"name": row, "row_value": "stolen"}])

	def test_timestamp_mismatch_message(self):
		name = _call("create_document", doctype="ToDo", values={"description": "ts"})["name"]
		# v15: "Document has been modified after you have opened it"; v16 names the document first
		with self.assertRaisesRegex(ToolError, "has been modified after you have opened it"):
			_call(
				"update_document",
				doctype="ToDo",
				name=name,
				values={"description": "stale", "modified": "2000-01-01 00:00:00.000000"},
			)
		self.assertEqual(frappe.db.get_value("ToDo", name, "description"), "ts")
		self.assertEqual(frappe.local.message_log, [])
		current = frappe.db.get_value("ToDo", name, "modified")
		res = _call(
			"update_document",
			doctype="ToDo",
			name=name,
			values={"description": "fresh", "modified": str(current)},
		)
		self.assertEqual(res["doc"]["description"], "fresh")

	def test_validation_message_surfaces(self):
		with self.assertRaisesRegex(ToolError, "Test Subject") as ctx:
			_call("create_document", doctype=PARENT_DT, values={"remarks": "no subject"})
		self.assertNotIn("<", str(ctx.exception))
		self.assertEqual(frappe.local.message_log, [])

	def test_failure_rolled_back_and_logged(self):
		orig = Document.run_post_save_methods
		marker = "_mcp half done todo"

		def boom(self):
			if self.doctype == "ToDo":
				raise frappe.ValidationError("boom after insert")
			return orig(self)

		with patch.object(Document, "run_post_save_methods", boom):
			with self.assertRaisesRegex(ToolError, "boom after insert"):
				_call("create_document", doctype="ToDo", values={"description": marker})
		self.assertFalse(frappe.db.exists("ToDo", {"description": marker}))
		rows = frappe.get_all(
			"MCP Request Log",
			filters={"tool": "create_document", "arguments": ["like", f"%{marker}%"]},
			fields=["status", "error"],
		)
		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0].status, "Error")
		self.assertIn("boom after insert", rows[0].error)

	def test_tools_list_annotations(self):
		tools = api._dispatch(frappe.get_doc("MCP Settings"), "Administrator", 1, "tools/list", {})
		tools = {t["name"]: t for t in tools["result"]["tools"]}
		from frappe_mcp.tools import available_tools

		self.assertEqual(set(tools), set(available_tools()))
		for name in WRITE_TOOLS:
			ann = tools[name]["annotations"]
			self.assertIs(ann["readOnlyHint"], False, name)
			self.assertIs(ann["destructiveHint"], True, name)
			self.assertIs(ann["idempotentHint"], False, name)
			self.assertIs(ann["openWorldHint"], False, name)
			self.assertTrue(ann["title"], name)
		for name in ("search_documents", "get_document", "get_new_document_defaults"):
			ann = tools[name]["annotations"]
			self.assertIs(ann["readOnlyHint"], True, name)
			self.assertIs(ann["openWorldHint"], False, name)
			self.assertNotIn("destructiveHint", ann)

	# ------------------------------------------------------------ fix round 1

	def test_failed_write_discards_queued_callbacks(self):
		orig = Document.run_post_save_methods
		queued = {}

		def queue_then_fail(self):
			if self.doctype == "ToDo":
				queued["before"] = lambda: None
				queued["after"] = lambda: None
				frappe.db.before_commit.add(queued["before"])
				frappe.db.after_commit.add(queued["after"])
				if not getattr(frappe.local, "_webhook_queue", None):
					frappe.local._webhook_queue = []
				frappe.local._webhook_queue.append(frappe._dict(doc=self, webhook=None))
				frappe.publish_realtime("mcp_test_event", {"marker": 1}, after_commit=True)
				raise frappe.ValidationError("fail after queueing")
			return orig(self)

		with patch.object(Document, "run_post_save_methods", queue_then_fail):
			with self.assertRaisesRegex(ToolError, "fail after queueing"):
				_call("create_document", doctype="ToDo", values={"description": "_mcp callbacks"})
		self.assertTrue(queued)
		self.assertNotIn(queued["before"], frappe.db.before_commit._functions)
		self.assertNotIn(queued["after"], frappe.db.after_commit._functions)
		webhooks = getattr(frappe.local, "_webhook_queue", None) or []
		self.assertFalse([w for w in webhooks if w.doc.doctype == "ToDo"])
		events = getattr(frappe.local, "_realtime_log", None) or []
		self.assertFalse([e for e in events if "mcp_test_event" in e])

	def test_permission_error_does_not_leak_linked_values(self):
		hidden = self._new_parent(category=SECRET_CATEGORY)["name"]
		visible = self._new_parent(category=OPEN_CATEGORY)["name"]
		frappe.set_user(WRITE_USER)
		with self.assertRaisesRegex(ToolError, "No permission") as ctx:
			_call("update_document", doctype=PARENT_DT, name=hidden, values={"subject": "x"})
		self.assertNotIn(SECRET_CATEGORY, str(ctx.exception))
		self.assertEqual(frappe.local.message_log, [])
		with self.assertRaisesRegex(ToolError, "No permission") as ctx:
			_call("get_document", doctype=PARENT_DT, name=hidden)
		self.assertNotIn(SECRET_CATEGORY, str(ctx.exception))
		# the same user may change the record their User Permission allows
		res = _call("update_document", doctype=PARENT_DT, name=visible, values={"subject": "ok"})
		self.assertEqual(res["doc"]["subject"], "ok")
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value(PARENT_DT, hidden, "subject"), "s")

	def test_write_blocked_doctypes(self):
		with self.assertRaisesRegex(
			ToolError, "DocType System Settings cannot be changed through the assistant"
		):
			_call(
				"update_document",
				doctype="System Settings",
				name="System Settings",
				values={"country": "India"},
			)
		with self.assertRaisesRegex(ToolError, "Role Permissions Manager"):
			_call(
				"create_document",
				doctype="Custom DocPerm",
				values={"parent": "ToDo", "role": "Guest", "read": 1},
			)
		# read tools are unaffected
		self.assertEqual(
			_call("get_document", doctype="System Settings", name="System Settings")["name"],
			"System Settings",
		)
		self._settings(write_blocked=[*self._orig[2], CHILD_DT])
		with self.assertRaisesRegex(ToolError, f"DocType {CHILD_DT} cannot be changed through the assistant"):
			self._new_parent(items=[{"row_value": "a"}])

	def test_file_write_blocked_by_default(self):
		from frappe_mcp.install import ensure_defaults

		ensure_defaults()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		file = frappe.get_doc(
			{"doctype": "File", "file_name": "_mcp_blocked.txt", "content": "x", "is_private": 1}
		).insert()
		with self.assertRaisesRegex(ToolError, "DocType File cannot be changed through the assistant"):
			_call("update_document", doctype="File", name=file.name, values={"is_private": 0})
		with self.assertRaisesRegex(ToolError, "DocType Page cannot be changed through the assistant"):
			_call("create_document", doctype="Page", values={"page_name": "_mcp_page", "module": "Desk"})

	def test_read_only_and_nested_set_fields_refused(self):
		name = self._new_parent()["name"]
		with self.assertRaisesRegex(ToolError, "computed in MCP Test Submittable is read-only"):
			_call("update_document", doctype=PARENT_DT, name=name, values={"computed": "x"})
		for key in ("lft", "rgt", "old_parent"):
			with self.assertRaisesRegex(ToolError, f"{key} in ToDo is read-only"):
				_call("create_document", doctype="ToDo", values={"description": "x", key: 1})

	def test_read_only_field_does_not_refuse_the_document(self):
		res = self._new_parent(computed="x", items=[{"row_value": "a", "idx": 7, "parent": "other"}])
		self.assertEqual([(n["field"], n["asked"]) for n in res["not_set"]], [("computed", "x")])
		self.assertFalse(frappe.db.get_value(PARENT_DT, res["name"], "computed"))
		self.assertEqual((res["doc"]["items"][0]["idx"], res["doc"]["items"][0]["row_value"]), (1, "a"))
		self.assertNotIn("not_set", self._new_parent())

	def test_child_row_names_validated(self):
		res = self._new_parent(items=[{"row_value": "a"}])
		name, row = res["name"], res["doc"]["items"][0]["name"]
		for bad in (5, ["x"], "", None):
			with self.assertRaisesRegex(ToolError, "row name must be a non-empty string", msg=repr(bad)):
				_call("update_document", doctype=PARENT_DT, name=name, values={"items": [{"name": bad}]})
		with self.assertRaisesRegex(ToolError, "more than once"):
			_call(
				"update_document",
				doctype=PARENT_DT,
				name=name,
				values={"items": [{"name": row, "row_value": "b"}, {"name": row, "row_value": "c"}]},
			)

	def test_child_dynamic_link_to_blocked_doctype_refused(self):
		with self.assertRaisesRegex(ToolError, "not available to the assistant"):
			self._new_parent(items=[{"ref_type": "User", "ref_name": "Administrator"}])
		name = self._new_parent(items=[{"ref_type": "ToDo"}])["name"]
		with self.assertRaisesRegex(ToolError, "not available to the assistant"):
			_call(
				"update_document",
				doctype=PARENT_DT,
				name=name,
				values={"items": [{"ref_type": "User", "ref_name": "Administrator"}]},
			)

	def test_forbidden_keys_in_rows_and_update(self):
		# a row copied from a document that was read carries these: they are left out, never applied
		for key in ("docstatus", "parent", "parenttype", "idx", "owner"):
			res = self._new_parent(items=[{"row_value": "x"}, {"row_value": "a", key: 1}])
			row = frappe.get_doc(PARENT_DT, res["name"]).get("items")[1]
			self.assertEqual(
				(row.docstatus, row.parent, row.parenttype, row.idx, row.owner),
				(0, res["name"], PARENT_DT, 2, frappe.session.user),
				key,
			)
		with self.assertRaises(ToolError):
			self._new_parent(items=[{"row_value": "a", "__islocal": 1}])
		name = self._new_parent()["name"]
		with self.assertRaisesRegex(ToolError, "docstatus"):
			_call("update_document", doctype=PARENT_DT, name=name, values={"docstatus": 1})
		with self.assertRaises(ToolError):
			_call("update_document", doctype=PARENT_DT, name=name, values={"name": "renamed"})
		self.assertEqual(frappe.db.get_value(PARENT_DT, name, "docstatus"), 0)
		self.assertFalse(frappe.db.exists(PARENT_DT, "renamed"))
