"""Read files attached to documents: PDF text (or the scans of an image-only PDF), images,
spreadsheets and text files, so the assistant can turn a supplier invoice or a customer PO into a
draft document. And attach files to documents.

A file is readable when it is attached to a document the user may read (and whose DocType is not
blocked), or when the user uploaded it. Images are returned as MCP image content; everything else
as text.

Attaching is a write: writes must be on in MCP Settings, the user needs write permission on the
document, and its DocType must not be write-blocked. The assistant cannot type a file's bytes, so a
file reaches the server in one of two ways: `attach_file` takes base64 from a client that holds the
bytes (a desktop app, a code sandbox), and `create_upload_link` returns a one-time link the client
posts the file to (`upload` below), for larger files.
"""

import base64
import binascii
import csv
import io
import os
import secrets

import frappe
from frappe import _

from frappe_mcp import audit
from frappe_mcp.guards import ToolError, check_doctype, check_write_access
from frappe_mcp.settings import get_settings
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import READ_ANNOTATIONS, WRITE_ANNOTATIONS, _check_doctype, _load, _run

MAX_FILE_BYTES = 15 * 1024 * 1024
MAX_TEXT_CHARS = 100_000
MAX_PDF_PAGES = 30
MAX_IMAGES = 5
MAX_IMAGE_SIDE = 2000
MAX_SHEET_ROWS = 500
IMAGE_TYPES = {
	".png": "image/png",
	".jpg": "image/jpeg",
	".jpeg": "image/jpeg",
	".gif": "image/gif",
	".webp": "image/webp",
}
TEXT_TYPES = {".txt", ".csv", ".tsv", ".json", ".xml", ".md", ".html", ".htm", ".eml"}
# below this many characters a PDF is treated as scanned (no text layer)
MIN_PDF_TEXT = 20
MAX_FILE_NAME = 140
UPLOAD_TTL = 15 * 60
UPLOAD_KEY = "frappe_mcp:upload:"


def _check_document(doctype, name):
	meta = check_doctype(doctype)
	if not isinstance(name, str) or not frappe.db.exists(meta.name, name):
		raise ToolError(_("{0} {1} not found").format(meta.name, name))
	if not frappe.has_permission(meta.name, "read", name):
		raise ToolError(_("No permission to read {0} {1}").format(meta.name, name))
	return meta.name


def list_attachments(*, doctype, name):
	doctype = _check_document(doctype, name)
	files = frappe.get_all(
		"File",
		filters={"attached_to_doctype": doctype, "attached_to_name": name, "is_folder": 0},
		fields=["name", "file_name", "file_size", "is_private", "creation", "owner"],
		order_by="creation desc",
	)
	return jsonable({"doctype": doctype, "name": name, "files": files})


def _load_file(file):
	if not isinstance(file, str) or not frappe.db.exists("File", file):
		raise ToolError(_("File {0} not found; use list_attachments to get the file ID").format(file))
	doc = frappe.get_doc("File", file)
	if doc.is_folder:
		raise ToolError(_("{0} is a folder").format(file))
	if doc.attached_to_doctype and doc.attached_to_name:
		_check_document(doc.attached_to_doctype, doc.attached_to_name)
	elif doc.owner != frappe.session.user:
		raise ToolError(_("No permission to read file {0}").format(file))
	if doc.file_url and doc.file_url.startswith(("http://", "https://")):
		raise ToolError(_("{0} is a link to an external file and cannot be read").format(doc.file_name))
	if (doc.file_size or 0) > MAX_FILE_BYTES:
		raise ToolError(_("File is larger than {0} MB").format(MAX_FILE_BYTES // (1024 * 1024)))
	try:
		content = _raw_bytes(doc)
	except (FileNotFoundError, IsADirectoryError):
		raise ToolError(_("{0} is missing from the file storage").format(doc.file_name))
	if len(content) > MAX_FILE_BYTES:
		raise ToolError(_("File is larger than {0} MB").format(MAX_FILE_BYTES // (1024 * 1024)))
	return doc, content


def _raw_bytes(doc):
	"""The stored file exactly as saved. File.get_content() may decode it as text (Frappe v16 tries
	fallback encodings such as windows-1252, which turn a PDF or photo into a string), and encoding
	that string back would corrupt the bytes."""
	doc.validate_file_path()
	with open(doc.get_full_path(), "rb") as f:
		return f.read()


def _page_range(pages, count):
	if not pages:
		return list(range(min(count, MAX_PDF_PAGES)))
	try:
		start, _sep, end = str(pages).partition("-")
		first, last = int(start), int(end or start)
	except ValueError:
		raise ToolError(_("pages must look like '3' or '2-5'"))
	if first < 1 or last < first or first > count:
		raise ToolError(_("pages out of range: the PDF has {0} page(s)").format(count))
	last = min(last, count, first + MAX_PDF_PAGES - 1)
	return list(range(first - 1, last))


def _image_block(data, mime):
	"""An MCP image content block, scaled down (and re-encoded as JPEG) when large."""
	from PIL import Image

	try:
		with Image.open(io.BytesIO(data)) as img:
			if max(img.size) > MAX_IMAGE_SIDE or len(data) > 1024 * 1024:
				img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
				out = io.BytesIO()
				img.convert("RGB").save(out, format="JPEG", quality=85)
				data, mime = out.getvalue(), "image/jpeg"
	except Exception:
		raise ToolError(_("The image could not be read"))
	return {"type": "image", "data": base64.b64encode(data).decode(), "mimeType": mime}


def _read_pdf(content, pages):
	from pypdf import PdfReader

	try:
		reader = PdfReader(io.BytesIO(content))
		if reader.is_encrypted and not reader.decrypt(""):
			raise ToolError(_("The PDF is password protected"))
		count = len(reader.pages)
	except ToolError:
		raise
	except Exception:
		raise ToolError(_("The PDF could not be read"))

	selected = _page_range(pages, count)
	texts, used = [], 0
	for i in selected:
		try:
			text = reader.pages[i].extract_text() or ""
		except Exception:
			text = ""
		text = text[: max(0, MAX_TEXT_CHARS - used)]
		used += len(text)
		texts.append({"page": i + 1, "text": text})
	result = {"kind": "pdf", "page_count": count, "pages": texts, "truncated": used >= MAX_TEXT_CHARS}

	if sum(len(t["text"].strip()) for t in texts) < MIN_PDF_TEXT:
		# scanned PDF: hand over the page scans for the model to read
		images = []
		for i in selected:
			for image in reader.pages[i].images:
				if len(images) >= MAX_IMAGES:
					break
				mime = IMAGE_TYPES.get(os.path.splitext(image.name or "")[1].lower(), "image/png")
				try:
					images.append(_image_block(image.data, mime))
				except ToolError:
					continue
		result["scanned"] = True
		result["note"] = (
			_("No text layer: the page scans are attached as images ({0}).").format(len(images))
			if images
			else _("No text layer and no page images could be extracted.")
		)
		if images:
			result["_content"] = images
	return result


def _read_sheet(content, sheet):
	from openpyxl import load_workbook

	try:
		wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
	except Exception:
		raise ToolError(_("The spreadsheet could not be read"))
	try:
		names = wb.sheetnames
		if sheet and sheet not in names:
			raise ToolError(_("Sheet {0} not found; sheets: {1}").format(sheet, ", ".join(names)))
		ws = wb[sheet or names[0]]
		rows, truncated = [], False
		for row in ws.iter_rows(values_only=True):
			if len(rows) >= MAX_SHEET_ROWS:
				truncated = True
				break
			rows.append(list(row))
	finally:
		wb.close()
	return {"kind": "spreadsheet", "sheets": names, "sheet": ws.title, "rows": rows, "truncated": truncated}


def _read_text(content, ext):
	text = content.decode("utf-8", errors="replace")
	result = {"kind": "text", "truncated": len(text) > MAX_TEXT_CHARS}
	text = text[:MAX_TEXT_CHARS]
	if ext in (".csv", ".tsv"):
		delimiter = "\t" if ext == ".tsv" else ","
		rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
		result.update(
			kind="table",
			rows=rows[:MAX_SHEET_ROWS],
			truncated=result["truncated"] or len(rows) > MAX_SHEET_ROWS,
		)
	else:
		result["text"] = text
	return result


def read_attachment(*, file, pages=None, sheet=None):
	doc, content = _load_file(file)
	ext = os.path.splitext(doc.file_name or doc.file_url or "")[1].lower()
	if ext == ".pdf":
		result = _read_pdf(content, pages)
	elif ext in IMAGE_TYPES:
		result = {"kind": "image", "_content": [_image_block(content, IMAGE_TYPES[ext])]}
	elif ext in (".xlsx", ".xlsm"):
		result = _read_sheet(content, sheet)
	elif ext in TEXT_TYPES:
		result = _read_text(content, ext)
	else:
		raise ToolError(
			_("Cannot read {0} files; supported: PDF, images, XLSX, CSV and text").format(ext or "these")
		)
	images = result.pop("_content", None)
	result = jsonable(
		{
			"file": doc.name,
			"file_name": doc.file_name,
			"attached_to": [doc.attached_to_doctype, doc.attached_to_name] if doc.attached_to_name else None,
			**result,
		}
	)
	if images:
		result["_content"] = images
	return result


# ---------------------------------------------------------------- attaching


def _attach_target(doctype, name):
	"""The document to attach to, after the write checks (blocklist, write permission)."""
	meta = _check_doctype(doctype, "write")
	return _load(meta, name, "write")


def _file_name(file_name):
	if not isinstance(file_name, str):
		raise ToolError(_("file_name must be a string like 'invoice-1042.pdf'"))
	clean = os.path.basename(file_name.replace("\\", "/")).strip()
	if not clean or clean.startswith(".") or len(clean) > MAX_FILE_NAME:
		raise ToolError(_("file_name must be a plain file name like 'invoice-1042.pdf'"))
	return clean


def _save_file(doc, file_name, content, is_private):
	if not content:
		raise ToolError(_("The file is empty"))
	if len(content) > MAX_FILE_BYTES:
		raise ToolError(_("File is larger than {0} MB").format(MAX_FILE_BYTES // (1024 * 1024)))
	# File checks the site's allowed extensions and max file size on insert
	file = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": file_name,
			"attached_to_doctype": doc.doctype,
			"attached_to_name": doc.name,
			"is_private": 1 if is_private else 0,
			"content": content,
		}
	)
	try:
		file.insert()
	except frappe.ValidationError:
		raise
	except Exception as e:
		# Frappe opens PDFs to check them; a damaged one fails inside pypdf
		if type(e).__module__.startswith("pypdf"):
			raise ToolError(_("{0} is not a readable PDF").format(file_name)) from None
		raise
	return file


def _attach(tool, doctype, name, file_name, is_private, content):
	"""Attach `content` under the write rules, with audit log and timeline comment."""

	def work():
		doc = _attach_target(doctype, name)
		file = _save_file(doc, clean_name, content, is_private)
		result = jsonable(
			{
				"file": file.name,
				"file_name": file.file_name,
				"file_size": file.file_size,
				"is_private": file.is_private,
				"doctype": doc.doctype,
				"name": doc.name,
			}
		)
		return doc, _("Attached {0}").format(file.file_name), result

	clean_name = _file_name(file_name)
	logged = {"doctype": doctype, "name": name, "file_name": clean_name, "bytes": len(content or b"")}
	return _run(
		tool,
		{"doctype": doctype, "name": name},
		work,
		logged_args=logged,
		summarize=lambda r: (r["doctype"], r["name"], {"file": r["file"], "file_name": r["file_name"]}),
	)


def _decode(content_base64):
	if not isinstance(content_base64, str) or not content_base64.strip():
		raise ToolError(_("content_base64 must be the file's bytes, base64-encoded"))
	data = content_base64.strip()
	if data.startswith("data:") and "," in data:
		data = data.split(",", 1)[1]  # a data: URL
	if len(data) > MAX_FILE_BYTES * 4 // 3 + 4:
		raise ToolError(_("File is larger than {0} MB").format(MAX_FILE_BYTES // (1024 * 1024)))
	try:
		return base64.b64decode("".join(data.split()), validate=True)
	except (binascii.Error, ValueError):
		raise ToolError(_("content_base64 is not valid base64")) from None


def attach_file(*, doctype, name, file_name, content_base64, is_private=True):
	content = _decode(content_base64)
	return _attach("attach_file", doctype, name, file_name, is_private, content)


def create_upload_link(*, doctype, name, file_name, is_private=True):
	# check now, so the assistant hears a refusal before it uploads anything; upload() checks again
	check_write_access()
	doc = _attach_target(doctype, name)
	clean_name = _file_name(file_name)
	token = secrets.token_urlsafe(32)
	frappe.cache.set_value(
		UPLOAD_KEY + token,
		{
			"user": frappe.session.user,
			"doctype": doc.doctype,
			"name": doc.name,
			"file_name": clean_name,
			"is_private": bool(is_private),
		},
		expires_in_sec=UPLOAD_TTL,
	)
	url = frappe.utils.get_url(f"/api/method/frappe_mcp.attachments.upload?token={token}")
	return {
		"upload_url": url,
		"expires_in_seconds": UPLOAD_TTL,
		"single_use": True,
		"command": f"curl -sS -X POST -H 'Content-Type: application/octet-stream' --data-binary @'<path to {clean_name}>' '{url}'",
		"next": _(
			"Run the command where the file is (your code sandbox or this computer). The answer "
			"names the new File; list_attachments shows it. If the site cannot be reached from "
			"there, tell the user to attach the file in the ERPNext form instead."
		),
	}


# The link's token is the credential (single use, 15 minutes, made by an authorised user's
# create_upload_link call); the upload then runs as that user, under every write check again.
# nosemgrep: frappe-semgrep-rules.rules.security.guest-whitelisted-method
@frappe.whitelist(allow_guest=True, methods=["POST", "PUT"])
def upload(token=None):
	key = UPLOAD_KEY + (token if isinstance(token, str) else "")
	ticket = frappe.cache.get_value(key) if token else None
	# delete before use, so a link works once even when two uploads race
	if not ticket or not frappe.cache.delete(frappe.cache.make_key(key)):
		frappe.throw(_("This upload link is invalid, used or expired"), frappe.PermissionError)

	request = frappe.request
	sent = request.files.get("file") if request.files else None
	content = sent.read() if sent else request.get_data(cache=False)

	from frappe_mcp.api import _check_access, _Denied

	previous = frappe.session.user
	frappe.set_user(ticket["user"])
	try:
		try:
			_check_access(get_settings(), ticket["user"])
		except _Denied as e:
			frappe.throw(e.message, frappe.PermissionError)
		try:
			return _attach(
				"upload_link",
				ticket["doctype"],
				ticket["name"],
				ticket["file_name"],
				ticket["is_private"],
				content,
			)
		except ToolError as e:
			frappe.throw(str(e), frappe.ValidationError)
	finally:
		frappe.set_user(previous)


_ATTACH_INPUT = {
	"doctype": {"type": "string", "description": "Exact DocType name, e.g. 'Purchase Invoice'"},
	"name": {"type": "string", "description": "Exact document name (ID)"},
	"file_name": {"type": "string", "description": "File name with extension, e.g. 'INV-1042.pdf'"},
	"is_private": {"type": "boolean", "description": "Private file (default true)"},
}

ATTACHMENT_TOOLS = {
	"list_attachments": {
		"func": list_attachments,
		"annotations": READ_ANNOTATIONS,
		"title": "List Attachments",
		"description": "List the files attached to a document (file ID, name, size).",
		"inputSchema": schema(
			{"doctype": {"type": "string"}, "name": {"type": "string"}},
			["doctype", "name"],
		),
	},
	"read_attachment": {
		"func": read_attachment,
		"annotations": READ_ANNOTATIONS,
		"title": "Read Attachment",
		"description": (
			"Read a file attached to a document, by file ID from list_attachments: PDF text per page "
			"(scanned PDFs come back as page images), images (returned as images to look at), XLSX rows, "
			"CSV and text. Use it to read supplier invoices, customer POs and price lists."
		),
		"inputSchema": schema(
			{
				"file": {"type": "string", "description": "File ID (name) from list_attachments"},
				"pages": {
					"type": "string",
					"description": "PDF pages, e.g. '1' or '2-4'; default the first 30",
				},
				"sheet": {"type": "string", "description": "Spreadsheet sheet name; default the first"},
			},
			["file"],
		),
	},
	"attach_file": {
		"func": attach_file,
		"annotations": WRITE_ANNOTATIONS,
		"title": "Attach File",
		"description": (
			"Attach a file to a document, sent as base64 (up to 15 MB). Only when you hold the file's "
			"bytes (for example in a code sandbox, or a client app that passes them); never type or "
			"guess base64. For a file you can only see, or a large one, use create_upload_link."
		),
		"inputSchema": schema(
			{
				**_ATTACH_INPUT,
				"content_base64": {"type": "string", "description": "The file's bytes, base64-encoded"},
			},
			["doctype", "name", "file_name", "content_base64"],
		),
	},
	"create_upload_link": {
		"func": create_upload_link,
		"annotations": WRITE_ANNOTATIONS,
		"title": "Create Upload Link",
		"description": (
			"Get a one-time link (15 minutes) that attaches one file to a document, e.g. a supplier's "
			"bill PDF to its Purchase Invoice. Run the returned curl command where the file is (a "
			"code sandbox with the user's uploaded file, or the user's computer); the upload runs "
			"with the user's own write permission. One link per file."
		),
		"inputSchema": schema(_ATTACH_INPUT, ["doctype", "name", "file_name"]),
	},
}
