import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import aggregate

MARK = "_mcp child test"


class TestAggregateChild(FrappeTestCase):
	"""Contact (Frappe core) with its email_ids child table stands in for an invoice and its items."""

	def setUp(self):
		frappe.set_user("Administrator")
		for first, emails in (("A", ["a1@x.test", "a2@y.test"]), ("B", ["b1@x.test"])):
			frappe.get_doc(
				{
					"doctype": "Contact",
					"first_name": f"{MARK} {first}",
					"email_ids": [{"email_id": e} for e in emails],
				}
			).insert()

	def tearDown(self):
		frappe.db.rollback()

	def _agg(self, **kw):
		kw.setdefault("filters", {"first_name": ["like", f"{MARK}%"]})
		return aggregate(doctype="Contact", child="email_ids", **kw)

	def test_counts_child_rows_grouped_by_a_parent_field(self):
		res = self._agg(group_by="first_name", metrics=[{"function": "count", "field": "name"}])
		self.assertEqual(res["child_doctype"], "Contact Email")
		got = {r["first_name"]: r["count_name"] for r in res["rows"]}
		self.assertEqual(got, {f"{MARK} A": 2, f"{MARK} B": 1})

	def test_child_field_filter_and_parent_prefix(self):
		res = self._agg(
			group_by="parent.first_name",
			metrics=[{"function": "count", "field": "email_id"}],
			filters=[["first_name", "like", f"{MARK}%"], ["Contact Email", "email_id", "like", "%@x.test"]],
		)
		got = {r["first_name"]: r["count_email_id"] for r in res["rows"]}
		self.assertEqual(got, {f"{MARK} A": 1, f"{MARK} B": 1})

	def test_mistakes_are_explained(self):
		with self.assertRaisesRegex(ToolError, "has no child table 'lines'. Its tables: .*email_ids"):
			aggregate(doctype="Contact", child="lines", metrics=[{"function": "count", "field": "name"}])
		with self.assertRaisesRegex(ToolError, "Unknown field"):
			self._agg(group_by="no_such_field", metrics=[{"function": "count", "field": "name"}])
		with self.assertRaisesRegex(ToolError, "need aggregate with child"):
			aggregate(
				doctype="Contact",
				metrics=[{"function": "count", "field": "name"}],
				filters=[["Contact Email", "email_id", "=", "a1@x.test"]],
			)
		with self.assertRaisesRegex(ToolError, "need aggregate with child"):
			# a 4-element filter on some other child table than the one aggregated
			self._agg(
				metrics=[{"function": "count", "field": "name"}],
				filters=[["Contact Phone", "phone", "=", "1"]],
			)
