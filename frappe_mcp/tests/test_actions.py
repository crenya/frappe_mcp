import json

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.guards import ToolError
from frappe_mcp.settings import DEFAULT_BLOCKED_METHODS
from frappe_mcp.tools import TOOLS, call_tool

EMAIL_GROUP_MODULE = "frappe.email.doctype.email_group.email_group"
FIXTURES = "frappe_mcp.tests.fixtures_actions"


def _call(_tool, **args):
	return call_tool(_tool, args)


class TestActions(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.set_user, "Administrator")
		settings = frappe.get_doc("MCP Settings")
		orig = (settings.allow_write, settings.blocked_methods, settings.allow_run_action)
		self.addCleanup(
			self._settings, allow_write=orig[0], blocked_methods=orig[1], allow_run_action=orig[2]
		)
		# the test fixtures live in frappe_mcp.*, which the defaults block
		methods = [m for m in DEFAULT_BLOCKED_METHODS if m != "frappe_mcp.*"]
		self._settings(allow_write=1, blocked_methods="\n".join(methods), allow_run_action=1)

	def _settings(self, **values):
		frappe.set_user("Administrator")
		doc = frappe.get_doc("MCP Settings")
		doc.update(values)
		doc.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

	def _block(self, *methods):
		current = frappe.get_doc("MCP Settings").blocked_methods or ""
		self._settings(blocked_methods="\n".join([current, *methods]))

	def _email_group(self, **values):
		title = "_mcp action group"
		if not frappe.db.exists("Email Group", title):
			frappe.get_doc({"doctype": "Email Group", "title": title}).insert()
		doc = frappe.get_doc("Email Group", title)
		doc.update({"welcome_url": "https://example.com/welcome", "add_query_parameters": 0, **values})
		doc.save()
		return doc

	def _logs(self, **filters):
		return frappe.get_all(
			"MCP Request Log",
			filters={"tool": "run_action", **filters},
			fields=["status", "action_method", "reference_doctype", "reference_name", "error"],
			order_by="creation desc",
		)

	# ------------------------------------------------------------ registry

	def test_registered_with_annotations(self):
		self.assertIs(TOOLS["list_actions"]["annotations"]["readOnlyHint"], True)
		annotations = TOOLS["run_action"]["annotations"]
		self.assertIs(annotations["readOnlyHint"], False)
		self.assertIs(annotations["destructiveHint"], True)
		self.assertIs(annotations["idempotentHint"], False)
		self.assertIn("save", TOOLS["run_action"]["description"])

	# ------------------------------------------------------------ list_actions

	def test_list_actions_finds_module_and_document_methods(self):
		res = _call("list_actions", doctype="Email Group")
		self.assertEqual(res["doctype"], "Email Group")
		by_name = {a["name"]: a for a in res["actions"]}

		module = by_name["add_subscribers"]
		self.assertEqual(module["kind"], "module")
		self.assertEqual(module["method"], f"{EMAIL_GROUP_MODULE}.add_subscribers")
		self.assertEqual(
			module["parameters"],
			[
				{"name": "name", "required": True, "default": None},
				{"name": "email_list", "required": True, "default": None},
			],
		)
		self.assertIn("GET", module["http_methods"])
		self.assertEqual(by_name["import_from"]["kind"], "module")

		doc_action = by_name["preview_welcome_url"]
		self.assertEqual(doc_action["kind"], "document")
		self.assertEqual(doc_action["method"], "preview_welcome_url")
		self.assertEqual(doc_action["parameters"], [{"name": "email", "required": False, "default": None}])
		self.assertEqual(doc_action["description"], "Get Welcome URL for the email group.")

		# generic Document methods (submit, cancel, rename, add_comment) have dedicated tools
		for generic in ("submit", "cancel", "rename", "add_comment"):
			self.assertNotIn(generic, by_name)

	def test_list_actions_blocked_filtered(self):
		self._block(f"{EMAIL_GROUP_MODULE}.add_subscribers", f"{EMAIL_GROUP_MODULE}.EmailGroup.*")
		names = {a["name"] for a in _call("list_actions", doctype="Email Group")["actions"]}
		self.assertNotIn("add_subscribers", names)
		self.assertNotIn("preview_welcome_url", names)
		self.assertIn("import_from", names)

	def test_list_actions_blocked_doctype_refused(self):
		for doctype in ("User", "user", "email group"):
			with self.assertRaises(ToolError, msg=doctype):
				_call("list_actions", doctype=doctype)

	def test_list_actions_todo(self):
		res = _call("list_actions", doctype="ToDo")
		self.assertIn("frappe.desk.doctype.todo.todo.new_todo", {a["method"] for a in res["actions"]})

	# ------------------------------------------------------------ run_action: module form

	def test_run_action_module(self):
		res = _call(
			"run_action", method="frappe.desk.search.search_link", args={"doctype": "ToDo", "txt": ""}
		)
		self.assertEqual(set(res), {"result", "messages"})
		self.assertIsInstance(res["result"], list)

	def test_run_action_blocked_method_refused(self):
		for method in ("frappe.client.get_count", "frappe.client.insert", "frappe.utils.now"):
			with self.assertRaisesRegex(ToolError, "not an allowed action", msg=method):
				_call("run_action", method=method, args={"doctype": "ToDo"})

	def test_run_action_case_variant_method_refused(self):
		for method in (
			"FRAPPE.DESK.SEARCH.SEARCH_LINK",
			"Frappe.desk.search.search_link",
			" frappe.desk.search.search_link",
			"frappe.desk.search.search_link ",
		):
			with self.assertRaisesRegex(ToolError, "not an allowed action", msg=method):
				_call("run_action", method=method, args={"doctype": "ToDo", "txt": ""})

	def test_run_action_dispatcher_args_checked_against_blocklist(self):
		# make_mapped_doc / search_link(query=...) call another whitelisted method by name
		cases = (
			("frappe.model.mapper.make_mapped_doc", {"method": "frappe.core.doctype.user.user.get_roles"}),
			(
				"frappe.desk.search.search_link",
				{"doctype": "ToDo", "txt": "", "query": "frappe.core.doctype.user.user.user_query"},
			),
		)
		for method, args in cases:
			with self.assertRaisesRegex(ToolError, "not an allowed action", msg=method):
				_call("run_action", method=method, args=args)

	def test_run_action_blocked_doctype_in_args_refused(self):
		for doctype in ("User", "user"):
			with self.assertRaisesRegex(ToolError, "not available"):
				_call(
					"run_action",
					method="frappe.desk.search.search_link",
					args={"doctype": doctype, "txt": ""},
				)

	def test_run_action_requires_allow_write(self):
		self._settings(allow_write=0)
		with self.assertRaisesRegex(ToolError, "Write access is disabled in MCP Settings"):
			_call("run_action", method="frappe.desk.search.search_link", args={"doctype": "ToDo", "txt": ""})
		with self.assertRaisesRegex(ToolError, "Write access is disabled in MCP Settings"):
			_call("run_action", doctype="Email Group", name="x", doc_method="preview_welcome_url")

	def test_run_action_exactly_one_form(self):
		with self.assertRaisesRegex(ToolError, "either"):
			_call("run_action")
		with self.assertRaisesRegex(ToolError, "either"):
			_call(
				"run_action",
				method="frappe.desk.search.search_link",
				doctype="Email Group",
				name="x",
				doc_method="preview_welcome_url",
			)
		with self.assertRaisesRegex(ToolError, "either"):
			_call("run_action", doctype="Email Group", doc_method="preview_welcome_url")

	def test_run_action_audit_logged(self):
		_call("run_action", method=f"{FIXTURES}.echo", args={"value": "hello"})
		log = self._logs(action_method=f"{FIXTURES}.echo")[0]
		self.assertEqual(log.status, "Success")

		with self.assertRaises(ToolError):
			_call("run_action", method="frappe.client.get_count", args={"doctype": "ToDo"})
		log = self._logs(action_method="frappe.client.get_count")[0]
		self.assertEqual(log.status, "Error")
		self.assertIn("not an allowed action", log.error)

	def test_run_action_secret_args_not_logged(self):
		_call("run_action", method=f"{FIXTURES}.echo", args={"value": "x", "password": "hunter2"})
		row = frappe.get_all(
			"MCP Request Log",
			filters={"tool": "run_action", "action_method": f"{FIXTURES}.echo"},
			fields=["arguments"],
			order_by="creation desc",
			limit=1,
		)[0]
		self.assertNotIn("hunter2", row.arguments)

	def test_run_action_failure_rolled_back(self):
		description = "_mcp action rollback"
		with self.assertRaisesRegex(ToolError, "Action failed on purpose"):
			_call("run_action", method=f"{FIXTURES}.fail_after_insert", args={"description": description})
		self.assertFalse(frappe.db.exists("ToDo", {"description": description}))
		self.assertEqual(self._logs(action_method=f"{FIXTURES}.fail_after_insert")[0].status, "Error")

	def test_run_action_ignore_permissions_arg_dropped(self):
		res = _call("run_action", method=f"{FIXTURES}.echo", args={"value": 1, "ignore_permissions": 1})
		self.assertEqual(res["result"], {"value": 1})

	# ------------------------------------------------------------ mapper results

	def test_mapper_result_returned_unsaved(self):
		res = _call("run_action", method=f"{FIXTURES}.make_todo", args={"description": "_mcp mapped"})[
			"result"
		]
		self.assertEqual(res["doctype"], "ToDo")
		self.assertEqual(res["description"], "_mcp mapped")
		self.assertFalse([k for k in res if k.startswith("__")])
		self.assertFalse(frappe.db.exists("ToDo", {"description": "_mcp mapped"}))

	def test_mapper_result_saved(self):
		res = _call(
			"run_action",
			method=f"{FIXTURES}.make_todo",
			args={"description": "_mcp mapped saved"},
			save=True,
			values={"priority": "High"},
		)["result"]
		self.assertEqual(set(res), {"doctype", "name", "docstatus", "modified", "doc"})
		self.assertEqual(res["doctype"], "ToDo")
		self.assertEqual(res["docstatus"], 0)
		stored = frappe.db.get_value("ToDo", res["name"], ["description", "priority"], as_dict=True)
		self.assertEqual(stored, {"description": "_mcp mapped saved", "priority": "High"})
		self.assertTrue(
			frappe.db.exists(
				"Comment",
				{
					"reference_doctype": "ToDo",
					"reference_name": res["name"],
					"content": "Created via MCP by Administrator",
				},
			)
		)
		log = self._logs(action_method=f"{FIXTURES}.make_todo", reference_name=res["name"])
		self.assertEqual(log[0].status, "Success")
		self.assertEqual(log[0].reference_doctype, "ToDo")

	def test_mapper_save_values_guarded(self):
		for values in ({"docstatus": 1}, {"owner": "x@example.com"}, {"no_such_field": 1}):
			with self.assertRaises(ToolError, msg=values):
				_call(
					"run_action",
					method=f"{FIXTURES}.make_todo",
					args={"description": "_mcp mapped guarded"},
					save=True,
					values=values,
				)
		self.assertFalse(frappe.db.exists("ToDo", {"description": "_mcp mapped guarded"}))

	def test_mapper_save_write_blocked_refused(self):
		settings = frappe.get_doc("MCP Settings")
		orig = [r.document_type for r in settings.write_blocked_doctypes]
		self.addCleanup(self._settings, write_blocked_doctypes=[{"document_type": dt} for dt in orig])
		self._settings(write_blocked_doctypes=[{"document_type": dt} for dt in [*orig, "ToDo"]])
		with self.assertRaisesRegex(ToolError, "cannot be changed"):
			_call(
				"run_action",
				method=f"{FIXTURES}.make_todo",
				args={"description": "_mcp mapped wb"},
				save=True,
			)

	def test_mapper_values_need_save(self):
		with self.assertRaisesRegex(ToolError, "save"):
			_call(
				"run_action",
				method=f"{FIXTURES}.make_todo",
				args={"description": "x"},
				values={"priority": "High"},
			)

	def test_save_needs_new_document(self):
		with self.assertRaisesRegex(ToolError, "new"):
			_call("run_action", method=f"{FIXTURES}.echo", args={"value": 1}, save=True)

	def test_result_of_blocked_doctype_refused(self):
		with self.assertRaisesRegex(ToolError, "not available"):
			_call("run_action", method=f"{FIXTURES}.make_blocked_doc")

	# ------------------------------------------------------------ run_action: document form

	def test_run_action_document_method(self):
		group = self._email_group(add_query_parameters=1)
		res = _call(
			"run_action",
			doctype="Email Group",
			name=group.name,
			doc_method="preview_welcome_url",
			args={"email": "a@example.com", "unknown": 1},
		)["result"]
		self.assertIn("https://example.com/welcome", res)
		self.assertIn("email=a%40example.com", res)
		self.assertTrue(
			frappe.db.exists(
				"Comment",
				{
					"reference_doctype": "Email Group",
					"reference_name": group.name,
					"content": "Ran preview_welcome_url via MCP by Administrator",
				},
			)
		)
		log = self._logs(
			action_method=f"{EMAIL_GROUP_MODULE}.EmailGroup.preview_welcome_url", reference_name=group.name
		)[0]
		self.assertEqual((log.status, log.reference_doctype), ("Success", "Email Group"))

	def test_run_action_document_method_not_whitelisted_refused(self):
		group = self._email_group()
		for method in (
			"db_set",
			"validate",
			"on_trash",
			"get_welcome_url",
			"_validate_links",
			"__init__",
			"__class__",
			"submit",
			"cancel",
			"rename",
			"add_comment",
			"welcome_url",
			"no_such_method",
			"preview_welcome_url.__func__",
		):
			with self.assertRaisesRegex(ToolError, "not an allowed action", msg=method):
				_call("run_action", doctype="Email Group", name=group.name, doc_method=method, args={"x": 1})
		self.assertEqual(frappe.db.get_value("Email Group", group.name, "welcome_url"), group.welcome_url)

	def test_run_action_document_method_blocked(self):
		group = self._email_group()
		self._block(f"{EMAIL_GROUP_MODULE}.EmailGroup.preview_welcome_url")
		with self.assertRaisesRegex(ToolError, "not an allowed action"):
			_call("run_action", doctype="Email Group", name=group.name, doc_method="preview_welcome_url")

	def test_run_action_document_case_variants_refused(self):
		group = self._email_group()
		with self.assertRaises(ToolError):
			_call("run_action", doctype="email group", name=group.name, doc_method="preview_welcome_url")
		with self.assertRaises(ToolError):
			_call(
				"run_action", doctype="Email Group", name=group.name.upper(), doc_method="preview_welcome_url"
			)
		with self.assertRaises(ToolError):
			_call("run_action", doctype="User", name="Administrator", doc_method="preview_welcome_url")

	def test_run_action_document_needs_read_permission(self):
		group = self._email_group()
		email = "mcp-action-guest-like@example.com"
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{"doctype": "User", "email": email, "first_name": "Action", "send_welcome_email": 0}
			).insert()
		frappe.set_user(email)
		with self.assertRaisesRegex(ToolError, "[Pp]ermission"):
			_call("run_action", doctype="Email Group", name=group.name, doc_method="preview_welcome_url")

	# ------------------------------------------------------------ fix round 1

	def test_run_action_returns_messages(self):
		res = _call("run_action", method=f"{FIXTURES}.echo", args={"value": 1, "message": "Done & dusted"})
		self.assertEqual(res, {"result": {"value": 1}, "messages": ["Done & dusted"]})
		self.assertFalse(frappe.local.message_log)

	def test_generator_result_converted(self):
		res = _call("run_action", method=f"{FIXTURES}.todo_generator", args={"description": "_mcp gen"})
		self.assertEqual(res["result"][0]["description"], "_mcp gen")
		self.assertFalse([k for k in res["result"][0] if k.startswith("__")])

	def test_dispatcher_alias_of_blocked_method_refused(self):
		alias = f"{FIXTURES}.get_count"  # is frappe.client.get_count
		cases = (
			("frappe.model.mapper.make_mapped_doc", {"method": alias, "source_name": "x"}),
			("frappe.desk.search.search_link", {"doctype": "ToDo", "txt": "", "query": alias}),
		)
		for method, args in cases:
			with self.assertRaisesRegex(ToolError, "not an allowed action", msg=method):
				_call("run_action", method=method, args=args)

	def test_dispatcher_legitimate_mapper_passes(self):
		res = _call(
			"run_action",
			method="frappe.model.mapper.make_mapped_doc",
			args={"method": f"{FIXTURES}.make_mapped", "source_name": "SRC-1"},
		)
		self.assertEqual(res["result"]["doctype"], "ToDo")
		self.assertEqual(res["result"]["description"], "_mcp mapped from SRC-1")

	def test_dispatcher_raw_method_checked_as_well_as_override(self):
		# a raw path that is not an allowed action is refused even if an override maps it to one
		from unittest.mock import patch

		legit = f"{FIXTURES}.make_mapped"
		with patch.object(frappe, "override_whitelisted_method", lambda method: legit):
			with self.assertRaisesRegex(ToolError, "not an allowed action"):
				_call(
					"run_action",
					method="frappe.model.mapper.make_mapped_doc",
					args={"method": "frappe.utils.now", "source_name": "x"},
				)

	def test_ignore_permissions_flag_restored(self):
		for fail, prior in ((False, None), (True, None), (False, False), (True, 0)):
			frappe.flags.ignore_permissions = prior
			try:
				if fail:
					with self.assertRaises(ToolError):
						_call(
							"run_action", method=f"{FIXTURES}.set_ignore_permissions_flag", args={"fail": 1}
						)
				else:
					_call("run_action", method=f"{FIXTURES}.set_ignore_permissions_flag")
				self.assertEqual(frappe.flags.ignore_permissions, prior, msg=(fail, prior))
			finally:
				frappe.flags.ignore_permissions = None

	def test_default_settings_refuse_frappe_mcp_methods(self):
		self._settings(blocked_methods="\n".join(DEFAULT_BLOCKED_METHODS))
		for method in ("frappe_mcp.api.mcp", f"{FIXTURES}.echo"):
			with self.assertRaisesRegex(ToolError, "not an allowed action", msg=method):
				_call("run_action", method=method)

	# ------------------------------------------------------------ final review exploits

	def _unblock(self, *methods):
		lines = (frappe.get_doc("MCP Settings").blocked_methods or "").splitlines()
		self._settings(blocked_methods="\n".join(m for m in lines if m not in methods))

	def test_tree_method_dispatcher_refused(self):
		args = {
			"doctype": "ToDo",
			"label": "x",
			"parent": '["name", "owner"]',
			"tree_method": "frappe.client.get_list",
		}
		with self.assertRaisesRegex(ToolError, "not an allowed action"):
			_call("run_action", method="frappe.desk.treeview.get_all_nodes", args=args)
		# with get_all_nodes unblocked, tree_method itself is checked like method / query
		self._unblock("frappe.desk.treeview.get_all_nodes")
		with self.assertRaisesRegex(ToolError, "not an allowed action"):
			_call("run_action", method="frappe.desk.treeview.get_all_nodes", args=args)

	def test_map_docs_refused_make_mapped_doc_kept(self):
		with self.assertRaisesRegex(ToolError, "not an allowed action"):
			_call(
				"run_action",
				method="frappe.model.mapper.map_docs",
				args={"method": f"{FIXTURES}.make_mapped", "source_names": '["SRC-1"]', "target_doc": None},
			)
		res = _call(
			"run_action",
			method="frappe.model.mapper.make_mapped_doc",
			args={"method": f"{FIXTURES}.make_mapped", "source_name": "SRC-1"},
		)
		self.assertEqual(res["result"]["doctype"], "ToDo")

	def test_number_card_on_blocked_doctype_refused(self):
		method = "frappe.desk.doctype.number_card.number_card.get_result"
		card = {"document_type": "Error Log", "function": "Count", "filters_json": "[]"}
		for doc in (json.dumps(card), card):
			with self.assertRaisesRegex(ToolError, "not an allowed action|not available"):
				_call("run_action", method=method, args={"doc": doc, "filters": "[]"})
		# without the method block, the nested argument scan still refuses it
		self._unblock("frappe.desk.doctype.number_card.*")
		for doc in (json.dumps(card), card):
			with self.assertRaisesRegex(ToolError, "not available to the assistant"):
				_call("run_action", method=method, args={"doc": doc, "filters": "[]"})

	def test_nested_json_doc_with_blocked_doctype_refused(self):
		doc = json.dumps({"doctype": "User", "name": "Administrator", "items": []})
		with self.assertRaisesRegex(ToolError, "not available to the assistant"):
			_call("run_action", method="frappe.model.workflow.get_transitions", args={"doc": doc})
		nested = json.dumps({"doctype": "ToDo", "rows": [{"reference_type": "Error Log"}]})
		with self.assertRaisesRegex(ToolError, "not available to the assistant"):
			_call("run_action", method="frappe.model.workflow.get_transitions", args={"doc": nested})

	def test_controller_functions_of_protected_doctypes_refused(self):
		for method in (
			"frappe.custom.doctype.custom_field.custom_field.rename_fieldname",
			"frappe.desk.doctype.workspace.workspace.save_page",
			"frappe.desk.doctype.system_console.system_console.execute_code",
			"frappe.core.doctype.communication.email.make",
		):
			with self.assertRaisesRegex(ToolError, "not an allowed action", msg=method):
				_call("run_action", method=method, args={})

	def test_wrong_arguments_refused_before_running(self):
		with self.assertRaisesRegex(
			ToolError, r"Wrong arguments for .*needs_value: expected \(value, other=None\)"
		):
			_call("run_action", method=f"{FIXTURES}.needs_value", args={"other": 1})
		res = _call("run_action", method=f"{FIXTURES}.needs_value", args={"value": 1})
		self.assertEqual(res["result"], {"value": 1, "other": None})

	def test_wrong_arguments_document_method(self):
		from unittest.mock import patch

		from frappe.email.doctype.email_group.email_group import EmailGroup

		group = self._email_group()

		@frappe.whitelist()
		def preview_welcome_url(self, email):
			return email

		# a document method with a required argument, called without it
		with patch.object(EmailGroup, "preview_welcome_url", preview_welcome_url):
			with self.assertRaisesRegex(
				ToolError, r"Wrong arguments for preview_welcome_url: expected \(email\)"
			):
				_call("run_action", doctype="Email Group", name=group.name, doc_method="preview_welcome_url")
			res = _call(
				"run_action",
				doctype="Email Group",
				name=group.name,
				doc_method="preview_welcome_url",
				args={"email": "a@example.com"},
			)
		self.assertEqual(res["result"], "a@example.com")

	def test_result_size_capped(self):
		with self.assertRaisesRegex(ToolError, r"Result too large \(\d+ KB\); narrow the request"):
			_call("run_action", method=f"{FIXTURES}.big", args={"size": 300 * 1024})
		self.assertEqual(
			len(_call("run_action", method=f"{FIXTURES}.big", args={"size": 1000})["result"]), 1000
		)

	def test_get_document_result_size_capped(self):
		todo = frappe.get_doc({"doctype": "ToDo", "description": "y" * (300 * 1024)}).insert()
		# search_link in other tests would return it too
		self.addCleanup(frappe.delete_doc, "ToDo", todo.name, force=True)
		with self.assertRaisesRegex(ToolError, r"Result too large \(\d+ KB\)"):
			_call("get_document", doctype="ToDo", name=todo.name)

	def test_fixtures_refuse_outside_tests(self):
		from frappe_mcp.tests import fixtures_actions

		frappe.flags.in_test = False
		try:
			with self.assertRaises(frappe.PermissionError):
				fixtures_actions.echo(1)
		finally:
			frappe.flags.in_test = True


ACTION_ROLE = "_MCP Action Creator"
ACTION_USER = "mcp_action_creator@example.com"
SECRET_CATEGORY = "Action Secret Category"
OPEN_CATEGORY = "Action Open Category"
CHILD_DT = "MCP Action Item"


def _drop_save_doctypes():
	from frappe_mcp.tests.fixtures_actions import CATEGORY_DT, PARENT_DT

	for dt in (PARENT_DT, CHILD_DT, CATEGORY_DT):
		if frappe.db.exists("DocType", dt):
			frappe.delete_doc("DocType", dt, force=True)
		frappe.db.sql_ddl(f"drop table if exists `tab{dt}`")


class TestActionSave(FrappeTestCase):
	"""R1 save path: mapper flags must not weaken the insert; drafts only."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		from frappe_mcp.tests.fixtures_actions import CATEGORY_DT, PARENT_DT

		frappe.set_user("Administrator")
		if not frappe.db.exists("Role", ACTION_ROLE):
			frappe.get_doc({"doctype": "Role", "role_name": ACTION_ROLE, "desk_access": 1}).insert()
		_drop_save_doctypes()
		perms = {"write": 1, "create": 1, "delete": 1}
		frappe.get_doc(
			{
				"doctype": "DocType",
				"name": CATEGORY_DT,
				"module": "Frappe Mcp",
				"custom": 1,
				"autoname": "field:category_name",
				"fields": [{"fieldname": "category_name", "label": "Name", "fieldtype": "Data", "unique": 1}],
				"permissions": [
					{"role": "System Manager", "read": 1, **perms},
					{"role": ACTION_ROLE, "read": 1, "write": 0, "create": 0, "delete": 0},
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
				"fields": [{"fieldname": "row_value", "label": "Row Value", "fieldtype": "Data"}],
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
					{"fieldname": "subject", "label": "Subject", "fieldtype": "Data", "reqd": 1},
					{
						"fieldname": "category",
						"label": "Category",
						"fieldtype": "Link",
						"options": CATEGORY_DT,
					},
					{"fieldname": "items", "label": "Items", "fieldtype": "Table", "options": CHILD_DT},
					{"fieldname": "secret", "label": "Secret", "fieldtype": "Password"},
				],
				"permissions": [
					{"role": "System Manager", "read": 1, **perms, "submit": 1, "cancel": 1},
					{"role": ACTION_ROLE, "read": 1, **perms},
				],
			}
		).insert()
		if not frappe.db.exists("User", ACTION_USER):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": ACTION_USER,
					"first_name": "MCP Action",
					"send_welcome_email": 0,
					"user_type": "System User",
				}
			).insert()
		frappe.get_doc("User", ACTION_USER).add_roles(ACTION_ROLE)
		for category in (SECRET_CATEGORY, OPEN_CATEGORY):
			frappe.get_doc({"doctype": CATEGORY_DT, "category_name": category}).insert(
				ignore_if_duplicate=True
			)
		frappe.db.delete("User Permission", {"user": ACTION_USER})
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": ACTION_USER,
				"allow": CATEGORY_DT,
				"for_value": OPEN_CATEGORY,
			}
		).insert()
		cls.secret_doc = frappe.get_doc(
			{"doctype": PARENT_DT, "subject": "secret", "category": SECRET_CATEGORY}
		)
		cls.secret_doc.insert()
		frappe.clear_cache(user=ACTION_USER)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.db.delete("User Permission", {"user": ACTION_USER})
		_drop_save_doctypes()
		frappe.clear_cache(user=ACTION_USER)
		frappe.db.commit()
		super().tearDownClass()

	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.set_user, "Administrator")
		settings = frappe.get_doc("MCP Settings")
		orig = (settings.allow_write, settings.blocked_methods, settings.allow_run_action)
		self.addCleanup(
			self._settings, allow_write=orig[0], blocked_methods=orig[1], allow_run_action=orig[2]
		)
		methods = [m for m in DEFAULT_BLOCKED_METHODS if m != "frappe_mcp.*"]
		self._settings(allow_write=1, blocked_methods="\n".join(methods), allow_run_action=1)

	def _settings(self, **values):
		frappe.set_user("Administrator")
		doc = frappe.get_doc("MCP Settings")
		doc.update(values)
		doc.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

	def _save(self, **args):
		return _call("run_action", method=f"{FIXTURES}.make_flagged_parent", args=args, save=True)

	def _count(self, **filters):
		from frappe_mcp.tests.fixtures_actions import PARENT_DT

		return frappe.db.count(PARENT_DT, filters)

	def test_mapper_ignore_permissions_flag_not_honoured(self):
		frappe.set_user(ACTION_USER)
		# the user may create with the permitted value...
		res = self._save(category=OPEN_CATEGORY, subject="_mcp open")["result"]
		self.assertEqual(res["docstatus"], 0)
		# ...but the mapper's ignore_permissions flag must not let a restricted value through
		with self.assertRaisesRegex(ToolError, "[Pp]ermission"):
			self._save(category=SECRET_CATEGORY, subject="_mcp flagged")
		frappe.set_user("Administrator")
		self.assertEqual(self._count(subject="_mcp flagged"), 0)

	def test_mapper_ignore_mandatory_and_links_flags_not_honoured(self):
		with self.assertRaisesRegex(ToolError, "[Ss]ubject"):
			self._save(subject=None)
		with self.assertRaisesRegex(ToolError, "[Cc]ould not find|[Ll]ink"):
			self._save(category="No Such Category", subject="_mcp bad link")
		self.assertEqual(self._count(subject="_mcp bad link"), 0)

	def test_save_refuses_non_draft(self):
		with self.assertRaisesRegex(ToolError, "draft"):
			self._save(subject="_mcp submitted", docstatus=1)
		with self.assertRaisesRegex(ToolError, "draft"):
			self._save(subject="_mcp child submitted", child_docstatus=1)
		self.assertEqual(self._count(subject=["like", "_mcp%submitted"]), 0)

	def test_save_logs_values_without_password(self):
		with self.assertRaisesRegex(ToolError, "not available"):
			_call(
				"run_action",
				method=f"{FIXTURES}.make_flagged_parent",
				args={"subject": "_mcp pw"},
				save=True,
				values={"secret": "hunter2"},
			)
		rows = frappe.get_all(
			"MCP Request Log",
			filters={"tool": "run_action", "action_method": f"{FIXTURES}.make_flagged_parent"},
			fields=["arguments"],
			order_by="creation desc",
			limit=1,
		)
		self.assertNotIn("hunter2", rows[0].arguments)

	def test_document_form_read_refused_by_user_permission(self):
		frappe.set_user(ACTION_USER)
		with self.assertRaisesRegex(ToolError, "[Pp]ermission"):
			_call(
				"run_action",
				doctype=self.secret_doc.doctype,
				name=self.secret_doc.name,
				doc_method="anything",
			)
		log = frappe.get_all(
			"MCP Request Log",
			filters={"tool": "run_action", "reference_name": self.secret_doc.name},
			fields=["status"],
			order_by="creation desc",
			limit=1,
		)
		self.assertEqual(log[0].status, "Error")


class TestGetDocumentReferences(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")

	def test_get_document_refuses_child_row_referencing_blocked_doctype(self):
		contact = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": "_mcp ref contact",
				"links": [{"link_doctype": "User", "link_name": "Administrator"}],
			}
		).insert()
		with self.assertRaisesRegex(ToolError, "not available"):
			_call("get_document", doctype="Contact", name=contact.name)

		ok = frappe.get_doc({"doctype": "Contact", "first_name": "_mcp ref contact ok"}).insert()
		self.assertEqual(_call("get_document", doctype="Contact", name=ok.name)["name"], ok.name)
