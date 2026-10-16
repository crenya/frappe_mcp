import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.install import ensure_defaults
from frappe_mcp.settings import DEFAULT_BLOCKED, DEFAULT_REDIRECT_URIS, get_settings


def _blocked(doc=None):
	doc = doc or frappe.get_doc("MCP Settings")
	return [r.document_type for r in doc.blocked_doctypes]


class TestInstall(FrappeTestCase):
	def _reset(self):
		doc = frappe.get_doc("MCP Settings")
		doc.set("blocked_doctypes", [])
		doc.allowed_redirect_uris = ""
		doc.save()

	def test_defaults_created(self):
		self._reset()
		ensure_defaults()
		doc = get_settings()
		blocked = _blocked(doc)
		for dt in DEFAULT_BLOCKED:
			if frappe.db.exists("DocType", dt):
				self.assertIn(dt, blocked)
			else:
				self.assertNotIn(dt, blocked)
		self.assertIn("User", blocked)
		self.assertIn("MCP Request Log", blocked)
		for uri in DEFAULT_REDIRECT_URIS:
			self.assertIn(uri, doc.allowed_redirect_uris)
		self.assertEqual(doc.max_rows, 200)
		self.assertTrue(doc.enabled)

	def test_idempotent(self):
		self._reset()
		ensure_defaults()
		first = _blocked()
		ensure_defaults()
		self.assertEqual(first, _blocked())
		self.assertEqual(len(first), len(set(first)))

	def test_admin_edits_preserved(self):
		self._reset()
		ensure_defaults()
		doc = frappe.get_doc("MCP Settings")
		doc.set("blocked_doctypes", [{"document_type": "ToDo"}])
		doc.allowed_redirect_uris = "https://example.com/cb"
		doc.save()
		ensure_defaults()
		doc = frappe.get_doc("MCP Settings")
		self.assertEqual(_blocked(doc), ["ToDo"])
		self.assertEqual(doc.allowed_redirect_uris, "https://example.com/cb")
