import base64
import io
from urllib.parse import parse_qs, urlparse

import frappe
from frappe.tests.utils import FrappeTestCase
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from frappe_mcp import attachments
from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

OTHER_USER = "mcp_attach_other@example.com"


def _pdf():
	from pypdf import PdfWriter

	writer, out = PdfWriter(), io.BytesIO()
	writer.add_blank_page(width=200, height=200)
	writer.write(out)
	return out.getvalue()


PDF = _pdf()


def _b64(data):
	return base64.b64encode(data).decode()


def _stored(file_name):
	"""The stored bytes (File.get_content() may decode a PDF as text on Frappe v16)."""
	with open(frappe.get_doc("File", file_name).get_full_path(), "rb") as f:
		return f.read()


class TestAttach(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("User", OTHER_USER):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": OTHER_USER,
					"first_name": "Attach",
					"send_welcome_email": 0,
					"roles": [{"role": "Desk User" if frappe.db.exists("Role", "Desk User") else "Blogger"}],
				}
			).insert(ignore_permissions=True)

	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.set_user, "Administrator")
		self._allow_write(1)
		self.todo = frappe.get_doc({"doctype": "ToDo", "description": "attach test"}).insert()

	def _allow_write(self, value):
		settings = frappe.get_doc("MCP Settings")
		original = settings.allow_write
		settings.allow_write = value
		settings.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

		def restore():
			frappe.set_user("Administrator")
			doc = frappe.get_doc("MCP Settings")
			doc.allow_write = original
			doc.save()
			frappe.clear_document_cache("MCP Settings", "MCP Settings")

		self.addCleanup(restore)

	def _files(self):
		return frappe.get_all(
			"File",
			filters={"attached_to_doctype": "ToDo", "attached_to_name": self.todo.name},
			fields=["name", "file_name", "is_private"],
		)

	def _post(self, url, data, content_type="application/octet-stream"):
		"""Call the upload endpoint as a guest request carrying `data`."""
		token = parse_qs(urlparse(url).query)["token"][0]
		previous = getattr(frappe.local, "request", None)
		options = {"content_type": content_type} if content_type else {}
		builder = EnvironBuilder(method="POST", data=data, **options)
		frappe.local.request = Request(builder.get_environ())
		frappe.set_user("Guest")
		try:
			return attachments.upload(token=token)
		finally:
			frappe.local.request = previous
			frappe.set_user("Administrator")

	def test_attach_file_base64(self):
		result = call_tool(
			"attach_file",
			{"doctype": "ToDo", "name": self.todo.name, "file_name": "bill.pdf", "content_base64": _b64(PDF)},
		)
		self.assertEqual(result["file_name"], "bill.pdf")
		self.assertEqual(result["is_private"], 1)
		files = self._files()
		self.assertEqual([f.name for f in files], [result["file"]])
		self.assertEqual(_stored(result["file"]), PDF)
		log = frappe.get_all(
			"MCP Request Log",
			filters={"tool": "attach_file", "reference_name": self.todo.name},
			fields=["status", "arguments"],
		)
		self.assertEqual(log[0].status, "Success")
		self.assertNotIn(_b64(PDF), log[0].arguments)

	def test_data_url_and_bad_input(self):
		call_tool(
			"attach_file",
			{
				"doctype": "ToDo",
				"name": self.todo.name,
				"file_name": "note.txt",
				"content_base64": "data:text/plain;base64," + _b64(b"hello"),
			},
		)
		self.assertEqual([f.file_name for f in self._files()], ["note.txt"])
		for name, content, error in (
			("x.pdf", "not base64!!", "not valid base64"),
			("x.pdf", "   ", "base64-encoded"),
			("../../etc/x.pdf", _b64(PDF), None),
			(".htaccess", _b64(PDF), "plain file name"),
			("broken.pdf", _b64(b"%PDF-1.4 cut short"), "not a readable PDF"),
		):
			args = {"doctype": "ToDo", "name": self.todo.name, "file_name": name, "content_base64": content}
			if error is None:
				# a path is cut to its file name, never written outside the file store
				result = call_tool("attach_file", args)
				self.assertEqual(result["file_name"], "x.pdf")
				continue
			with self.assertRaisesRegex(ToolError, error, msg=name):
				call_tool("attach_file", args)

	def test_refused_without_writes_or_permission(self):
		args = {"doctype": "ToDo", "name": self.todo.name, "file_name": "a.pdf", "content_base64": _b64(PDF)}
		self._allow_write(0)
		for tool in ("attach_file", "create_upload_link"):
			with self.assertRaisesRegex(ToolError, "Write access is disabled", msg=tool):
				call_tool(
					tool, {k: v for k, v in args.items() if tool == "attach_file" or k != "content_base64"}
				)
		self._allow_write(1)
		frappe.set_user(OTHER_USER)  # not the ToDo's owner: may not change it
		for tool in ("attach_file", "create_upload_link"):
			# refused by the document's permission, or earlier when writes need a role this user lacks
			with self.assertRaisesRegex(ToolError, "No permission|not allowed to make changes", msg=tool):
				call_tool(
					tool, {k: v for k, v in args.items() if tool == "attach_file" or k != "content_base64"}
				)
		frappe.set_user("Administrator")
		self.assertEqual(self._files(), [])

	def test_write_blocked_doctype_refused(self):
		with self.assertRaisesRegex(ToolError, "cannot be changed"):
			call_tool(
				"create_upload_link",
				{"doctype": "System Settings", "name": "System Settings", "file_name": "a.pdf"},
			)

	def test_upload_link_once(self):
		link = call_tool(
			"create_upload_link", {"doctype": "ToDo", "name": self.todo.name, "file_name": "INV-1.pdf"}
		)
		self.assertIn("curl", link["command"])
		result = self._post(link["upload_url"], PDF)
		self.assertEqual(result["file_name"], "INV-1.pdf")
		self.assertEqual(frappe.get_doc("File", result["file"]).owner, "Administrator")
		with self.assertRaises(frappe.PermissionError):
			self._post(link["upload_url"], PDF)  # used
		self.assertEqual(len(self._files()), 1)

	def test_upload_multipart_and_bad_token(self):
		link = call_tool(
			"create_upload_link", {"doctype": "ToDo", "name": self.todo.name, "file_name": "scan.pdf"}
		)
		result = self._post(link["upload_url"], {"file": (io.BytesIO(PDF), "scan.pdf")}, None)
		self.assertEqual(_stored(result["file"]), PDF)
		with self.assertRaises(frappe.PermissionError):
			self._post("https://x/?token=made-up", PDF)

	def test_upload_rechecks_writes(self):
		link = call_tool(
			"create_upload_link", {"doctype": "ToDo", "name": self.todo.name, "file_name": "late.pdf"}
		)
		self._allow_write(0)
		with self.assertRaisesRegex(frappe.ValidationError, "Write access is disabled"):
			self._post(link["upload_url"], PDF)
		self.assertEqual(self._files(), [])
