import json
from urllib.parse import parse_qs, urlparse

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.tools import call_tool


class TestAnswerBasis(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.db.rollback)
		for i in range(3):
			frappe.get_doc({"doctype": "ToDo", "description": f"_mcp basis {i}", "priority": "High"}).insert()

	def test_search_says_how_many_of_how_many_and_links_the_same_list(self):
		filters = {"priority": "High", "description": ["like", "_mcp basis%"]}
		res = call_tool("search_documents", {"doctype": "ToDo", "filters": filters, "limit": 2})
		basis = res["basis"]
		self.assertEqual((basis["doctype"], basis["shown"], basis["total"]), ("ToDo", 2, 3))
		self.assertIn("Priority is High", basis["filters"])
		self.assertTrue(any(f.startswith("Description contains") for f in basis["filters"]))
		url = urlparse(basis["open"])
		self.assertEqual(url.path, "/app/todo")
		query = parse_qs(url.query)
		self.assertEqual(query["priority"], ["High"])
		self.assertEqual(json.loads(query["description"][0]), ["like", "_mcp basis%"])
		self.assertRegex(basis["as_of"], r"^\d{4}-\d\d-\d\d \d\d:\d\d$")

	def test_count_and_aggregate_carry_it(self):
		filters = [["description", "like", "_mcp basis%"]]
		count = call_tool("count_documents", {"doctype": "ToDo", "filters": filters})
		self.assertEqual(count["basis"]["total"], count["count"])
		agg = call_tool(
			"aggregate",
			{
				"doctype": "ToDo",
				"metrics": [{"function": "count", "field": "name"}],
				"group_by": "priority",
				"filters": filters,
			},
		)
		self.assertEqual(agg["basis"]["shown"], len(agg["rows"]))
		self.assertFalse(agg["basis"]["submitted_only"])

	def test_only_the_users_filters_are_described(self):
		# the assistant's own reference filters (blocked DocTypes) are not part of what the user asked
		res = call_tool("search_documents", {"doctype": "ToDo", "limit": 1})
		self.assertEqual(res["basis"]["filters"], [])
		self.assertEqual(res["basis"]["open"], "/app/todo")
