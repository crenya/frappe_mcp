from unittest.mock import patch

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
		doc.seeded_blocked_defaults = ""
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

	def _seeded(self):
		return (frappe.get_doc("MCP Settings").seeded_blocked_defaults or "").splitlines()

	def test_new_default_added_once(self):
		self._reset()
		ensure_defaults()
		with patch("frappe_mcp.install.DEFAULT_BLOCKED", [*DEFAULT_BLOCKED, "Note"]):
			ensure_defaults()
			ensure_defaults()
		self.assertEqual(_blocked().count("Note"), 1)
		self.assertIn("Note", self._seeded())

	def test_admin_removed_default_not_readded(self):
		self._reset()
		ensure_defaults()
		doc = frappe.get_doc("MCP Settings")
		doc.set("blocked_doctypes", [r for r in doc.blocked_doctypes if r.document_type != "Version"])
		doc.save()
		ensure_defaults()
		self.assertNotIn("Version", _blocked())
		# emptying the whole list is respected too
		doc = frappe.get_doc("MCP Settings")
		doc.set("blocked_doctypes", [])
		doc.save()
		ensure_defaults()
		self.assertEqual(_blocked(), [])

	def test_existing_install_gets_new_defaults(self):
		# state of an install made before seeded_blocked_defaults existed
		self._reset()
		doc = frappe.get_doc("MCP Settings")
		for dt in ("User", "ToDo", "Error Log"):
			doc.append("blocked_doctypes", {"document_type": dt})
		doc.allowed_redirect_uris = "https://example.com/cb"
		doc.save()
		ensure_defaults()
		blocked = _blocked()
		self.assertEqual(blocked[:3], ["User", "ToDo", "Error Log"])
		self.assertEqual(len(blocked), len(set(blocked)))
		for dt in ("Version", "Deleted Document", "Email Queue", "Webhook"):
			self.assertIn(dt, blocked)
		self.assertEqual(frappe.get_doc("MCP Settings").allowed_redirect_uris, "https://example.com/cb")

	def test_missing_doctype_not_seeded(self):
		self._reset()
		with patch("frappe_mcp.install.DEFAULT_BLOCKED", [*DEFAULT_BLOCKED, "No Such DocType Xyz"]):
			ensure_defaults()
		self.assertNotIn("No Such DocType Xyz", _blocked())
		self.assertNotIn("No Such DocType Xyz", self._seeded())

	def test_narrow_email_block_patch(self):
		from frappe_mcp.patches import narrow_email_block

		doc = frappe.get_doc("MCP Settings")
		orig = (doc.blocked_methods, doc.seeded_blocked_methods)
		self.addCleanup(self._restore_methods, *orig)
		# a v0.2.0 install: broad block seeded by us
		doc.blocked_methods = "frappe.client.*\nfrappe.email.*"
		doc.seeded_blocked_methods = "frappe.client.*\nfrappe.email.*"
		doc.save()
		narrow_email_block.execute()
		ensure_defaults()
		methods = frappe.get_doc("MCP Settings").blocked_methods.splitlines()
		self.assertNotIn("frappe.email.*", methods)
		self.assertIn("frappe.email.doctype.email_queue.*", methods)
		# an admin-added broad block is kept
		doc = frappe.get_doc("MCP Settings")
		doc.blocked_methods += "\nfrappe.email.*"
		doc.seeded_blocked_methods = doc.seeded_blocked_methods.replace("frappe.email.*", "")
		doc.save()
		narrow_email_block.execute()
		self.assertIn("frappe.email.*", frappe.get_doc("MCP Settings").blocked_methods.splitlines())

	def _restore_methods(self, blocked, seeded):
		doc = frappe.get_doc("MCP Settings")
		doc.blocked_methods = blocked
		doc.seeded_blocked_methods = seeded
		doc.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
