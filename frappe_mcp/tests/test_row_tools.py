from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import api, confirm, row_tools
from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

DT = "MCP Test Student Lead"
ROLE = "_MCP Test Row Reader"
USER = "mcp_row_reader@example.com"


def _drop():
	if frappe.db.exists("DocType", DT):
		frappe.delete_doc("DocType", DT, force=True)
	frappe.db.sql_ddl(f"drop table if exists `tab{DT}`")


class TestSaveRows(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		_drop()
		if not frappe.db.exists("Role", ROLE):
			frappe.get_doc({"doctype": "Role", "role_name": ROLE, "desk_access": 1}).insert()
		frappe.get_doc(
			{
				"doctype": "DocType",
				"name": DT,
				"module": "Frappe Mcp",
				"custom": 1,
				"autoname": "hash",
				"fields": [
					{"fieldname": "student", "label": "Student", "fieldtype": "Data", "reqd": 1},
					{"fieldname": "mobile_no", "label": "Mobile", "fieldtype": "Data", "options": "Phone"},
					{"fieldname": "class", "label": "Class", "fieldtype": "Select", "options": "\n11\n12"},
					{"fieldname": "joined", "label": "Joined", "fieldtype": "Date"},
					{"fieldname": "fee", "label": "Fee", "fieldtype": "Currency"},
					{"fieldname": "country", "label": "Country", "fieldtype": "Link", "options": "Country"},
					{"fieldname": "score", "label": "Score", "fieldtype": "Int", "read_only": 1},
				],
				"permissions": [
					{"role": "System Manager", "read": 1, "write": 1, "create": 1, "delete": 1},
					{"role": ROLE, "read": 1, "write": 0, "create": 0},
				],
			}
		).insert()
		if not frappe.db.exists("User", USER):
			frappe.get_doc(
				{"doctype": "User", "email": USER, "first_name": "Row", "send_welcome_email": 0}
			).insert()
		frappe.get_doc("User", USER).add_roles(ROLE)

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		_drop()
		super().tearDownClass()

	def setUp(self):
		settings = frappe.get_doc("MCP Settings")
		self.saved = (settings.allow_write, settings.write_mode)
		frappe.db.set_single_value("MCP Settings", {"allow_write": 1, "write_mode": "Full"})
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		frappe.db.delete(DT)
		self.a = self._lead("Anu", "+91 98470 12345")
		self.b = self._lead("Binu", "09847054321")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.set_single_value(
			"MCP Settings", {"allow_write": self.saved[0], "write_mode": self.saved[1]}
		)
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

	def _lead(self, student, mobile):
		return frappe.get_doc({"doctype": DT, "student": student, "mobile_no": mobile}).insert().name

	def _save(self, rows, **kw):
		rows = [{"row": i, "values": v} for i, v in enumerate(rows, start=2)]
		return call_tool("save_rows", {"doctype": DT, "match_by": ["mobile_no"], "rows": rows, **kw})

	def _class(self, name):
		return frappe.db.get_value(DT, name, "class")

	def test_check_changes_nothing_then_apply_saves_and_a_rerun_is_quiet(self):
		rows = [
			{"mobile_no": "9847012345", "class": "12"},
			{"mobile_no": "+919847054321", "class": "12"},
			{"mobile_no": "9000000000", "class": "12"},
			{"mobile_no": "", "class": "12"},
		]
		out = self._save(rows)
		self.assertEqual(out["counts"], {"updated": 2, "not_found": 1, "no_key": 1})
		self.assertFalse(out["applied"])
		self.assertFalse(self._class(self.a))
		self.assertEqual([p["row"] for p in out["problems"]], [4, 5])
		out = self._save(rows, apply=True)
		self.assertEqual(out["counts"]["updated"], 2)
		self.assertEqual((self._class(self.a), self._class(self.b)), ("12", "12"))
		# the number as the site had it stays
		self.assertEqual(frappe.db.get_value(DT, self.a, "mobile_no"), "+91 98470 12345")
		self.assertEqual(self._save(rows, apply=True)["counts"]["unchanged"], 2)
		self.assertTrue(frappe.db.exists("MCP Request Log", {"reference_name": self.a}))

	def test_a_row_that_cannot_be_saved_does_not_stop_the_others(self):
		rows = [
			{"mobile_no": "9847012345", "class": "13"},
			{"mobile_no": "9847054321", "class": "11", "joined": "2026-12-01"},
		]
		out = self._save(rows, apply=True)
		self.assertEqual(out["counts"], {"error": 1, "updated": 1})
		self.assertIn("13 is not one of 11, 12", out["problems"][0]["message"])
		self.assertEqual(self._class(self.b), "11")
		for bad in ({"joined": "1/12/2026"}, {"fee": "ten"}, {"country": "Nowhere"}):
			out = self._save([{"mobile_no": "9847012345", **bad}])
			self.assertEqual(out["counts"], {"error": 1}, bad)

	def test_a_save_refused_by_the_site_is_rolled_back_and_the_rest_goes_on(self):
		real = row_tools.update_document

		def update(**kw):
			if kw["name"] == self.a:
				raise ToolError("Not on Fridays")
			return real(**kw)

		with patch.object(row_tools, "update_document", update):
			out = self._save(
				[{"mobile_no": "9847012345", "class": "12"}, {"mobile_no": "9847054321", "class": "12"}],
				apply=True,
			)
		self.assertEqual(out["counts"], {"error": 1, "updated": 1})
		self.assertEqual(out["problems"][0]["records"], [self.a])

	def test_create_never_adds_a_record_twice(self):
		rows = [
			{"mobile_no": "9847012345", "student": "Anu"},
			{"mobile_no": "9111111111", "student": "Cibi"},
			{"mobile_no": "+91 91111 11111", "student": "Cibi"},
			{"mobile_no": "9222222222"},
		]
		checked = self._save(rows, mode="create")
		self.assertEqual((checked["counts"]["created"], checked["counts"]["exists"]), (2, 2))
		out = self._save(rows, mode="create", apply=True)
		self.assertEqual(out["counts"], {"exists": 2, "created": 1, "error": 1})  # the last has no student
		self.assertEqual(frappe.db.count(DT), 3)
		self.assertEqual(self._save(rows[:3], mode="create", apply=True)["counts"], {"exists": 3})
		both = self._save(
			[{**rows[1], "class": "12"}, {"mobile_no": "9333333333", "student": "D"}], mode="both", apply=True
		)
		self.assertEqual(both["counts"], {"updated": 1, "created": 1})

	def test_two_records_with_one_number_are_not_guessed(self):
		self._lead("Anu again", "9847012345")
		out = self._save([{"mobile_no": "9847012345", "class": "12"}], apply=True)
		self.assertEqual(out["counts"], {"several_found": 1})
		self.assertEqual(len(out["problems"][0]["records"]), 2)
		out = self._save(
			[{"mobile_no": "9847012345", "student": "anu", "class": "12"}],
			match_by=["mobile_no", "student"],
			apply=True,
		)
		self.assertEqual(out["counts"], {"updated": 1})
		self.assertEqual(self._class(self.a), "12")

	def test_match_by_name_and_wrong_requests(self):
		out = self._save([{"name": self.a, "class": "11"}], match_by=["name"], apply=True)
		self.assertEqual(out["counts"], {"updated": 1})
		for rows, kw in (
			([{"mobile_no": "9847012345"}], {}),
			([{"mobile_no": "9847012345", "nope": 1}], {}),
			([{"mobile_no": "9847012345", "score": 1}], {}),
			([{"mobile_no": "9847012345", "owner": "x"}], {}),
			([{"mobile_no": "9847012345", "class": ["12"]}], {}),
			([{"mobile_no": "9847012345", "class": "12"}], {"match_by": []}),
			([{"mobile_no": "9847012345", "class": "12"}], {"mode": "delete"}),
			([{"mobile_no": "1", "class": "12"}] * (row_tools.MAX_ROWS + 1), {}),
		):
			with self.assertRaises(ToolError, msg=str(rows[0])):
				self._save(rows, **kw)

	def test_a_slow_site_says_where_to_go_on(self):
		rows = [{"mobile_no": "9847012345", "class": "12"}, {"mobile_no": "9847054321", "class": "12"}]
		with patch.object(row_tools, "SECONDS", -1):
			out = self._save(rows, apply=True)
		self.assertEqual((out["rows"], out["next_index"]), (1, 1))
		self.assertFalse(self._class(self.b))

	def test_needs_write_access_and_permission(self):
		rows = [{"mobile_no": "9847012345", "class": "12"}]
		frappe.set_user(USER)
		with self.assertRaises((ToolError, frappe.PermissionError)):
			self._save(rows)
		frappe.set_user("Administrator")
		frappe.db.set_single_value("MCP Settings", "allow_write", 0)
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		with self.assertRaises(ToolError):
			self._save(rows, apply=True)
		self.assertFalse(self._class(self.a))

	def test_client_is_asked_only_when_it_saves(self):
		args = {
			"doctype": DT,
			"match_by": ["mobile_no"],
			"rows": [{"values": {"mobile_no": "1", "class": "12"}}],
		}
		settings = frappe._dict(confirm_in_client=1, allow_write=1, write_mode="Full")
		params = {"_meta": {confirm.CAPABILITIES: {"elicitation": {}}}, "arguments": args}
		self.assertFalse(confirm.applies(settings, "save_rows", params, True))
		params["arguments"] = {**args, "apply": True}
		self.assertTrue(confirm.applies(settings, "save_rows", params, True))
		asked = confirm.ask("Administrator", "save_rows", params["arguments"])
		self.assertIn(f"Save 1 rows to {DT}?", asked["inputRequests"][confirm.KEY]["params"]["message"])
		self.assertIn("1 rows", confirm.declined("save_rows", params["arguments"]))
		self.assertIn("save_rows", api.INSTRUCTIONS)
