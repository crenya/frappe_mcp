import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import safety
from frappe_mcp.tools import call_tool


def _settings(**values):
	doc = frappe.get_doc("MCP Settings")
	doc.update(values)
	doc.save(ignore_permissions=True)
	frappe.clear_document_cache("MCP Settings", "MCP Settings")


class TestSafety(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.db.rollback)
		self.addCleanup(frappe.clear_document_cache, "MCP Settings", "MCP Settings")
		_settings(allow_write=1, write_mode="Full", max_document_amount=0, tag_mcp_documents=1)

	def test_hooks_registered(self):
		events = frappe.get_hooks("doc_events")["*"]
		self.assertIn("frappe_mcp.safety.before_submit", events["before_submit"])
		self.assertIn("frappe_mcp.safety.before_cancel", events["before_cancel"])
		self.assertIn("frappe_mcp.safety.validate", events["validate"])

	def test_drafts_only_blocks_submit_and_cancel_inside_tool_calls_only(self):
		doc = frappe._dict(doctype="Journal Entry", name="JV-1")
		_settings(write_mode="Drafts Only")
		safety.before_submit(doc)  # outside an MCP call: no-op
		with safety.tool_call():
			with self.assertRaisesRegex(frappe.PermissionError, "drafts only"):
				safety.before_submit(doc)
			with self.assertRaisesRegex(frappe.PermissionError, "drafts only"):
				safety.before_cancel(doc)
		self.assertFalse(safety.active())

		_settings(write_mode="Full")
		with safety.tool_call():
			safety.before_submit(doc)

	def test_amount_limit(self):
		class Meta:
			def has_field(self, field):
				return field == "base_grand_total"

		doc = frappe._dict(doctype="Sales Invoice", base_grand_total=1500, meta=Meta())
		_settings(max_document_amount=1000)
		safety.validate(doc)  # outside an MCP call: no-op
		with safety.tool_call():
			with self.assertRaisesRegex(frappe.PermissionError, "above the MCP limit"):
				safety.validate(doc)
			doc.base_grand_total = 900
			safety.validate(doc)
			# a document without a total is never limited
			safety.validate(
				frappe._dict(doctype="ToDo", meta=type("M", (), {"has_field": lambda s, f: False})())
			)

	def test_created_documents_tagged(self):
		res = call_tool("create_document", {"doctype": "ToDo", "values": {"description": "_mcp tag test"}})
		self.assertIn(safety.MCP_TAG, frappe.db.get_value("ToDo", res["name"], "_user_tags") or "")

		_settings(tag_mcp_documents=0)
		res = call_tool("create_document", {"doctype": "ToDo", "values": {"description": "_mcp untagged"}})
		self.assertNotIn(safety.MCP_TAG, frappe.db.get_value("ToDo", res["name"], "_user_tags") or "")

	def test_amount_limit_through_tool(self):
		# ToDo has no total: the limit never blocks it
		_settings(max_document_amount=1)
		res = call_tool("create_document", {"doctype": "ToDo", "values": {"description": "_mcp no total"}})
		self.assertTrue(res["name"])
