import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import playbooks
from frappe_mcp.guards import ToolError
from frappe_mcp.install import ensure_defaults
from frappe_mcp.playbook_defaults import DEFAULT_PLAYBOOKS
from frappe_mcp.tests.test_api import _json, _rpc
from frappe_mcp.tools import call_tool

PB = "mcp_test_playbook"
GATED = "mcp_test_gated"
ROLE = "_MCP Playbook Role"


def _playbook(name, **kw):
	if frappe.db.exists("MCP Playbook", name):
		frappe.delete_doc("MCP Playbook", name, force=True)
	doc = frappe.get_doc(
		{
			"doctype": "MCP Playbook",
			"playbook_name": name,
			"title": "Test Playbook",
			"department": "Accounts",
			"description": "A playbook for tests",
			"arguments": [
				{"argument_name": "company", "description": "Company"},
				{"argument_name": "customer", "description": "Customer", "required": 1},
			],
			"instructions": "Customer {{ customer }} at {{company}}; keep {{ undeclared }} as is.",
			**kw,
		}
	)
	return doc.insert()


class TestPlaybooks(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		if not frappe.db.exists("Role", ROLE):
			frappe.get_doc({"doctype": "Role", "role_name": ROLE, "desk_access": 1}).insert()
		_playbook(PB)
		_playbook(GATED, roles=[{"role": ROLE}])
		self.addCleanup(frappe.db.rollback)
		self.addCleanup(frappe.set_user, "Administrator")

	def test_defaults_seeded_once(self):
		names = {p["playbook_name"] for p in DEFAULT_PLAYBOOKS}
		self.assertTrue(names <= set(frappe.get_all("MCP Playbook", pluck="name")))
		frappe.delete_doc("MCP Playbook", "po_chase", force=True)
		ensure_defaults()
		self.assertFalse(frappe.db.exists("MCP Playbook", "po_chase"))

	def test_render_fills_arguments(self):
		text = call_tool("get_playbook", {"name": PB, "arguments": {"customer": "ACME"}})["instructions"]
		self.assertEqual(text, "Customer ACME at not specified; keep {{ undeclared }} as is.")

	def test_render_errors(self):
		for args, message in (
			({}, "Missing required"),
			({"customer": "A", "other": "x"}, "Unknown argument"),
			({"customer": {"a": 1}}, "must be a string"),
			({"customer": "x" * 501}, "too long"),
		):
			with self.assertRaisesRegex(ToolError, message):
				call_tool("get_playbook", {"name": PB, "arguments": args})

	def test_role_gate_and_disabled(self):
		user = "mcp_playbook_user@example.com"
		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{"doctype": "User", "email": user, "first_name": "PB", "send_welcome_email": 0}
			).insert()
		frappe.db.set_value("MCP Playbook", PB, "enabled", 0)
		frappe.set_user(user)
		names = {p["name"] for p in call_tool("list_playbooks", {})["playbooks"]}
		self.assertNotIn(GATED, names)
		self.assertNotIn(PB, names)
		with self.assertRaisesRegex(ToolError, "Unknown playbook"):
			call_tool("get_playbook", {"name": GATED, "arguments": {"customer": "A"}})

		frappe.set_user("Administrator")
		frappe.get_doc("User", user).add_roles(ROLE)
		frappe.set_user(user)
		self.assertIn(GATED, {p["name"] for p in call_tool("list_playbooks", {})["playbooks"]})

	def test_required_doctype_hides_playbook(self):
		frappe.db.set_value("MCP Playbook", PB, "required_doctype", "_No Such DocType")
		frappe.clear_document_cache("MCP Playbook", PB)
		self.assertNotIn(PB, {p.name for p in playbooks.available_playbooks()})

	def test_department_filter(self):
		rows = call_tool("list_playbooks", {"department": "Accounts"})["playbooks"]
		self.assertTrue(rows)
		self.assertEqual({r["department"] for r in rows}, {"Accounts"})

	def test_name_validation(self):
		with self.assertRaises(frappe.ValidationError):
			_playbook("Bad Name")
		with self.assertRaises(frappe.ValidationError):
			_playbook("mcp_dup_args", arguments=[{"argument_name": "a"}, {"argument_name": "a"}])


class TestPromptsEndpoint(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		_playbook(PB)
		self.addCleanup(frappe.db.rollback)

	def test_initialize_advertises_prompts(self):
		caps = _json(_rpc("initialize"))["result"]["capabilities"]
		self.assertEqual(caps["prompts"], {"listChanged": False})

	def test_prompts_list(self):
		prompts = {p["name"]: p for p in _json(_rpc("prompts/list"))["result"]["prompts"]}
		self.assertEqual(prompts[PB]["title"], "Test Playbook")
		self.assertEqual(
			prompts[PB]["arguments"],
			[
				{"name": "company", "description": "Company", "required": False},
				{"name": "customer", "description": "Customer", "required": True},
			],
		)

	def test_prompts_get(self):
		result = _json(_rpc("prompts/get", {"name": PB, "arguments": {"customer": "ACME"}}))["result"]
		self.assertEqual(result["description"], "A playbook for tests")
		self.assertEqual(result["messages"][0]["role"], "user")
		self.assertTrue(result["messages"][0]["content"]["text"].startswith("Customer ACME"))

	def test_prompts_get_errors_are_invalid_params(self):
		for params in ({"name": "_nope"}, {"name": PB}):
			self.assertEqual(_json(_rpc("prompts/get", params))["error"]["code"], -32602, params)
