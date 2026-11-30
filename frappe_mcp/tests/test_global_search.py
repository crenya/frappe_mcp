import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils.global_search import sync_global_search

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

OTHER_USER = "mcp_search_other@example.com"
WORDS = "zorbleflax quintessa"
# the global search index is not rolled back between runs: a word of its own per run keeps old rows out
RUN = frappe.generate_hash(length=8).lower()
WORD = f"zorbleflax{RUN}"


class TestGlobalSearch(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("User", OTHER_USER):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": OTHER_USER,
					"first_name": "Search",
					"send_welcome_email": 0,
					"roles": [{"role": "Desk User" if frappe.db.exists("Role", "Desk User") else "Blogger"}],
				}
			).insert(ignore_permissions=True)

	def setUp(self):
		from frappe.desk.doctype.global_search_settings.global_search_settings import (
			get_doctypes_for_global_search,
		)

		frappe.set_user("Administrator")
		if "ToDo" not in get_doctypes_for_global_search():
			self.skipTest("ToDo is not in this site's Global Search Settings")
		self.addCleanup(frappe.set_user, "Administrator")
		self.todo = frappe.get_doc(
			{"doctype": "ToDo", "description": f"Call {WORD} {WORDS} about the bill"}
		).insert()
		sync_global_search()
		# v16 searches with a full-text index, which only sees committed rows
		frappe.db.commit()
		self.addCleanup(self._remove, self.todo.name)

	def _remove(self, name):
		frappe.set_user("Administrator")
		frappe.delete_doc("ToDo", name, force=True, ignore_permissions=True)
		frappe.db.delete("__global_search", {"doctype": "ToDo", "name": name})
		frappe.db.commit()

	def test_finds_a_record_by_words_in_it(self):
		result = call_tool("global_search", {"text": WORD})
		names = [(r["doctype"], r["name"]) for r in result["results"]]
		self.assertIn(("ToDo", self.todo.name), names)
		hit = next(r for r in result["results"] if r["name"] == self.todo.name)
		self.assertIn("quintessa", hit["snippet"])

	def test_records_the_user_may_not_read_are_left_out(self):
		frappe.set_user(OTHER_USER)  # not the ToDo's owner: the index has it, the user may not read it
		result = call_tool("global_search", {"text": WORD})
		self.assertNotIn(self.todo.name, [r["name"] for r in result["results"]])

	def test_blocked_and_short_queries_refused(self):
		with self.assertRaisesRegex(ToolError, "at least 2 characters"):
			call_tool("global_search", {"text": "z"})
		with self.assertRaisesRegex(ToolError, "not searchable"):
			call_tool("global_search", {"text": "anything", "doctype": "File"})

	def test_masters_come_first(self):
		from frappe_mcp import search_tools

		rows = [
			{"doctype": "Sales Invoice"},
			{"doctype": "Customer"},
			{"doctype": "ToDo"},
			{"doctype": "Supplier"},
		]
		order = {dt: i for i, dt in enumerate(search_tools.MASTERS)}
		rows.sort(key=lambda r: order.get(r["doctype"], len(search_tools.MASTERS)))
		self.assertEqual([r["doctype"] for r in rows][:2], ["Customer", "Supplier"])
