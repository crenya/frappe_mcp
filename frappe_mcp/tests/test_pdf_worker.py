import io
import sys
import time
import unittest
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from PIL import Image

from frappe_mcp import pdf_worker
from frappe_mcp.guards import ToolError
from frappe_mcp.tests.test_attachments import _attach, text_pdf
from frappe_mcp.tools import call_tool

OPTIONS = {"first": 1, "last": None, "max_pages": 30, "max_chars": 1000, "min_text": 20, "max_images": 5}


def scan_pdf(pages=1, size=(60, 40)):
	out = io.BytesIO()
	images = [Image.new("RGB", size, (10 * i, 90, 90)) for i in range(pages)]
	images[0].save(out, format="PDF", save_all=True, append_images=images[1:])
	return out.getvalue()


def locked_pdf():
	from pypdf import PdfReader, PdfWriter

	writer, out = PdfWriter(), io.BytesIO()
	writer.append(PdfReader(io.BytesIO(text_pdf("secret"))))
	writer.encrypt("open sesame", algorithm="RC4-128")
	writer.write(out)
	return out.getvalue()


class TestPdfWorker(FrappeTestCase):
	def test_text_and_scans(self):
		read = pdf_worker.read(text_pdf("Invoice INV-42 total 118.00"), **OPTIONS)
		self.assertIn("INV-42", read["pages"][0]["text"])
		self.assertNotIn("images", read)
		read = pdf_worker.read(scan_pdf(7), **OPTIONS)
		self.assertEqual((read["page_count"], len(read["images"])), (7, 5))

	def test_the_chosen_pages(self):
		read = pdf_worker.read(scan_pdf(4), **{**OPTIONS, "first": 2, "last": 3})
		self.assertEqual([p["page"] for p in read["pages"]], [2, 3])
		read = pdf_worker.read(scan_pdf(4), **{**OPTIONS, "first": 5, "last": 5})
		self.assertEqual(read, {"error": "range", "page_count": 4})

	def test_long_text_is_cut(self):
		read = pdf_worker.read(text_pdf("x" * 3000), **OPTIONS)
		self.assertEqual((len(read["pages"][0]["text"]), read["truncated"]), (1000, True))

	def test_damaged_and_locked(self):
		self.assertEqual(pdf_worker.read(b"not a pdf", **OPTIONS), {"error": "unreadable"})
		self.assertEqual(pdf_worker.read(locked_pdf(), **OPTIONS), {"error": "password"})

	def test_the_time_limit(self):
		start = time.monotonic()
		self.assertEqual(pdf_worker.read(text_pdf("x"), seconds=0.01, **OPTIONS), {"error": "limit"})
		self.assertLess(time.monotonic() - start, 5)

	@unittest.skipUnless(sys.platform == "linux", "only Linux holds the memory limit")
	def test_the_memory_limit(self):
		big = scan_pdf(size=(9000, 9000))  # 243 MB once unpacked
		self.assertEqual(len(pdf_worker.read(big, **OPTIONS)["images"]), 1)
		self.assertEqual(pdf_worker.read(big, memory=200 * 1024 * 1024, **OPTIONS), {"error": "limit"})

	def test_the_user_gets_a_clear_message(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.db.rollback)
		name = _attach("bill.pdf", text_pdf("Invoice")).name
		for error, message in {
			"limit": "too much memory or time",
			"password": "password protected",
			"unreadable": "could not be read",
		}.items():
			with patch.object(pdf_worker, "read", return_value={"error": error}):
				with self.assertRaisesRegex(ToolError, message):
					call_tool("read_attachment", {"file": name})

	def test_a_scan_reaches_the_model(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.db.rollback)
		res = call_tool("read_attachment", {"file": _attach("scan.pdf", scan_pdf(2)).name})
		self.assertTrue(res["scanned"])
		self.assertEqual([c["type"] for c in res["_content"]], ["image", "image"])
