"""Input guards shared by every MCP tool.

Everything that reaches the database from a tool call passes through here first:
DocType names, field names, filters, ordering and limits are validated against the
DocType meta so that no raw SQL fragment supplied by the client is ever used.
"""

import re

import frappe
from frappe import _

from frappe_mcp.settings import MAX_ROWS_CAP, get_settings

DEFAULT_MAX_ROWS = 200

# standard columns present on every DocType table, with their fieldtypes
STANDARD_FIELDS = {
	"name": "Data",
	"owner": "Link",
	"creation": "Datetime",
	"modified": "Datetime",
	"modified_by": "Link",
	"docstatus": "Int",
	"idx": "Int",
}

# fieldtypes that have no column / are not data
NON_DATA_FIELDTYPES = {
	"Section Break",
	"Column Break",
	"Tab Break",
	"HTML",
	"Button",
	"Fold",
	"Heading",
	"Image",
	"Table",
	"Table MultiSelect",
}

TABLE_FIELDTYPES = {"Table", "Table MultiSelect"}

FILTER_OPERATORS = {
	"=",
	"!=",
	">",
	"<",
	">=",
	"<=",
	"like",
	"not like",
	"in",
	"not in",
	"between",
	"is",
}

FIELDNAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ORDER_BY_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)(?:\s+(asc|desc))?\s*$", re.IGNORECASE)


class ToolError(Exception):
	"""An error whose message is safe to return to the MCP client."""


def is_blocked(doctype: str) -> bool:
	settings = get_settings()
	return doctype in {row.document_type for row in settings.get("blocked_doctypes") or []}


def check_doctype(doctype, ptype: str = "read", allow_child: bool = False):
	"""Ensure `doctype` exists, is not blocked, is not a child table and the user has `ptype`.

	Returns the DocType meta.
	"""
	if not doctype or not isinstance(doctype, str) or not frappe.db.exists("DocType", doctype):
		raise ToolError(_("Unknown DocType: {0}").format(doctype))

	if is_blocked(doctype):
		raise ToolError(_("DocType {0} is not available to Claude").format(doctype))

	meta = frappe.get_meta(doctype)
	if meta.istable and not allow_child:
		parents = frappe.get_all(
			"DocField",
			filters={"fieldtype": ["in", list(TABLE_FIELDTYPES)], "options": doctype},
			pluck="parent",
			limit=5,
		)
		hint = _(" Query its parent instead: {0}").format(", ".join(parents)) if parents else ""
		raise ToolError(_("DocType {0} is a child table.").format(doctype) + hint)

	if not frappe.has_permission(doctype, ptype):
		raise ToolError(_("No permission to {0} {1}").format(ptype, doctype))

	return meta


def readable_permlevels(meta):
	if frappe.session.user == "Administrator":
		return None
	return set(meta.get_permlevel_access("read"))


def get_fieldtype(meta, fieldname, permlevels=None):
	"""Return the fieldtype of a queryable data field or raise ToolError."""
	if not isinstance(fieldname, str) or not FIELDNAME_RE.match(fieldname):
		raise ToolError(_("Invalid field name: {0}").format(repr(fieldname)))

	if fieldname in STANDARD_FIELDS:
		return STANDARD_FIELDS[fieldname]

	df = meta.get_field(fieldname)
	if not df or df.fieldtype in NON_DATA_FIELDTYPES or getattr(df, "is_virtual", 0):
		raise ToolError(_("Unknown field {0} in {1}").format(fieldname, meta.name))

	if df.fieldtype == "Password":
		raise ToolError(_("Field {0} is not available").format(fieldname))

	if permlevels is not None and (df.permlevel or 0) not in permlevels:
		raise ToolError(_("Field {0} is not available").format(fieldname))

	return df.fieldtype


def validate_fields(doctype, fields):
	"""Validate a list of plain field names against the DocType meta."""
	if fields is None:
		return None
	if not isinstance(fields, list | tuple):
		raise ToolError(_("fields must be a list of field names"))

	meta = frappe.get_meta(doctype)
	permlevels = readable_permlevels(meta)
	for fieldname in fields:
		get_fieldtype(meta, fieldname, permlevels)
	return list(fields)


def _normalise_operator(op):
	if not isinstance(op, str) or op.strip().lower() not in FILTER_OPERATORS:
		raise ToolError(
			_("Unsupported filter operator {0}. Allowed: {1}").format(
				repr(op), ", ".join(sorted(FILTER_OPERATORS))
			)
		)
	return op.strip().lower()


def _validate_value(op, value):
	scalar = str | int | float | bool | type(None)
	if isinstance(value, scalar):
		if op == "is" and value not in ("set", "not set"):
			raise ToolError(_("Operator 'is' accepts only 'set' or 'not set'"))
		return value
	if isinstance(value, list | tuple) and all(isinstance(v, scalar) for v in value):
		if op not in ("in", "not in", "between"):
			raise ToolError(_("A list value is only allowed with in, not in, between"))
		return list(value)
	raise ToolError(_("Invalid filter value: {0}").format(repr(value)))


def validate_filters(doctype, filters):
	"""Validate filters given as a dict or as a list of [field, op, value] / [doctype, field, op, value]."""
	if filters is None or filters == {} or filters == []:
		return filters or None

	meta = frappe.get_meta(doctype)
	permlevels = readable_permlevels(meta)

	if isinstance(filters, dict):
		out = {}
		for fieldname, value in filters.items():
			get_fieldtype(meta, fieldname, permlevels)
			if isinstance(value, list | tuple):
				if len(value) != 2:
					raise ToolError(_("Filter for {0} must be [operator, value]").format(fieldname))
				op = _normalise_operator(value[0])
				out[fieldname] = [op, _validate_value(op, value[1])]
			else:
				out[fieldname] = _validate_value("=", value)
		return out

	if isinstance(filters, list | tuple):
		out = []
		for item in filters:
			if not isinstance(item, list | tuple) or len(item) not in (3, 4):
				raise ToolError(_("Each filter must be [field, operator, value]"))
			if len(item) == 4:
				if item[0] != doctype:
					raise ToolError(_("Filters on child tables are not supported"))
				item = item[1:]
			fieldname, op, value = item
			get_fieldtype(meta, fieldname, permlevels)
			op = _normalise_operator(op)
			out.append([fieldname, op, _validate_value(op, value)])
		# keep the client's 4-element shape where it was used
		return [[doctype, *row] if len(orig) == 4 else row for orig, row in zip(filters, out, strict=True)]

	raise ToolError(_("filters must be an object or a list of [field, operator, value]"))


def parse_order_by(doctype, order_by, extra_allowed=None):
	"""Turn "<field> [asc|desc]" into a safe ORDER BY clause."""
	if order_by is None or order_by == "":
		return None
	if not isinstance(order_by, str):
		raise ToolError(_("order_by must be a string like 'modified desc'"))

	match = ORDER_BY_RE.match(order_by)
	if not match:
		raise ToolError(_("order_by must look like '<field> asc' or '<field> desc'"))

	fieldname, direction = match.group(1), (match.group(2) or "asc").lower()
	if not (extra_allowed and fieldname in extra_allowed):
		meta = frappe.get_meta(doctype)
		get_fieldtype(meta, fieldname, readable_permlevels(meta))
	return f"`{fieldname}` {direction}"


def max_rows() -> int:
	try:
		configured = int(get_settings().max_rows or DEFAULT_MAX_ROWS)
	except (TypeError, ValueError):
		configured = DEFAULT_MAX_ROWS
	return max(1, min(configured, MAX_ROWS_CAP))


def clamp_limit(limit) -> int:
	"""Clamp a requested row limit to [1, min(settings.max_rows, MAX_ROWS_CAP)]."""
	upper = max_rows()
	if isinstance(limit, bool) or limit is None:
		return upper
	try:
		limit = int(limit)
	except (TypeError, ValueError):
		return upper
	return max(1, min(limit, upper))


def strip_secrets(doctype, data: dict) -> dict:
	"""Remove Password fields (and blocked child tables) from a document dict, recursively."""
	meta = frappe.get_meta(doctype)
	for df in meta.fields:
		if df.fieldtype == "Password":
			data.pop(df.fieldname, None)
		elif df.fieldtype in TABLE_FIELDTYPES and df.fieldname in data:
			if not df.options or is_blocked(df.options):
				data.pop(df.fieldname, None)
				continue
			rows = data.get(df.fieldname) or []
			data[df.fieldname] = [
				strip_secrets(df.options, row) if isinstance(row, dict) else row for row in rows
			]
	return data
