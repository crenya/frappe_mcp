import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.guards import ToolError, validate_fields, validate_filters
from frappe_mcp.people_tools import find_users
from frappe_mcp.tools import call_tool

USER = "mcp-arun@example.com"


class TestFieldHelp(FrappeTestCase):
	def test_unknown_field_names_the_closest_real_ones(self):
		with self.assertRaisesRegex(
			ToolError, r"Unknown field descripton in ToDo\. Did you mean: description\?"
		):
			validate_fields("ToDo", ["descripton"])

	def test_unknown_field_matches_labels(self):
		# ToDo's "allocated_to" is labelled "Allocated To"; the model often asks for "assigned_to"
		with self.assertRaises(ToolError) as e:
			validate_filters("ToDo", [["allocated to", "=", "x"]])
		self.assertIn("Invalid field name", str(e.exception))  # spaces are not field names
		with self.assertRaises(ToolError) as e:
			validate_fields("ToDo", ["allocated"])
		self.assertIn("allocated_to", str(e.exception))
		self.assertIn("describe_doctype", str(e.exception))

	def test_assign_can_be_read_and_filtered(self):
		validate_fields("ToDo", ["name", "_assign"])
		validate_filters("ToDo", [["_assign", "like", "%admin%"]])
		result = call_tool(
			"search_documents",
			{"doctype": "ToDo", "fields": ["name", "_assign"], "filters": [["_assign", "is", "set"]]},
		)
		self.assertIsInstance(result, dict)

	def test_blocked_wording_is_neutral(self):
		with self.assertRaisesRegex(ToolError, "not available to the assistant"):
			call_tool("search_documents", {"doctype": "User"})


class TestFindUsers(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("User", USER):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": USER,
					"first_name": "Arun",
					"last_name": "PS",
					"send_welcome_email": 0,
					# a desk role makes a System User; without one Frappe saves a Website User
					"roles": [{"role": "Desk User" if frappe.db.exists("Role", "Desk User") else "Blogger"}],
				}
			).insert(ignore_permissions=True)

	def test_finds_by_name_and_returns_only_id_and_name(self):
		users = find_users(query="arun p")["users"]
		self.assertIn({"user": USER, "full_name": "Arun PS"}, users)
		self.assertTrue(all(set(u) == {"user", "full_name"} for u in users))

	def test_disabled_and_short_queries(self):
		frappe.db.set_value("User", USER, "enabled", 0)
		self.assertNotIn(USER, [u["user"] for u in find_users(query="Arun")["users"]])
		frappe.db.set_value("User", USER, "enabled", 1)
		with self.assertRaises(ToolError):
			find_users(query="a")

	def test_through_call_tool(self):
		self.assertIn("users", call_tool("find_users", {"query": "Arun"}))


class TestSkippedFields(FrappeTestCase):
	def test_unknown_display_fields_are_skipped_and_explained(self):
		result = call_tool(
			"search_documents", {"doctype": "ToDo", "fields": ["name", "status", "progress"], "limit": 2}
		)
		self.assertIn("progress", result["skipped_fields"])
		self.assertIn("Unknown field progress in ToDo", result["skipped_fields"]["progress"])
		for row in result["rows"]:
			self.assertEqual(set(row), {"name", "status"})

	def test_only_unknown_fields_fall_back_to_defaults(self):
		result = call_tool("search_documents", {"doctype": "ToDo", "fields": ["progress"], "limit": 1})
		self.assertIn("progress", result["skipped_fields"])

	def test_filters_stay_strict(self):
		with self.assertRaisesRegex(ToolError, "Unknown field progress"):
			call_tool("search_documents", {"doctype": "ToDo", "filters": [["progress", ">", 50]]})

	def test_malformed_names_still_fail(self):
		with self.assertRaises(ToolError):
			call_tool("search_documents", {"doctype": "ToDo", "fields": ["sum(x)"]})
