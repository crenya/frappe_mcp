from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import docs_tools
from frappe_mcp.guards import ToolError

ERPNEXT_INDEX = """# ERPNext

Append `.md` to any URL below for that page's raw markdown source.

## ERPNext

- [Introduction](https://docs.frappe.io/erpnext/introduction.md)
- **Accounting**
  - **Payments**
    - [Payment Entry](https://docs.frappe.io/erpnext/payment-entry.md): Record money received and paid.
    - [Payment Terms Template](https://docs.frappe.io/erpnext/payment-terms-template.md)
    - [Payment Terms](https://docs.frappe.io/erpnext/payment-terms.md)
  - [e-Invoice shows Failed](https://docs.frappe.io/erpnext/e-invoice-failed-or-cancel.md)
  - [Purchase Invoice](<https://docs.frappe.io/erpnext/purchase-invoice>)
- **Stock**
  - [Perpetual Inventory](https://docs.frappe.io/erpnext/perpetual-inventory.md)
  - [Payment Entry](https://docs.frappe.io/erpnext/payment-entry.md)
"""
HR_INDEX = """# Frappe HR

- **Leaves**
  - [Leave Encashment](https://docs.frappe.io/hr/leave-encashment.md): Pay out unused leaves.
"""
PAGE = """---
title: "Payment Terms\\n"
space: "ERPNext"
url: "https://docs.frappe.io/erpnext/payment-terms"
updated: "2026-08-02"
---

# Payment Terms

![Terms form](/files/terms.png)

Payment terms split an invoice into instalments. Paid with a [Payment Entry](/erpnext/payment-entry).
"""


class Response:
	def __init__(self, text, status=200, url=None):
		self.text, self.status_code, self.encoding = text, status, None
		self.url = url


class TestFrappeDocs(FrappeTestCase):
	def setUp(self):
		self.store = {}
		self.calls = []
		self.cache = patch.multiple(
			frappe.cache,
			get_value=lambda key, *a, **k: self.store.get(key),
			set_value=lambda key, value, *a, **k: self.store.__setitem__(key, value),
		)
		self.cache.start()
		self.apps = patch.object(frappe, "get_installed_apps", return_value=["frappe", "erpnext", "hrms"])
		self.apps.start()

	def tearDown(self):
		self.cache.stop()
		self.apps.stop()

	def _fake_get(self, url, **kwargs):
		self.calls.append(url)
		self.assertEqual(kwargs["headers"], {"User-Agent": docs_tools.USER_AGENT})
		pages = {
			"https://docs.frappe.io/erpnext/llms.txt": ERPNEXT_INDEX,
			"https://docs.frappe.io/hr/llms.txt": HR_INDEX,
			"https://docs.frappe.io/framework/llms.txt": "# Framework\n",
			"https://docs.frappe.io/erpnext/payment-terms.md": PAGE,
		}
		if url in pages:
			return Response(pages[url], url=url)
		return Response("not found", 404, url=url)

	def _patched(self, **kwargs):
		import requests

		return patch.object(requests, "get", **(kwargs or {"side_effect": self._fake_get}))

	def test_parse_index_sections_and_dedupe(self):
		entries = docs_tools.parse_index(ERPNEXT_INDEX, "erpnext")
		by_url = {e["url"]: e for e in entries}
		self.assertEqual(len(by_url), len(entries))  # Payment Entry listed twice, kept once
		pe = by_url["https://docs.frappe.io/erpnext/payment-entry"]
		self.assertEqual(pe["section"], "Accounting > Payments")
		self.assertEqual(pe["description"], "Record money received and paid.")
		self.assertEqual(by_url["https://docs.frappe.io/erpnext/perpetual-inventory"]["section"], "Stock")
		self.assertIn("https://docs.frappe.io/erpnext/purchase-invoice", by_url)  # <url> form

	def test_search_ranks_exact_title_and_reads_best_page(self):
		with self._patched():
			r = docs_tools.frappe_docs(query="payment terms")
		self.assertEqual(r["matches"][0]["url"], "https://docs.frappe.io/erpnext/payment-terms")
		self.assertEqual(r["matches"][1]["title"], "Payment Terms Template")
		page = r["page"]
		self.assertEqual(page["title"], "Payment Terms")
		self.assertEqual(page["updated"], "2026-08-02")
		self.assertIn("instalments", page["content"])
		self.assertIn("(screenshot: Terms form)", page["content"])
		self.assertNotIn("/files/terms.png", page["content"])
		self.assertIn("](https://docs.frappe.io/erpnext/payment-entry)", page["content"])
		self.assertEqual(
			page["related"],
			[{"title": "Payment Entry", "url": "https://docs.frappe.io/erpnext/payment-entry"}],
		)
		self.assertNotIn("title:", page["content"])

	def test_only_installed_apps_searched_and_cached(self):
		with self._patched():
			r = docs_tools.frappe_docs(query="leave encashment")
			self.assertEqual(r["matches"][0]["space"], "hr")
			docs_tools.frappe_docs(query="perpetual inventory")
		indexes = [c for c in self.calls if c.endswith("llms.txt")]
		self.assertEqual(
			sorted(indexes),
			[
				"https://docs.frappe.io/erpnext/llms.txt",
				"https://docs.frappe.io/framework/llms.txt",
				"https://docs.frappe.io/hr/llms.txt",
			],
		)  # each index fetched once, no space of an app that is not installed
		with patch.object(frappe, "get_installed_apps", return_value=["frappe", "erpnext"]), self._patched():
			r = docs_tools.frappe_docs(query="leave encashment")
		self.assertEqual(r["matches"], [])
		self.assertTrue(r["note"])

	def test_hyphenated_words(self):
		with self._patched():
			r = docs_tools.frappe_docs(query="e-invoice failed")
		self.assertEqual(r["matches"][0]["url"], "https://docs.frappe.io/erpnext/e-invoice-failed-or-cancel")

	def test_space_filter(self):
		with self._patched():
			r = docs_tools.frappe_docs(query="payment entry", space="hr")
		self.assertEqual(r["matches"], [])
		with self.assertRaisesRegex(ToolError, "Unknown docs space"):
			docs_tools.frappe_docs(query="x", space="nowhere")

	def test_read_url_only_docs_host(self):
		with self._patched():
			r = docs_tools.frappe_docs(url="https://docs.frappe.io/erpnext/payment-terms.md")
			self.assertEqual(r["source"], "https://docs.frappe.io/erpnext/payment-terms")
			docs_tools.frappe_docs(url="https://docs.frappe.io/erpnext/payment-terms")
		self.assertEqual(self.calls.count("https://docs.frappe.io/erpnext/payment-terms.md"), 1)
		for bad in (
			"http://docs.frappe.io/erpnext/payment-terms",
			"https://evil.example/erpnext",
			"https://docs.frappe.io.evil.example/x",
			"https://user@docs.frappe.io/x",
			"https://docs.frappe.io:8443/x",
			"file:///etc/passwd",
			"https://docs.frappe.io/",
		):
			with self.assertRaises(ToolError, msg=bad):
				docs_tools.frappe_docs(url=bad)
		with self._patched(), self.assertRaisesRegex(ToolError, "no page"):
			docs_tools.frappe_docs(url="https://docs.frappe.io/erpnext/missing")

	def test_redirect_off_host_refused(self):
		with self._patched(return_value=Response("x", url="https://evil.example/")):
			with self.assertRaisesRegex(ToolError, "could not be read"):
				docs_tools.frappe_docs(url="https://docs.frappe.io/erpnext/payment-entry")

	def test_offline(self):
		import requests

		with self._patched(side_effect=requests.ConnectionError()):
			with self.assertRaisesRegex(ToolError, "could not be reached"):
				docs_tools.frappe_docs(query="payment terms")
		self.assertFalse(self.store)  # a failure is not cached

	def test_long_page_truncated(self):
		self.store["frappe_mcp:docs_page:https://docs.frappe.io/erpnext/big"] = "x" * 50
		page = docs_tools.read_page("https://docs.frappe.io/erpnext/big", max_chars=10)
		self.assertEqual(len(page["content"]), 10)
		self.assertTrue(page["truncated"])

	def test_needs_query_or_url(self):
		with self.assertRaisesRegex(ToolError, "query"):
			docs_tools.frappe_docs()
		with self.assertRaisesRegex(ToolError, "few words"):
			docs_tools.frappe_docs(query="how is the")

	def test_registered_as_read_only(self):
		from frappe_mcp.tools import TOOLS

		tool = TOOLS["frappe_docs"]
		self.assertTrue(tool["annotations"]["readOnlyHint"])
		self.assertTrue(tool["annotations"]["openWorldHint"])
