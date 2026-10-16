"""Audit helpers: MCP Request Log rows and timeline comments."""

import json

import frappe

MAX_FIELD = 140
MAX_TEXT = 2000


def truncate(text, limit=MAX_TEXT):
	text = str(text)
	return text if len(text) <= limit else text[: limit - 3] + "..."


def json_field(value, limit=MAX_TEXT):
	"""JSON-encode `value`; when too long store a still-valid JSON preview object."""
	text = json.dumps(value, default=str, ensure_ascii=False)
	if len(text) <= limit:
		return text
	preview = text[: max(0, limit - 60)]
	return json.dumps({"truncated": True, "preview": preview}, ensure_ascii=False)


def _log_failure():
	try:
		frappe.log_error(title="frappe_mcp audit failure")
	except Exception:
		pass


def _insert(**fields):
	for key in ("method", "tool", "reference_doctype", "reference_name", "action_method"):
		if fields.get(key):
			fields[key] = truncate(fields[key], MAX_FIELD)
	for key in ("error", "result"):
		if fields.get(key):
			fields[key] = truncate(fields[key])
	frappe.get_doc({"doctype": "MCP Request Log", **fields}).insert(ignore_permissions=True)


def insert_log(**fields) -> None:
	"""Insert an MCP Request Log row under a savepoint. Never raises; leaves frappe.message_log untouched."""
	messages = list(frappe.local.message_log)
	try:
		frappe.db.savepoint("frappe_mcp_log")
	except Exception:
		return
	try:
		_insert(**fields)
	except Exception:
		try:
			frappe.db.rollback(save_point="frappe_mcp_log")
		except Exception:
			pass
		_log_failure()
	finally:
		frappe.local.message_log = messages


def log_write(tool, doctype, name, method, args, result, status, error=None) -> None:
	"""Log a write attempt to MCP Request Log. Never raises.

	Callers that log a failure must first roll back the tool's changes (or have wrapped the tool
	work in a savepoint and rolled back to it) and only then call this, so the log row survives.
	"""
	insert_log(
		user=frappe.session.user,
		method="tools/call",
		tool=tool,
		reference_doctype=doctype or None,
		reference_name=name or None,
		action_method=method or None,
		arguments=json_field(args),
		result=json_field(result) if result is not None else None,
		status=status,
		error=error or None,
	)


def comment(doc, action: str) -> None:
	"""Add an Info timeline comment to `doc`. Never raises."""
	messages = list(frappe.local.message_log)
	try:
		doc.add_comment("Info", f"{action} via Claude (MCP) by {frappe.session.user}")
	except Exception:
		_log_failure()
	finally:
		frappe.local.message_log = messages
