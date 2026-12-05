"""How an answer was worked out, from the site itself: the DocType, the user's filters in words,
whether drafts were left out, when it was read, how many rows were shown of how many, and the
ERPNext list with the same filters. The app shows it under the answer's chart or table, so the
numbers can be checked against the records rather than taken on trust."""

import json
from urllib.parse import urlencode

import frappe
from frappe.utils import now_datetime

OPERATORS = {
	"=": "is",
	"!=": "is not",
	">": "after",
	"<": "before",
	">=": "from",
	"<=": "up to",
	"like": "contains",
	"not like": "does not contain",
	"in": "is one of",
	"not in": "is not one of",
	"between": "between",
	"is": "is",
}


def _rows(filters):
	if not filters:
		return []
	if isinstance(filters, dict):
		return [[k, *v] if isinstance(v, list) else [k, "=", v] for k, v in filters.items()]
	return [list(f) for f in filters]


def _words(meta, row) -> str:
	*table, field, op, value = row
	m = frappe.get_meta(table[0]) if table and table[0] != meta.name else meta
	label = (
		m.get_label(field)
		if m.get_field(field) or field in ("name", "owner", "creation", "modified")
		else field
	)
	if field == "docstatus":
		return {0: "drafts only", 1: "submitted only", 2: "cancelled only"}.get(value, f"status {value}")
	if isinstance(value, list | tuple):
		value = " and ".join(map(str, value)) if op == "between" else ", ".join(map(str, value))
	if op == "is":
		return f"{label} {'is set' if value == 'set' else 'is not set'}"
	return f"{label} {OPERATORS.get(op, op)} {value}"


def _list_url(meta, rows) -> str:
	params = {}
	for row in rows:
		if len(row) != 3:  # a child-table filter has no list-view form
			continue
		field, op, value = row
		params[field] = value if op == "=" else json.dumps([op, value], default=str)
	route = "/app/" + meta.name.lower().replace(" ", "-")
	return route + ("?" + urlencode(params) if params else "")


def answer_basis(meta, filters, *, shown=None, total=None) -> dict:
	"""The basis for an answer over `meta` with the user's `filters` (before the assistant's own
	reference filters are added, so only what the user asked for is described)."""
	rows = _rows(filters)
	basis = {
		"doctype": meta.name,
		"filters": [_words(meta, r) for r in rows],
		"submitted_only": any(r[-3] == "docstatus" and r[-2] == "=" and r[-1] == 1 for r in rows),
		"as_of": now_datetime().strftime("%Y-%m-%d %H:%M"),
		"open": _list_url(meta, rows),
	}
	if shown is not None:
		basis["shown"] = shown
	if total is not None:
		basis["total"] = total
	return basis
