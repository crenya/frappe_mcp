"""Read files attached to documents: PDF text (or the scans of an image-only PDF), images,
spreadsheets and text files, so the assistant can turn a supplier invoice or a customer PO into a
draft document.

A file is readable when it is attached to a document the user may read (and whose DocType is not
blocked), or when the user uploaded it. Images are returned as MCP image content; everything else
as text.
"""

import base64
import csv
import io
import os

import frappe
from frappe import _

from frappe_mcp.guards import ToolError, check_doctype
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import READ_ANNOTATIONS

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
		content = doc.get_content()
	except (FileNotFoundError, IsADirectoryError):
		raise ToolError(_("{0} is missing from the file storage").format(doc.file_name))
	if isinstance(content, str):
		content = content.encode()
	if len(content) > MAX_FILE_BYTES:
		raise ToolError(_("File is larger than {0} MB").format(MAX_FILE_BYTES // (1024 * 1024)))
	return doc, content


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
}
