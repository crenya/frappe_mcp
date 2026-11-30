import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.actions import _conversions
from frappe_mcp.guards import ToolError
from frappe_mcp.tools import available_tools, call_tool


def _ensure_role(role="Blogger"):
	"""Blogger came with Frappe's blog module up to v15; v16 moved blogging out of core."""
	if not frappe.db.exists("Role", role):
		frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert(
			ignore_permissions=True
		)


class TestSafeActions(FrappeTestCase):
	"""make_document, press_button and the role permission tools replace run_action for the usual
	needs; run_action itself is offered only when MCP Settings switches it on."""

	def setUp(self):
		frappe.set_user("Administrator")
		_ensure_role()
		s = frappe.get_doc("MCP Settings")
		self._orig = (
			s.allow_write,
			s.write_mode,
			s.allow_run_action,
			[r.role for r in s.admin_roles],
			[r.role for r in s.write_allowed_roles],
		)
		self.addCleanup(self._restore)
		self._settings(allow_write=1, write_mode="Full", write_allowed_roles=[])

	def _restore(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		allow_write, mode, run_action, admin, write_roles = self._orig
		self._settings(
			allow_write=allow_write,
			write_mode=mode,
			allow_run_action=run_action,
			admin_roles=admin,
			write_allowed_roles=write_roles,
		)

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

	def test_run_action_only_when_switched_on(self):
		self._settings(allow_run_action=0)
		self.assertNotIn("run_action", available_tools())
		with self.assertRaisesRegex(ToolError, "Unknown tool"):
			call_tool("run_action", {"method": "frappe.ping"})
		for name in ("make_document", "press_button", "get_role_permissions", "set_role_permission"):
			self.assertIn(name, available_tools())
		self._settings(allow_run_action=1)
		self.assertIn("run_action", available_tools())

	def test_press_button_runs_a_document_method_and_refuses_others(self):
		r = call_tool(
			"press_button",
			{
				"doctype": "Document Naming Settings",
				"name": "Document Naming Settings",
				"button": "get_transactions_and_prefixes",
			},
		)
		self.assertIn("transactions", r["result"])
		with self.assertRaisesRegex(ToolError, "not an allowed action"):
			call_tool(
				"press_button",
				{"doctype": "Document Naming Settings", "name": "Document Naming Settings", "button": "save"},
			)
		log = frappe.get_all(
			"MCP Request Log", {"tool": "press_button"}, pluck="status", order_by="creation desc", limit=2
		)
		self.assertEqual(sorted(log), ["Error", "Success"])

	def test_conversions_and_refusals(self):
		if not frappe.db.exists("DocType", "Purchase Order"):
			self.skipTest("needs ERPNext")
		po = _conversions(frappe.get_meta("Purchase Order"))
		self.assertIn("Purchase Invoice", po)
		self.assertIn("Payment Entry", po)
		self.assertNotIn("Payment Entry", _conversions(frappe.get_meta("Quotation")))
		self.assertIn("Request for Quotation", _conversions(frappe.get_meta("Material Request")))
		name = frappe.db.get_value("Purchase Order", {"docstatus": 1})
		if not name:
			self.skipTest("no submitted Purchase Order on this site")
		with self.assertRaisesRegex(
			ToolError, "cannot be turned into Journal Entry here. It can become: .*Purchase Invoice"
		):
			call_tool(
				"make_document",
				{"from_doctype": "Purchase Order", "from_name": name, "to_doctype": "Journal Entry"},
			)
		with self.assertRaisesRegex(ToolError, "not found"):
			call_tool(
				"make_document",
				{
					"from_doctype": "Purchase Order",
					"from_name": "no-such-po",
					"to_doctype": "Purchase Invoice",
				},
			)

	def test_make_document_saves_a_draft_with_values(self):
		name = frappe.db.exists("DocType", "Purchase Order") and frappe.db.get_value(
			"Purchase Order", {"docstatus": 1, "per_billed": ["<", 100]}
		)
		if not name:
			self.skipTest("needs a submitted, unbilled Purchase Order")
		r = call_tool(
			"make_document",
			{
				"from_doctype": "Purchase Order",
				"from_name": name,
				"to_doctype": "Purchase Invoice",
				"values": {"bill_no": "MCP-T-1"},
			},
		)
		made = r["result"]
		self.assertEqual((made["doctype"], made["docstatus"]), ("Purchase Invoice", 0))
		self.assertEqual(frappe.db.get_value("Purchase Invoice", made["name"], "bill_no"), "MCP-T-1")
		self.assertTrue(
			frappe.get_all("MCP Request Log", {"tool": "make_document", "status": "Success"}, limit=1)
		)

	def test_make_document_obeys_write_settings(self):
		self._settings(allow_write=0)
		with self.assertRaisesRegex(ToolError, "Write access is disabled"):
			call_tool("make_document", {"from_doctype": "ToDo", "from_name": "x", "to_doctype": "Note"})

	def test_role_permission_tools_need_administration_roles(self):
		user = "mcp_safe_actions@example.com"
		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{"doctype": "User", "email": user, "first_name": "Safe", "send_welcome_email": 0}
			).insert(ignore_permissions=True)
		frappe.get_doc("User", user).add_roles("System Manager")
		self._settings(admin_roles=[])
		frappe.set_user(user)
		with self.assertRaisesRegex(ToolError, "not an allowed action"):
			call_tool("get_role_permissions", {"doctype": "ToDo"})
		frappe.set_user("Administrator")
		self._settings(admin_roles=["System Manager"])
		frappe.set_user(user)
		perms = call_tool("get_role_permissions", {"doctype": "ToDo"})["permissions"]
		self.assertTrue(any(p.get("role") for p in perms))
		with self.assertRaisesRegex(ToolError, "update needs right"):
			call_tool("set_role_permission", {"action": "update", "doctype": "ToDo", "role": "Blogger"})
