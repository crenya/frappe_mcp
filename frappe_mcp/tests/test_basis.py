import json
from urllib.parse import parse_qs, urlparse

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.basis import answer_basis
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

	def test_a_docstatus_filter_says_which_documents_it_keeps(self):
		# a list of statuses used to stop the whole search, and "!=" named the ones that were left out
		meta = frappe.get_meta("ToDo")
		for op, value, words in (
			("=", 0, "drafts only"),
			("=", "1", "submitted only"),
			("in", [0, 1], "drafts and submitted"),
			("in", "0,1", "drafts and submitted"),
			("in", [1], "submitted only"),
			("not in", [2], "drafts and submitted"),
			("!=", 2, "drafts and submitted"),
			("<", 2, "drafts and submitted"),
			(">", 0, "submitted and cancelled"),
			("between", [0, 1], "drafts and submitted"),
			("in", [0, 1, 2], "drafts, submitted and cancelled"),
			("=", 7, "docstatus is 7"),
			("in", [], "docstatus is one of "),
			("is", "set", "docstatus is set"),
		):
			with self.subTest(op=op, value=value):
				basis = answer_basis(meta, [["docstatus", op, value]])
				self.assertEqual(basis["filters"], [words])

	def test_search_with_a_list_of_statuses_answers(self):
		filters = [["docstatus", "in", [0, 1]], ["description", "like", "_mcp basis%"]]
		res = call_tool("search_documents", {"doctype": "ToDo", "filters": filters})
		self.assertEqual(res["basis"]["total"], 3)
		self.assertIn("drafts and submitted", res["basis"]["filters"])
