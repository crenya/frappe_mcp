"""Audit helpers for write tools: MCP Request Log rows and timeline comments."""

import json

import frappe

MAX_FIELD = 140
MAX_TEXT = 2000


def _truncate(text, limit):
	text = str(text)
	return text if len(text) <= limit else text[: limit - 3] + "..."


def log_write(tool, doctype, name, method, args, result, status, error=None) -> None:
	"""Insert an MCP Request Log row for a write attempt. Never raises."""
	try:
		frappe.db.savepoint("frappe_mcp_audit")
	except Exception:
		return
	try:
		frappe.get_doc(
			{
				"doctype": "MCP Request Log",
				"user": frappe.session.user,
				"method": "tools/call",
				"tool": _truncate(tool, MAX_FIELD),
				"reference_doctype": _truncate(doctype, MAX_FIELD) if doctype else None,
				"reference_name": _truncate(name, MAX_FIELD) if name else None,
				"action_method": _truncate(method, MAX_FIELD) if method else None,
				"arguments": _truncate(json.dumps(args, default=str, ensure_ascii=False), MAX_TEXT),
				"result": _truncate(json.dumps(result, default=str, ensure_ascii=False), MAX_TEXT)
				if result is not None
				else None,
				"status": status,
				"error": _truncate(error, MAX_TEXT) if error else None,
			}
		).insert(ignore_permissions=True)
	except Exception:
		try:
			frappe.db.rollback(save_point="frappe_mcp_audit")
		except Exception:
			pass


def comment(doc, action: str) -> None:
	"""Add an Info timeline comment to `doc`. Never raises."""
	try:
		doc.add_comment("Info", f"{action} via Claude (MCP) by {frappe.session.user}")
	except Exception:
		pass
