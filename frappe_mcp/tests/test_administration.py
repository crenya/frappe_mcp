import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

ADMIN = "mcp_admin_test@example.com"
OTHER = "mcp_admin_other@example.com"
PM = "frappe.core.page.permission_manager.permission_manager."


def _user(email, roles):
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": email.split("@")[0], "send_welcome_email": 0}
		).insert(ignore_permissions=True)
	user = frappe.get_doc("User", email)
	user.add_roles(*roles)
	return user


def _ensure_role(role="Blogger"):
	"""Blogger came with Frappe's blog module up to v15; v16 moved blogging out of core."""
	if not frappe.db.exists("Role", role):
		frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert(
			ignore_permissions=True
		)


class TestAdministration(FrappeTestCase):
	"""MCP Settings > Administration Roles lifts the default blocks on users, customisation and settings."""

	def setUp(self):
		frappe.set_user("Administrator")
		_ensure_role()
		settings = frappe.get_doc("MCP Settings")
		self._orig = (
			settings.allow_write,
			settings.write_mode,
			[r.role for r in settings.admin_roles],
			[r.role for r in settings.write_allowed_roles],
		)
		self.addCleanup(self._restore)
		_user(ADMIN, ["System Manager", "Script Manager"])
		_user(OTHER, ["Blogger"])
		self._settings(allow_write=1, write_mode="Full", admin_roles=[], write_allowed_roles=[])

	def _restore(self):
		frappe.set_user("Administrator")
		self._settings(
			allow_write=self._orig[0],
			write_mode=self._orig[1],
			admin_roles=self._orig[2],
			write_allowed_roles=self._orig[3],
		)
		for name in frappe.get_all(
			"Custom Field", {"fieldname": ["like", "%mcp_admin_test_field"]}, pluck="name"
		):
			frappe.delete_doc("Custom Field", name, force=True, ignore_permissions=True)
		frappe.db.commit()

	def _settings(self, **values):
		doc = frappe.get_doc("MCP Settings")
		for key, value in values.items():
			if key in ("admin_roles", "write_allowed_roles"):
				doc.set(key, [{"role": r} for r in value])
			else:
				doc.set(key, value)
		doc.save()
		frappe.db.commit()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

	def _custom_field(self):
		return call_tool(
			"create_document",
			{
				"doctype": "Custom Field",
				"values": {
					"dt": "ToDo",
					"label": "MCP Admin Test Field",
					"fieldtype": "Data",
				},
			},
		)

	def test_blocked_without_administration_roles(self):
		frappe.set_user(ADMIN)
		self.assertNotIn(
			"User Permission", call_tool("describe_app", {"app": "frappe", "module": "Desk"})["guide"]
		)
		with self.assertRaisesRegex(ToolError, "not available"):
			call_tool("search_documents", {"doctype": "User", "limit": 1})
		with self.assertRaisesRegex(ToolError, "cannot be changed"):
			self._custom_field()
		with self.assertRaisesRegex(ToolError, "not an allowed action"):
			call_tool(
				"set_role_permission", {"action": "add", "doctype": "ToDo", "role": "Blogger", "permlevel": 0}
			)

	def test_administration_roles_open_users_customisation_and_permissions(self):
		self._settings(admin_roles=["System Manager"])
		frappe.set_user(ADMIN)
		users = call_tool(
			"search_documents", {"doctype": "User", "filters": {"name": OTHER}, "fields": ["name", "enabled"]}
		)
		self.assertEqual(users["rows"][0]["name"], OTHER)
		created = self._custom_field()
		self.assertEqual(created["doctype"], "Custom Field")
		call_tool("update_document", {"doctype": "User", "name": OTHER, "values": {"first_name": "Renamed"}})
		self.assertEqual(frappe.db.get_value("User", OTHER, "first_name"), "Renamed")
		perms = call_tool("get_role_permissions", {"doctype": "ToDo"})
		self.assertTrue(perms)
		self.assertIn(
			"User Permission", call_tool("describe_app", {"app": "frappe", "module": "Desk"})["guide"]
		)

	def test_set_role_permission_reports_the_rule(self):
		# the Role Permissions Manager answers null, so the tool reports the rule as it now stands
		self._settings(admin_roles=["System Manager"])
		self.addCleanup(frappe.permissions.reset_perms, "Note")
		frappe.set_user(ADMIN)
		args = {"doctype": "Note", "role": "Blogger", "permlevel": 0}
		added = call_tool("set_role_permission", {"action": "add", **args})
		self.assertEqual(added["rule"]["role"], "Blogger")
		on = call_tool("set_role_permission", {"action": "update", "right": "read", "value": 1, **args})
		self.assertEqual(on["rule"]["read"], 1)
		off = call_tool("set_role_permission", {"action": "update", "right": "read", "value": 0, **args})
		self.assertEqual(off["rule"]["read"], 0)
		self.assertIsNone(call_tool("set_role_permission", {"action": "remove", **args})["rule"])

	def test_never_secrets_protected_users_or_own_roles(self):
		self._settings(admin_roles=["System Manager"])
		frappe.set_user(ADMIN)
		res = call_tool("search_documents", {"doctype": "User", "fields": ["name", "api_key"], "limit": 3})
		self.assertIn("api_key", res["skipped_fields"])
		self.assertTrue(all("api_key" not in row for row in res["rows"]))
		doc = call_tool("get_document", {"doctype": "User", "name": OTHER})
		self.assertNotIn("api_key", doc)
		with self.assertRaisesRegex(ToolError, "cannot be changed"):
			call_tool(
				"update_document", {"doctype": "User", "name": "Administrator", "values": {"first_name": "x"}}
			)
		with self.assertRaisesRegex(ToolError, "Your own roles"):
			call_tool(
				"update_document",
				{"doctype": "User", "name": ADMIN, "values": {"roles": [{"role": "Blogger"}]}},
			)
		with self.assertRaisesRegex(ToolError, "Role Permissions Manager"):
			call_tool(
				"create_document",
				{"doctype": "Custom DocPerm", "values": {"parent": "ToDo", "role": "Blogger", "read": 1}},
			)
		with self.assertRaisesRegex(ToolError, "not available"):
			call_tool("search_documents", {"doctype": "OAuth Bearer Token", "limit": 1})
		with self.assertRaisesRegex(ToolError, "not available|cannot be changed"):
			call_tool(
				"update_document",
				{"doctype": "MCP Settings", "name": "MCP Settings", "values": {"max_rows": 5}},
			)

	def test_drafts_only_and_disabled_server_scripts(self):
		self._settings(admin_roles=["System Manager"], write_mode="Drafts Only")
		frappe.set_user(ADMIN)
		with self.assertRaisesRegex(ToolError, "drafts only"):
			self._custom_field()
		with self.assertRaisesRegex(ToolError, "not an allowed action"):
			call_tool(
				"set_role_permission", {"action": "add", "doctype": "ToDo", "role": "Blogger", "permlevel": 0}
			)
		if not frappe.conf.get("server_script_enabled"):
			frappe.set_user("Administrator")
			self._settings(write_mode="Full")
			frappe.set_user(ADMIN)
			with self.assertRaisesRegex(ToolError, "Server scripts are disabled"):
				call_tool(
					"create_document",
					{
						"doctype": "Server Script",
						"values": {
							"name": "mcp test",
							"script_type": "API",
							"api_method": "mcp_t",
							"script": "pass",
						},
					},
				)
