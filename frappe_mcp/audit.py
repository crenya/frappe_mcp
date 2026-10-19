"""Audit helpers: MCP Request Log rows and timeline comments."""

import json
import re

import frappe

from frappe_mcp.utils import parse_json_container

MAX_FIELD = 140
MAX_TEXT = 2000
SECRET_KEY_RE = re.compile(r"password|secret|token|api_key|private_key", re.IGNORECASE)
REDACTED = "<redacted>"


def truncate(text, limit=MAX_TEXT):
	text = str(text)
	return text if len(text) <= limit else text[: limit - 3] + "..."


def json_field(value, limit=MAX_TEXT):
	"""JSON-encode `value`; when too long store a still-valid JSON preview object of at most `limit`
	characters (the preview is shortened until its own encoding, escapes included, fits)."""
	text = json.dumps(value, default=str, ensure_ascii=False)
	if len(text) <= limit:
		return text
	size = max(0, limit - 40)
	while True:
		wrapped = json.dumps({"truncated": True, "preview": text[:size]}, ensure_ascii=False)
		if len(wrapped) <= limit or size == 0:
			return wrapped
		size = max(0, size - max(1, (len(wrapped) - limit + 1) // 2))


def redact(value, depth=0):
	"""Copy of `value` with the values of secret-like keys replaced, also inside strings that hold a
	JSON object / array (re-encoded) and in nested dicts and lists."""
	if depth > 20:
		return REDACTED
	if isinstance(value, dict):
		return {
			k: (REDACTED if isinstance(k, str) and SECRET_KEY_RE.search(k) else redact(v, depth + 1))
			for k, v in value.items()
		}
	if isinstance(value, list | tuple):
		return [redact(v, depth + 1) for v in value]
	parsed = parse_json_container(value)
	if parsed is not None:
		cleaned = redact(parsed, depth + 1)
		return value if cleaned == parsed else json.dumps(cleaned, default=str, ensure_ascii=False)
	return value


def _log_failure():
	try:
		frappe.log_error(title="frappe_mcp audit failure")
	except Exception:
		pass


def _insert(**fields):
	for key in ("method", "tool", "reference_doctype", "reference_name", "action_method"):
		if fields.get(key):
			fields[key] = truncate(fields[key], MAX_FIELD)
	# `arguments` and `result` come from json_field, already capped and valid JSON: never cut them
	if fields.get("error"):
		fields["error"] = truncate(fields["error"])
	frappe.get_doc({"doctype": "MCP Request Log", **fields}).insert(ignore_permissions=True)


def insert_log(**fields) -> bool:
	"""Insert an MCP Request Log row under a savepoint and return whether it was stored.

	Never raises; leaves frappe.message_log untouched."""
	messages = list(frappe.local.message_log)
	try:
		frappe.db.savepoint("frappe_mcp_log")
	except Exception:
		return False
	try:
		_insert(**fields)
		return True
	except Exception:
		try:
			frappe.db.rollback(save_point="frappe_mcp_log")
		except Exception:
			pass
		_log_failure()
		return False
	finally:
		frappe.local.message_log = messages


def log_write(tool, doctype, name, method, args, result, status, error=None) -> None:
	"""Log a write attempt to MCP Request Log. Never raises.

	Callers that log a failure must first roll back the tool's changes (or have wrapped the tool
	work in a savepoint and rolled back to it) and only then call this, so the log row survives.
	"""
	# tells the endpoint this call already has its log row (else it writes the generic one)
	frappe.flags.frappe_mcp_write_logged = insert_log(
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
