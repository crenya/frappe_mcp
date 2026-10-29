import json

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import audit
from frappe_mcp.guards import (
	ToolError,
	check_action_args,
	check_method,
	check_write_access,
	is_method_blocked,
	resolve_method,
)
from frappe_mcp.install import ensure_defaults
from frappe_mcp.settings import DEFAULT_BLOCKED_METHODS


def _settings():
	return frappe.get_doc("MCP Settings")


class TestWriteGuards(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.set_user, "Administrator")

	def _configure(self, allow=1, roles=()):
		doc = _settings()
		doc.allow_write = allow
		doc.set("write_allowed_roles", [])
		for r in roles:
			doc.append("write_allowed_roles", {"role": r})
		doc.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

	def _save(self, doc):
		doc.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

	def test_write_disabled_by_default(self):
		self.assertEqual(frappe.get_meta("MCP Settings").get_field("allow_write").default, "0")
		self._configure(allow=0)
		with self.assertRaisesRegex(ToolError, "Write access is disabled in MCP Settings"):
			check_write_access()

	def test_write_roles(self):
		self._configure(allow=1, roles=["Accounts Manager"])
		email = "mcp-write-guard@example.com"
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{"doctype": "User", "email": email, "first_name": "Guard", "send_welcome_email": 0}
			).insert()
		user = frappe.get_doc("User", email)
		user.remove_roles("Accounts Manager")
		frappe.set_user(email)
		with self.assertRaises(ToolError):
			check_write_access()
		frappe.set_user("Administrator")
		frappe.get_doc("User", email).add_roles("Accounts Manager")
		frappe.set_user(email)
		check_write_access()
		frappe.set_user("Administrator")
		# Administrator bypasses the role list but not the switch
		check_write_access()
		self._configure(allow=0, roles=["Accounts Manager"])
		with self.assertRaises(ToolError):
			check_write_access()

	def test_method_blocked_exact_and_prefix(self):
		ensure_defaults()
		self.assertTrue(is_method_blocked("frappe.client.save"))
		self.assertTrue(is_method_blocked("frappe.desk.reportview.delete_items"))
		self.assertFalse(is_method_blocked("frappe.desk.search.search_link"))
		self.assertFalse(is_method_blocked("frappe.clientele.x"))
		for m in ("frappe.client.save", "frappe.desk.reportview.delete_items"):
			with self.assertRaisesRegex(ToolError, "not an allowed action"):
				check_method(m)

	def test_method_not_whitelisted(self):
		with self.assertRaisesRegex(ToolError, "not an allowed action"):
			check_method("frappe.utils.now")
		with self.assertRaisesRegex(ToolError, "not an allowed action"):
			check_method("no.such.module.fn")

	def test_method_ok(self):
		ensure_defaults()
		self.assertEqual(check_method("frappe.desk.search.search_link"), "frappe.desk.search.search_link")

	def test_method_bad_syntax(self):
		for bad in ("frappe.client.save; drop", "", None, 5, "1abc", "a b"):
			with self.assertRaisesRegex(ToolError, "not an allowed action"):
				check_method(bad)

	def test_blocked_methods_seeded_once(self):
		doc = _settings()
		doc.blocked_methods = ""
		doc.seeded_blocked_methods = ""
		self._save(doc)
		ensure_defaults()
		lines = _settings().blocked_methods.splitlines()
		for m in DEFAULT_BLOCKED_METHODS:
			self.assertIn(m, lines)
		doc = _settings()
		doc.blocked_methods = "\n".join(m for m in lines if m != "frappe.permissions.*")
		self._save(doc)
		ensure_defaults()
		self.assertNotIn("frappe.permissions.*", _settings().blocked_methods.splitlines())

	def test_audit_log_and_comment(self):
		todo = frappe.get_doc({"doctype": "ToDo", "description": "audit test"}).insert()
		audit.log_write(
			"submit_document", "ToDo", todo.name, None, {"name": todo.name}, {"docstatus": 1}, "Success"
		)
		log = frappe.get_all(
			"MCP Request Log",
			filters={"tool": "submit_document", "reference_name": todo.name},
			fields=["status", "reference_doctype"],
		)
		self.assertEqual(len(log), 1)
		self.assertEqual(log[0].status, "Success")
		self.assertEqual(log[0].reference_doctype, "ToDo")
		audit.comment(todo, "Submitted")
		self.assertTrue(
			frappe.db.exists(
				"Comment",
				{
					"reference_doctype": "ToDo",
					"reference_name": todo.name,
					"content": "Submitted via Claude (MCP) by Administrator",
				},
			)
		)

	def test_dispatchers_blocked(self):
		ensure_defaults()
		for m in (
			"frappe.desk.form.save.savedocs",
			"frappe.desk.form.load.getdoc",
			"frappe.handler.upload_file",
			"frappe.desk.reportview.get",
			"frappe.desk.reportview.delete_items",
			"frappe.share.add",
			"frappe.desk.query_report.run",
		):
			self.assertTrue(is_method_blocked(m), m)
			with self.assertRaisesRegex(ToolError, "not an allowed action"):
				check_method(m)

	def test_new_defaults_reach_existing_install(self):
		new = [
			"frappe.desk.form.*",
			"frappe.handler.*",
			"frappe.desk.reportview.*",
			"frappe.share.*",
			"frappe.desk.query_report.*",
		]
		old = [m for m in DEFAULT_BLOCKED_METHODS if m not in new]
		doc = _settings()
		doc.blocked_methods = "\n".join(old)
		doc.seeded_blocked_methods = "\n".join(old)
		self._save(doc)
		ensure_defaults()
		lines = _settings().blocked_methods.splitlines()
		for m in new:
			self.assertIn(m, lines)
		self.assertIn("frappe.desk.reportview.delete_items", lines)

	def test_check_action_args(self):
		ensure_defaults()
		check_action_args({"doctype": "ToDo", "name": "x"})
		check_action_args({"other": "User"})
		for key in ("doctype", "dt", "reference_doctype", "ref_doctype", "parenttype"):
			with self.assertRaisesRegex(ToolError, "not available to the assistant"):
				check_action_args({key: "User"})

	def test_audit_arguments_stay_valid_json(self):
		audit.log_write("create_document", "ToDo", "T-1", None, {"blob": "x" * 5000}, None, "Success")
		row = frappe.get_all(
			"MCP Request Log",
			filters={"reference_name": "T-1"},
			fields=["arguments"],
			order_by="creation desc",
			limit=1,
		)[0]
		parsed = json.loads(row.arguments)
		self.assertTrue(parsed["truncated"])
		self.assertLessEqual(len(row.arguments), 2000)

	def test_message_log_not_leaked(self):
		before = list(frappe.local.message_log)
		with self.assertRaises(ToolError):
			check_method("frappe.utils.now")
		audit.log_write("t", None, None, None, {}, None, "Success")
		self.assertEqual(list(frappe.local.message_log), before)

	def test_audit_failure_logs_error(self):
		orig = audit._insert

		def boom(**kw):
			raise RuntimeError("down")

		audit._insert = boom
		count = frappe.db.count("Error Log", {"method": "frappe_mcp audit failure"})
		try:
			audit.log_write("t", None, None, None, {}, None, "Success")
		finally:
			audit._insert = orig
		self.assertEqual(frappe.db.count("Error Log", {"method": "frappe_mcp audit failure"}), count + 1)

	def test_write_blocked_seeded_once(self):
		doc = _settings()
		doc.set("write_blocked_doctypes", [])
		doc.seeded_write_blocked = ""
		self._save(doc)
		ensure_defaults()
		present = {r.document_type for r in _settings().write_blocked_doctypes}
		self.assertIn("System Settings", present)
		self.assertIn("Custom DocPerm", present)
		self.assertNotIn("System Settings", {r.document_type for r in _settings().blocked_doctypes})
		doc = _settings()
		doc.set(
			"write_blocked_doctypes",
			[r for r in doc.write_blocked_doctypes if r.document_type != "Workspace"],
		)
		self._save(doc)
		ensure_defaults()
		self.assertNotIn("Workspace", {r.document_type for r in _settings().write_blocked_doctypes})

	# ------------------------------------------------------------ final review

	def _restore_settings(self):
		doc = _settings()
		orig = doc.blocked_methods
		self.addCleanup(lambda: self._save(_set(_settings(), blocked_methods=orig)))

	def test_new_method_defaults_blocked(self):
		ensure_defaults()
		for m in (
			"frappe.desk.treeview.get_all_nodes",
			"frappe.model.mapper.map_docs",
			"frappe.desk.doctype.dashboard_chart.dashboard_chart.get",
			"frappe.desk.doctype.number_card.number_card.get_result",
			"frappe.desk.notifications.get_open_count",
			"frappe.desk.doctype.system_console.system_console.execute_code",
			"frappe.recorder.start",
			"frappe.twofactor.reset_otp_secret",
			"frappe.integrations.doctype.ldap_settings.ldap_settings.login",
			"frappe.integrations.doctype.s3_backup_settings.s3_backup_settings.take_backups_s3",
			"frappe.integrations.doctype.dropbox_settings.dropbox_settings.take_backup",
			"frappe.integrations.doctype.google_drive.google_drive.take_backup",
			"frappe.core.doctype.communication.email.make",
			"frappe.email.inbox.create_email_flag_queue",
			"frappe.email.doctype.email_queue.email_queue.send_now",
			"frappe.email.doctype.newsletter.newsletter.confirm_subscription",
			"frappe.email.doctype.auto_email_report.auto_email_report.send_now",
		):
			self.assertTrue(is_method_blocked(m), m)
		for m in (
			"frappe.email.doctype.email_template.email_template.get_email_template",
			"frappe.email.doctype.email_group.email_group.add_subscribers",
			"frappe.email.get_contact_list",
		):
			self.assertFalse(is_method_blocked(m), m)
		self.assertFalse(is_method_blocked("frappe.model.mapper.make_mapped_doc"))
		self.assertFalse(is_method_blocked("frappe.model.workflow.apply_workflow"))

	def test_tree_method_checked(self):
		ensure_defaults()
		with self.assertRaisesRegex(ToolError, "not an allowed action"):
			check_action_args({"tree_method": "frappe.client.get_list"})

	def test_check_action_args_recursive(self):
		ensure_defaults()
		refused = (
			{"doc": {"document_type": "Error Log"}},
			{"doc": json.dumps({"doctype": "ToDo", "reference_doctype": "User"})},
			{"doc": json.dumps({"rows": [{"link_doctype": "user"}]})},
			{"items": [{"from_doctype": "ToDo", "to_doctype": "Error Log"}]},
			{"doctype": ["ToDo", "User"]},
			{"filters": {"reference_type": {"x": "Access Log"}}},
			{"args": json.dumps({"inner": json.dumps({"dt": "User"})})},
		)
		for args in refused:
			with self.assertRaisesRegex(ToolError, "not available to the assistant", msg=args):
				check_action_args(args)
		check_action_args({"doc": json.dumps({"doctype": "ToDo", "reference_type": "Note"})})
		check_action_args({"doc": "{not json", "other": "[1, 2"})
		check_action_args({"text": "User"})
		deep = {"doctype": "ToDo"}
		for _ in range(15):
			deep = {"nested": deep}
		with self.assertRaisesRegex(ToolError, "nested too deeply"):
			check_action_args(deep)

	def test_controller_module_of_protected_doctype_refused(self):
		# no method blocklist at all: the doctype blocklists alone refuse their controller functions
		self._restore_settings()
		self._save(_set(_settings(), blocked_methods=""))
		for m in (
			"frappe.custom.doctype.custom_field.custom_field.rename_fieldname",
			"frappe.desk.doctype.workspace.workspace.save_page",
			"frappe.core.doctype.user.user.get_roles",
		):
			with self.assertRaisesRegex(ToolError, "not an allowed action", msg=m):
				resolve_method(m)
		self.assertTrue(callable(resolve_method("frappe.desk.search.search_link")))

	def test_json_field_escape_heavy(self):
		for value in ({"blob": '"\\' * 3000}, {"blob": "\n\t" * 3000}, ["\u0001" * 5000]):
			text = audit.json_field(value)
			self.assertLessEqual(len(text), audit.MAX_TEXT)
			self.assertTrue(json.loads(text)["truncated"])
		self.assertEqual(audit.json_field({"a": 1}), '{"a": 1}')

	def test_log_result_not_retruncated(self):
		audit.log_write("create_document", "ToDo", "T-RES", None, {}, {"blob": '"' * 5000}, "Success")
		row = frappe.get_all(
			"MCP Request Log",
			filters={"reference_name": "T-RES"},
			fields=["result"],
			order_by="creation desc",
			limit=1,
		)[0]
		self.assertTrue(json.loads(row.result)["truncated"])

	def test_redact_json_string_values(self):
		out = audit.redact(
			{
				"doc": json.dumps({"name": "x", "api_secret": "hunter2", "rows": [{"password": "hunter3"}]}),
				"plain": "{not json",
				"token": "hunter4",
			}
		)
		text = json.dumps(out)
		for secret in ("hunter2", "hunter3", "hunter4"):
			self.assertNotIn(secret, text)
		self.assertEqual(json.loads(out["doc"])["name"], "x")
		self.assertEqual(out["plain"], "{not json")

	def test_new_write_blocked_defaults(self):
		ensure_defaults()
		present = {r.document_type for r in _settings().write_blocked_doctypes}
		for dt in ("File", "Custom HTML Block", "Page"):
			self.assertIn(dt, present)


def _set(doc, **values):
	doc.update(values)
	return doc
