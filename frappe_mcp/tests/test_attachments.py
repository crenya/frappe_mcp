import base64
import io

import frappe
from frappe.tests.utils import FrappeTestCase
from openpyxl import Workbook
from PIL import Image

from frappe_mcp.guards import ToolError
from frappe_mcp.tests.test_api import _json, _rpc
from frappe_mcp.tools import call_tool

OTHER_USER = "mcp_attach_other@example.com"


def text_pdf(text):
	"""A minimal one-page PDF with a text layer (no PDF writer library needed)."""
	stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
	objects = [
		b"<< /Type /Catalog /Pages 2 0 R >>",
		b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
		b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
		b"/Resources << /Font << /F1 5 0 R >> >> >>",
		b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
		b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
	]
	out = io.BytesIO()
	out.write(b"%PDF-1.4\n")
	offsets = []
	for i, body in enumerate(objects, 1):
		offsets.append(out.tell())
		out.write(b"%d 0 obj\n" % i + body + b"\nendobj\n")
	xref = out.tell()
	out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
	for offset in offsets:
		out.write(b"%010d 00000 n \n" % offset)
	out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref))
	return out.getvalue()


def png(size=(40, 30)):
	out = io.BytesIO()
	Image.new("RGB", size, (200, 20, 20)).save(out, format="PNG")
	return out.getvalue()


def xlsx():
	wb = Workbook()
	ws = wb.active
	ws.title = "Prices"
	ws.append(["item", "rate"])
	ws.append(["Bolt", 2.5])
	out = io.BytesIO()
	wb.save(out)
	return out.getvalue()


def _attach(file_name, content, doctype=None, name=None):
	return frappe.get_doc(
		{
			"doctype": "File",
			"file_name": file_name,
			"content": content,
			"attached_to_doctype": doctype,
			"attached_to_name": name,
			"is_private": 1,
		}
	).insert(ignore_permissions=True)


class TestAttachments(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.db.rollback)
		self.addCleanup(frappe.set_user, "Administrator")
		self.todo = frappe.get_doc({"doctype": "ToDo", "description": "_mcp attachments"}).insert()
		self.files = {
			name: _attach(name, content, "ToDo", self.todo.name).name
			for name, content in (
				("invoice.pdf", text_pdf("Invoice INV-42 total 118.00")),
				("photo.png", png()),
				("prices.xlsx", xlsx()),
				("lines.csv", b"item,qty\nBolt,3\n"),
				("notes.txt", b"Deliver by Friday"),
				("archive.zip", b"PK\x03\x04"),
			)
		}

	def test_list_attachments(self):
		files = call_tool("list_attachments", {"doctype": "ToDo", "name": self.todo.name})["files"]
		self.assertEqual({f["file_name"] for f in files}, set(self.files))

	def test_read_pdf_text(self):
		res = call_tool("read_attachment", {"file": self.files["invoice.pdf"]})
		self.assertEqual(res["kind"], "pdf")
		self.assertEqual(res["page_count"], 1)
		self.assertIn("INV-42", res["pages"][0]["text"])
		self.assertNotIn("_content", res)
		with self.assertRaisesRegex(ToolError, "out of range"):
			call_tool("read_attachment", {"file": self.files["invoice.pdf"], "pages": "3"})

	def test_read_image_returns_image_content(self):
		res = call_tool("read_attachment", {"file": self.files["photo.png"]})
		block = res["_content"][0]
		self.assertEqual((block["type"], block["mimeType"]), ("image", "image/png"))
		self.assertTrue(base64.b64decode(block["data"]).startswith(b"\x89PNG"))

	def test_large_image_is_scaled(self):
		name = _attach("big.png", png((3000, 1000)), "ToDo", self.todo.name).name
		block = call_tool("read_attachment", {"file": name})["_content"][0]
		self.assertEqual(block["mimeType"], "image/jpeg")
		with Image.open(io.BytesIO(base64.b64decode(block["data"]))) as img:
			self.assertLessEqual(max(img.size), 2000)

	def test_read_sheet_csv_text(self):
		sheet = call_tool("read_attachment", {"file": self.files["prices.xlsx"]})
		self.assertEqual((sheet["sheet"], sheet["rows"]), ("Prices", [["item", "rate"], ["Bolt", 2.5]]))
		with self.assertRaisesRegex(ToolError, "Sheet Nope not found"):
			call_tool("read_attachment", {"file": self.files["prices.xlsx"], "sheet": "Nope"})
		self.assertEqual(
			call_tool("read_attachment", {"file": self.files["lines.csv"]})["rows"][1], ["Bolt", "3"]
		)
		self.assertEqual(
			call_tool("read_attachment", {"file": self.files["notes.txt"]})["text"], "Deliver by Friday"
		)

	def test_unsupported_and_unknown(self):
		with self.assertRaisesRegex(ToolError, "Cannot read .zip"):
			call_tool("read_attachment", {"file": self.files["archive.zip"]})
		with self.assertRaisesRegex(ToolError, "not found"):
			call_tool("read_attachment", {"file": "_nope"})

	def test_permission_follows_the_document(self):
		if not frappe.db.exists("User", OTHER_USER):
			frappe.get_doc(
				{"doctype": "User", "email": OTHER_USER, "first_name": "Other", "send_welcome_email": 0}
			).insert()
		own = _attach("mine.txt", b"mine").name
		frappe.db.set_value("File", own, "owner", OTHER_USER)
		frappe.set_user(OTHER_USER)
		with self.assertRaises(ToolError):
			call_tool("read_attachment", {"file": self.files["notes.txt"]})  # ToDo of Administrator
		self.assertEqual(call_tool("read_attachment", {"file": own})["text"], "mine")
		frappe.set_user("Administrator")
		with self.assertRaisesRegex(ToolError, "No permission"):
			call_tool("read_attachment", {"file": own})  # unattached file of another user

	def test_blocked_doctype_refused(self):
		user = frappe.get_doc("User", "Administrator")
		name = _attach("u.txt", b"secret", "User", user.name).name
		with self.assertRaisesRegex(ToolError, "not available"):
			call_tool("read_attachment", {"file": name})

	def test_image_content_over_mcp(self):
		res = _json(
			_rpc("tools/call", {"name": "read_attachment", "arguments": {"file": self.files["photo.png"]}})
		)
		content = res["result"]["content"]
		self.assertEqual([c["type"] for c in content], ["text", "image"])
		self.assertNotIn("_content", res["result"]["structuredContent"])
