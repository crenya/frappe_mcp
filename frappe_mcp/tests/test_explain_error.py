from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import error_tools
from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

LINKED = "Cannot delete or cancel because Sales Invoice SINV-0001 is linked with Payment Entry ACC-PAY-0001"


class TestExplainError(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.cache.delete_keys(error_tools.RESULT_PREFIX)
		frappe.cache.delete_value(f"frappe_mcp:error_rate:{frappe.session.user}")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.cache.delete_keys(error_tools.RESULT_PREFIX)

	def test_finds_the_rule_in_frappe(self):
		r = call_tool("explain_error", {"message": LINKED})
		best = r["matches"][0]
		self.assertEqual(best["app"], "frappe")
		self.assertEqual(best["file"], "model/delete_doc.py")
		self.assertEqual(best["function"], "raise_link_exists_exception")
		self.assertTrue(best["rule_id"].startswith("frappe:model/delete_doc.py:raise_link_exists_exception:"))
		self.assertIn("{0}", best["message_template"])
		self.assertIn("code", best)  # System Manager

	def test_multiline_strings_are_indexed(self):
		entries = error_tools._build_index("frappe_mcp")
		self.assertTrue(entries)
		self.assertTrue(all(not rel.startswith("..") and not rel.startswith("/") for _t, rel, _l in entries))

	def test_short_or_unrelated_text_does_not_match(self):
		self.assertEqual(error_tools._score("Purchase Order", "rate cannot be greater than 10"), 0)
		self.assertEqual(error_tools._score("Could not find {0}", "row 2: the item could not be found"), 0)
		self.assertGreater(error_tools._score("Could not find {0}", "could not find row #2: item code"), 0)

	def test_no_code_without_system_manager(self):
		with patch.object(frappe, "get_roles", return_value=["Accounts User"]):
			r = error_tools.explain_error(LINKED)
		self.assertTrue(r["matches"])
		self.assertTrue(all("code" not in m for m in r["matches"]))

	def test_server_script_with_secret_masked(self):
		frappe.get_doc(
			{
				"doctype": "Server Script",
				"name": "_mcp error test",
				"script_type": "DocType Event",
				"reference_doctype": "ToDo",
				"doctype_event": "Before Save",
				"script": 'api_key = "sk-live-0123456789abcdef"\nif doc.priority == "High":\n    frappe.throw("High priority ToDo needs a manager approval first")',
			}
		).insert(ignore_permissions=True)
		r = error_tools.explain_error("High priority ToDo needs a manager approval first")
		best = r["matches"][0]
		self.assertEqual(best["source"], "Server Script")
		self.assertEqual(best["rule_id"], "Server Script:_mcp error test:3")
		self.assertNotIn("sk-live-0123456789abcdef", best["code"])
		self.assertIn("•••", best["code"])

	def test_translated_message_maps_to_source(self):
		frappe.local.lang = "ml"
		try:
			with patch(
				"frappe.translate.get_all_translations",
				return_value={
					"Cannot delete or cancel because {0} {1} is linked with {2} {3} {4}": "{0} {1} റദ്ദാക്കാനാവില്ല, {2} {3} {4} ബന്ധിപ്പിച്ചിരിക്കുന്നു"
				},
			):
				r = error_tools.explain_error(
					"Sales Invoice SINV-1 റദ്ദാക്കാനാവില്ല, Payment Entry ACC-1 ബന്ധിപ്പിച്ചിരിക്കുന്നു"
				)
		finally:
			frappe.local.lang = "en"
		self.assertEqual(r["matches"][0]["function"], "raise_link_exists_exception")

	def test_never_reads_outside_the_app(self):
		self.assertEqual(
			error_tools._locate("frappe", "../../sites/common_site_config.json", 1, True), (None, None)
		)
		self.assertEqual(error_tools._locate("frappe", "/etc/passwd", 1, True), (None, None))

	def test_cached_and_rate_limited(self):
		first = error_tools.explain_error(LINKED)
		with patch.object(error_tools, "_index") as again:
			self.assertEqual(error_tools.explain_error(LINKED), first)
		again.assert_not_called()
		frappe.cache.delete_keys(error_tools.RESULT_PREFIX)
		with (
			patch.object(error_tools, "RATE_LIMIT_PER_HOUR", 0),
			self.assertRaisesRegex(ToolError, "Too many"),
		):
			error_tools.explain_error("Some other message that is long enough")

	def test_index_warmed_after_migrate(self):
		from frappe_mcp import install

		with patch.object(frappe, "enqueue") as enqueue:
			install.after_migrate()
		enqueue.assert_called_once()
		self.assertEqual(enqueue.call_args.args[0], "frappe_mcp.error_tools.warm_error_index")
		error_tools.clear_error_index()
		with patch.object(
			error_tools, "_build_index", return_value=[("Some message here", "x.py", 1)]
		) as build:
			error_tools.warm_error_index()
		self.assertEqual(build.call_count, len(frappe.get_installed_apps()))
		with patch.object(error_tools, "_build_index") as again:
			error_tools.warm_error_index()
		again.assert_not_called()  # already in the cache
		error_tools.clear_error_index()

	def test_index_refilled_hourly(self):
		self.assertIn(
			"frappe_mcp.error_tools.warm_error_index", frappe.get_hooks("scheduler_events")["hourly_long"]
		)

	def test_unknown_message(self):
		r = error_tools.explain_error("zzqx wobble frobnicator exploded unexpectedly")
		self.assertEqual(r["matches"], [])
		self.assertIn("No installed app", r["note"])
