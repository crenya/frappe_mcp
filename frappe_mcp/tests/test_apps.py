from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import apps
from frappe_mcp.guards import ToolError
from frappe_mcp.tools import available_tools, call_tool

HOOK_PATH = "frappe_mcp.tests.test_apps.declared_tools"


def _echo(*, text):
	return {"echo": text}


def _change(*, value):
	return {"changed": value}


def declared_tools():
	return {
		"demo_echo": {
			"func": _echo,
			"description": "Echo text back.",
			"inputSchema": {
				"type": "object",
				"properties": {"text": {"type": "string"}},
				"required": ["text"],
			},
			"annotations": {"readOnlyHint": True},
		},
		# no annotations: must be treated as a change
		"demo_change": {
			"func": _change,
			"description": "Change something.",
			"inputSchema": {"type": "object", "properties": {"value": {"type": "string"}}},
		},
		"describe_app": {"func": _echo, "description": "Clashes with a built-in tool."},
		"Bad Name": {"func": _echo, "description": "Invalid name."},
		"demo_no_func": {"description": "No function."},
	}


def _fake_hooks(hook=None, default="_KEEP_DEFAULT_LIST", app_name=None):
	if hook == "mcp_tools" and app_name == "erpnext":
		return [HOOK_PATH]
	if hook == "mcp_guide" and app_name == "erpnext":
		return ["Use the demo guide."]
	return frappe_get_hooks(hook, default=default, app_name=app_name)


frappe_get_hooks = frappe.get_hooks


class TestAppMap(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.local.frappe_mcp_app_tools = None
		apps.clear_app_map_cache()

	def tearDown(self):
		frappe.local.frappe_mcp_app_tools = None
		frappe.db.rollback()

	def test_overview_lists_installed_apps(self):
		res = call_tool("describe_app", {})
		names = [a["app"] for a in res["apps"]]
		self.assertEqual(names, frappe.get_installed_apps())
		self.assertTrue(next(a for a in res["apps"] if a["app"] == "frappe")["has_guide"])

	def test_one_app_has_modules_reports_and_guide(self):
		res = call_tool("describe_app", {"app": "frappe", "module": "Desk"})
		self.assertIn("docstatus", res["guide"])
		self.assertEqual([m["module"] for m in res["modules"]], ["Desk"])
		self.assertIn("doctypes", res["parts"])
		full = call_tool("describe_app", {"app": "frappe", "module": "Desk", "part": "doctypes"})
		names = {d["name"] for d in full["modules"][0]["doctypes"]} | set(full["modules"][0].get("empty", []))
		self.assertIn("ToDo", names)
		self.assertNotIn("guide", full)  # a part holds only its own section

	def test_summary_is_compact_and_cached(self):
		res = call_tool("describe_app", {"app": "frappe"})
		self.assertTrue(all(isinstance(e, str) and " -> " in e for e in res["flow"]))
		self.assertTrue(all(set(w) == {"workspace", "cards"} for w in res["workspaces"]))
		self.assertEqual(res["report_count"] >= len(res["reports"]), True)
		with patch.object(apps, "_describe_one") as again:
			self.assertEqual(call_tool("describe_app", {"app": "frappe"}), res)
		again.assert_not_called()
		apps.clear_app_map_cache()
		with self.assertRaisesRegex(ToolError, "part must be one of"):
			call_tool("describe_app", {"app": "frappe", "part": "everything"})

	def test_cache_is_per_user(self):
		self.assertNotEqual(
			apps._cache_key("frappe", None, "summary"),
			(frappe.set_user("Guest"), apps._cache_key("frappe", None, "summary"))[1],
		)

	def test_app_is_explained_from_its_own_definition(self):
		res = call_tool("describe_app", {"app": "frappe_mcp"})
		# the developer's README, the app's description, its settings and what runs by itself
		self.assertIn("frappe_mcp", (res["readme"] or "").lower())
		self.assertTrue(res.get("description"))
		# the connector's own settings stay hidden like every blocked DocType
		self.assertNotIn("MCP Settings", res["settings"])
		full = call_tool("describe_app", {"app": "frappe_mcp", "part": "settings"})
		self.assertNotIn("MCP Settings", [x["settings"] for x in full["settings"]])
		self.assertIn("flow", res)
		self.assertIn("workspaces", res)
		self.assertIsInstance(res["automation"], dict)

	def test_flow_links_the_apps_doctypes(self):
		edges = apps._flow(["ToDo", "User"])
		self.assertIn({"from": "ToDo", "field": "allocated_to", "label": "Allocated To", "to": "User"}, edges)

	def test_dict_hooks_are_read(self):
		with patch.object(
			apps,
			"_hook_values",
			side_effect=lambda hook, app: (
				{("Sales Invoice", "POS Invoice"): {"on_submit": "x"}}
				if hook == "doc_events"
				else ({"daily": ["a", "b"]} if hook == "scheduler_events" else [])
			),
		):
			out = apps._automation("someapp", [])
		self.assertEqual(out["doc_events"], {"Sales Invoice": ["on_submit"], "POS Invoice": ["on_submit"]})
		self.assertEqual(out["scheduled_jobs"], {"daily": 2})

	def test_unknown_app_names_the_installed_ones(self):
		with self.assertRaisesRegex(ToolError, "not installed. Installed: frappe"):
			call_tool("describe_app", {"app": "no_such_app"})
		with self.assertRaisesRegex(ToolError, "not installed"):
			call_tool("list_doctypes", {"app": "no_such_app"})

	def test_list_doctypes_by_app(self):
		frappe_modules = set(frappe.get_all("Module Def", {"app_name": "frappe"}, pluck="name"))
		rows = call_tool("list_doctypes", {"app": "frappe", "search": "todo"})["doctypes"]
		self.assertIn("ToDo", [r["name"] for r in rows])
		self.assertTrue(all(r["module"] in frappe_modules for r in rows))
		self.assertFalse(call_tool("list_doctypes", {"app": "erpnext", "search": "todo"})["doctypes"])


@patch("frappe.get_hooks", side_effect=_fake_hooks)
class TestAppTools(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.local.frappe_mcp_app_tools = None
		apps.clear_app_map_cache()
		self.settings = frappe.get_single("MCP Settings")

	def tearDown(self):
		frappe.local.frappe_mcp_app_tools = None
		frappe.db.rollback()

	def test_valid_tools_are_offered_and_bad_ones_skipped(self, _hooks):
		tools = available_tools()
		self.assertIn("demo_echo", tools)
		self.assertIn("demo_change", tools)
		self.assertNotIn("Bad Name", tools)
		self.assertNotIn("demo_no_func", tools)
		self.assertIsNot(tools["describe_app"]["func"], _echo)  # the built-in kept its name
		self.assertEqual(tools["demo_echo"]["app"], "erpnext")
		self.assertFalse(tools["demo_change"]["annotations"]["readOnlyHint"])

	def test_read_tool_runs(self, _hooks):
		self.assertEqual(call_tool("demo_echo", {"text": "hi"}), {"echo": "hi"})
		with self.assertRaisesRegex(ToolError, "Missing required"):
			call_tool("demo_echo", {})

	def test_write_tool_follows_mcp_settings(self, _hooks):
		self.settings.db_set("allow_write", 0)
		with self.assertRaisesRegex(ToolError, "Write access is disabled"):
			call_tool("demo_change", {"value": "x"})
		self.settings.db_set("allow_write", 1)
		self.settings.db_set("write_mode", "Drafts Only")
		with self.assertRaisesRegex(ToolError, "drafts only"):
			call_tool("demo_change", {"value": "x"})
		self.settings.db_set("write_mode", "Full")
		self.assertEqual(call_tool("demo_change", {"value": "x"}), {"changed": "x"})

	def test_guide_and_tools_show_in_the_app_map(self, _hooks):
		res = call_tool("describe_app", {"app": "erpnext", "module": "Stock"})
		self.assertIn("Use the demo guide.", res["guide"])
		self.assertEqual(res["tools"], ["demo_change", "demo_echo"])


class TestGuideFiles(FrappeTestCase):
	def test_guide_file_must_stay_inside_the_app(self):
		self.assertIsNone(apps._read_guide("frappe_mcp", "../../../../etc/passwd.md"))
		self.assertEqual(apps._read_guide("frappe_mcp", "Inline text"), "Inline text")
