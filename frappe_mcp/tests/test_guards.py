from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.guards import (
	ToolError,
	check_doctype,
	clamp_limit,
	is_blocked,
	parse_order_by,
	strip_secrets,
	validate_fields,
	validate_filters,
)
from frappe_mcp.settings import MAX_ROWS_CAP, get_settings


class TestGuards(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_unknown_doctype(self):
		with self.assertRaisesRegex(ToolError, "Unknown DocType"):
			check_doctype("No Such DocType Xyz")

	def test_blocked_doctype(self):
		self.assertTrue(is_blocked("User"))
		self.assertFalse(is_blocked("ToDo"))
		with self.assertRaisesRegex(ToolError, "not available to the assistant"):
			check_doctype("User")

	def test_child_table_refused(self):
		with self.assertRaisesRegex(ToolError, "child table"):
			check_doctype("DocField")

	def test_validate_fields(self):
		self.assertEqual(
			validate_fields("ToDo", ["name", "status", "modified"]), ["name", "status", "modified"]
		)
		for bad in ["name; drop", "status`", "count(*)", "`tabToDo`.name", "nonexistent", "", None, 5]:
			with self.assertRaises(ToolError, msg=repr(bad)):
				validate_fields("ToDo", [bad])

	def test_password_field_rejected(self):
		with self.assertRaisesRegex(ToolError, "not available"):
			validate_fields("Social Login Key", ["client_secret"])

	def test_validate_filters(self):
		self.assertEqual(validate_filters("ToDo", None), None)
		self.assertEqual(validate_filters("ToDo", {"status": "Open"}), {"status": "Open"})
		self.assertEqual(
			validate_filters("ToDo", {"status": ["in", ["Open", "Closed"]]}),
			{"status": ["in", ["Open", "Closed"]]},
		)
		self.assertEqual(
			validate_filters("ToDo", [["status", "=", "Open"], ["ToDo", "priority", "!=", "Low"]]),
			[["status", "=", "Open"], ["ToDo", "priority", "!=", "Low"]],
		)
		# shapes models often send: one unwrapped filter, [field, value], {field: value} in a list
		self.assertEqual(validate_filters("ToDo", ["status", "=", "Open"]), [["status", "=", "Open"]])
		self.assertEqual(validate_filters("ToDo", ["status", "Open"]), [["status", "=", "Open"]])
		self.assertEqual(
			validate_filters("ToDo", [{"status": "Open"}, ["priority", "!=", "Low"]]),
			[["status", "=", "Open"], ["priority", "!=", "Low"]],
		)
		self.assertEqual(
			validate_filters("ToDo", [{"description": ["like", "%mark%"]}]),
			[["description", "like", "%mark%"]],
		)
		bad_filters = [
			{"status; drop table": "x"},
			[["status", "regexp", ".*"]],
			{"status": ["sounds like", "x"]},
			[["DocField", "fieldname", "=", "x"]],
			[["status"]],
			"status = 'Open'",
			[["status", "=", "x", "y", "z"]],
		]
		for bad in bad_filters:
			with self.assertRaises(ToolError, msg=repr(bad)):
				validate_filters("ToDo", bad)

	def test_parse_order_by(self):
		self.assertEqual(parse_order_by("ToDo", "modified desc"), "modified desc")
		self.assertEqual(parse_order_by("ToDo", "status"), "status asc")
		self.assertIsNone(parse_order_by("ToDo", None))
		for bad in ["modified desc; drop", "sleep(5)", "modified sideways", "x desc"]:
			with self.assertRaises(ToolError, msg=bad):
				parse_order_by("ToDo", bad)

	def test_clamp_limit(self):
		default = min(get_settings().max_rows or 200, MAX_ROWS_CAP)
		self.assertEqual(clamp_limit(None), default)
		self.assertEqual(clamp_limit("abc"), default)
		self.assertEqual(clamp_limit(5), 5)
		self.assertEqual(clamp_limit("7"), 7)
		self.assertEqual(clamp_limit(0), 1)
		self.assertEqual(clamp_limit(-3), 1)
		self.assertEqual(clamp_limit(10**9), default)

	def test_clamp_limit_respects_cap(self):
		settings = frappe.get_doc("MCP Settings")
		original = settings.max_rows
		try:
			frappe.db.set_single_value("MCP Settings", "max_rows", 50000)
			frappe.clear_document_cache("MCP Settings", "MCP Settings")
			self.assertEqual(clamp_limit(10**9), MAX_ROWS_CAP)
			self.assertEqual(clamp_limit(None), MAX_ROWS_CAP)
		finally:
			frappe.db.set_single_value("MCP Settings", "max_rows", original)
			frappe.clear_document_cache("MCP Settings", "MCP Settings")

	def test_strip_secrets(self):
		data = {
			"name": "x",
			"provider_name": "Test",
			"client_id": "abc",
			"client_secret": "SECRET",
		}
		out = strip_secrets("Social Login Key", data)
		self.assertNotIn("client_secret", out)
		self.assertEqual(out["client_id"], "abc")

	def test_strip_secrets_child_rows(self):
		# find a parent doctype whose child table has a Password field
		child = meta_parent = None
		for df in frappe.get_all("DocField", filters={"fieldtype": "Password"}, fields=["parent"]):
			if frappe.get_meta(df.parent).istable:
				parents = frappe.get_all(
					"DocField", filters={"fieldtype": "Table", "options": df.parent}, pluck="parent", limit=1
				)
				if parents:
					child, meta_parent = df.parent, parents[0]
					break
		if not meta_parent:
			self.skipTest("no child doctype with Password field on this site")
		table_field = frappe.get_meta(meta_parent).get("fields", {"fieldtype": "Table", "options": child})[0]
		pw = frappe.get_meta(child).get("fields", {"fieldtype": "Password"})[0].fieldname
		data = {"name": "p", table_field.fieldname: [{"name": "c1", pw: "SECRET", "idx": 1}]}
		out = strip_secrets(meta_parent, data)
		self.assertNotIn(pw, out[table_field.fieldname][0])
		self.assertEqual(out[table_field.fieldname][0]["idx"], 1)

	def test_strip_secrets_child_rows_mocked(self):
		from unittest.mock import patch

		f = frappe._dict
		metas = {
			"Parent X": f(
				fields=[
					f(fieldname="secret", fieldtype="Password"),
					f(fieldname="items", fieldtype="Table", options="Child X"),
					f(fieldname="roles", fieldtype="Table", options="Has Role"),
				]
			),
			"Child X": f(fields=[f(fieldname="token", fieldtype="Password")]),
		}
		data = {
			"name": "p",
			"secret": "S",
			"items": [{"name": "c", "token": "T", "idx": 1}],
			"roles": [{"role": "System Manager"}],
		}
		with (
			patch.object(frappe, "get_meta", side_effect=lambda dt: metas[dt]),
			patch("frappe_mcp.guards.is_blocked", side_effect=lambda dt: dt == "Has Role"),
		):
			out = strip_secrets("Parent X", data)
		self.assertEqual(out, {"name": "p", "items": [{"name": "c", "idx": 1}]})

	def test_is_blocked_ignores_case_and_whitespace(self):
		for variant in ("user", "USER", "User ", " oauth bearer token"):
			self.assertTrue(is_blocked(variant), variant)

	def test_check_doctype_requires_canonical_name(self):
		for variant in ("user", "USER", "User ", "todo", "ToDo "):
			with self.assertRaisesRegex(ToolError, "Unknown DocType", msg=repr(variant)):
				check_doctype(variant)
		self.assertEqual(check_doctype("ToDo").name, "ToDo")

	def test_virtual_doctype_refused(self):
		# RQ Job is virtual in v15; take it off the block list so only the virtual check applies
		from frappe_mcp import guards

		unblocked = [dt for dt in guards.blocked_doctypes() if dt != "RQ Job"]
		self.assertTrue(frappe.get_meta("RQ Job").is_virtual)
		with patch("frappe_mcp.guards.blocked_doctypes", return_value=unblocked):
			self.assertFalse(is_blocked("RQ Job"))
			with self.assertRaisesRegex(ToolError, "DocType RQ Job is not available to the assistant"):
				check_doctype("RQ Job")


class TestSqlFunction(FrappeTestCase):
	def test_form_follows_frappe_version(self):
		from frappe_mcp.utils import sql_function

		with patch.object(frappe, "__version__", "15.125.0"):
			self.assertEqual(sql_function("SUM", "actual_qty", "qty"), "sum(actual_qty) as qty")
		with patch.object(frappe, "__version__", "16.54.0"):
			self.assertEqual(sql_function("sum", "actual_qty", "qty"), {"SUM": "actual_qty", "as": "qty"})

	def test_runs_on_this_frappe(self):
		from frappe_mcp.utils import sql_function

		frappe.set_user("Administrator")
		rows = frappe.get_list("ToDo", fields=[sql_function("count", "name", "n")])
		self.assertEqual(rows[0].n, frappe.db.count("ToDo"))
		self.assertEqual(parse_order_by("ToDo", "modified desc"), "modified desc")
