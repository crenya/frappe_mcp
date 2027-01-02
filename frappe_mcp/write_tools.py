"""Document lifecycle MCP tools: create, update, submit, cancel, amend and delete documents.

Every write tool runs as the session user with Frappe's own permission checks (never
`ignore_permissions`), after `check_write_access()`, `check_doctype(doctype, <ptype>)` and the
write blocklist. `values` are validated against the DocType meta before they reach the document.
The tool's work runs under a savepoint: on failure it is rolled back to that savepoint, the commit
callbacks / webhooks / realtime events it queued are discarded, and the attempt is logged to MCP
Request Log, so the log row survives while the half-done change does not.
"""

import copy

import frappe
from frappe import _
from frappe.utils import cstr, flt

from frappe_mcp import audit, safety
from frappe_mcp.guards import (
	NON_DATA_FIELDTYPES,
	TABLE_FIELDTYPES,
	ToolError,
	canonical_name,
	check_admin_target,
	check_doctype,
	check_document_references,
	check_write_access,
	check_write_blocked,
	is_blocked,
	strip_secrets,
	stripped_document,
	to_tool_error,
)
from frappe_mcp.utils import jsonable, schema

SAVEPOINT = "frappe_mcp_write"
CHILD_TABLE_MODES = ("replace", "append")
# managed by Frappe or by a dedicated tool; never accepted in `values`
FORBIDDEN_KEYS = {
	"docstatus",
	"owner",
	"creation",
	"modified_by",
	"idx",
	"amended_from",
	"parent",
	"parenttype",
	"parentfield",
}
# NestedSet bookkeeping, maintained by Frappe from parent_<doctype>
NESTED_SET_FIELDS = {"lft", "rgt", "old_parent"}


# bookkeeping of a child row, present when a row is copied from a document that was read
ROW_KEYS = FORBIDDEN_KEYS | {"modified"}


class ReadOnlyField(ToolError):
	"""A field Frappe or an app fills itself."""


# ---------------------------------------------------------------- values


def _writable_permlevels(meta):
	if frappe.session.user == "Administrator":
		return None
	return set(meta.get_permlevel_access("write"))


def _field(meta, key, permlevels, submitted):
	"""Return the docfield for a writable key of `meta` or raise ToolError."""
	if not isinstance(key, str) or key in FORBIDDEN_KEYS:
		raise ToolError(_("Field {0} cannot be set; use the dedicated tool").format(repr(key)))
	if key in NESTED_SET_FIELDS:
		raise ToolError(_("Field {0} in {1} is read-only").format(key, meta.name))
	df = meta.get_field(key)
	if (
		not df
		or (df.fieldtype in NON_DATA_FIELDTYPES and df.fieldtype not in TABLE_FIELDTYPES)
		or getattr(df, "is_virtual", 0)
	):
		raise ToolError(_("Unknown field {0} in {1}").format(key, meta.name))
	if df.fieldtype == "Password":
		raise ToolError(_("Field {0} in {1} is not available").format(key, meta.name))
	if permlevels is not None and (df.permlevel or 0) not in permlevels:
		raise ToolError(_("Field {0} in {1} is not available").format(key, meta.name))
	if df.read_only:
		raise ReadOnlyField(_("Field {0} in {1} is read-only").format(key, meta.name))
	if submitted and not df.allow_on_submit:
		raise ToolError(_("Field {0} in {1} cannot be changed after submission").format(key, meta.name))
	return df


def _clean_rows(df, rows, permlevels, submitted, existing_rows, dropped):
	"""Validate child rows for table field `df`. `existing_rows`: row names of this table on this document.
	Read-only fields are left out and noted in `dropped` (see _clean_values)."""
	if not isinstance(rows, list):
		raise ToolError(_("{0} must be a list of row objects").format(df.fieldname))
	if not df.options or is_blocked(df.options):
		raise ToolError(_("Field {0} is not available").format(df.fieldname))
	check_write_blocked(df.options)
	child_meta = frappe.get_meta(df.options)
	out = []
	seen = set()
	for idx, row in enumerate(rows):
		if not isinstance(row, dict):
			raise ToolError(_("Each row of {0} must be an object").format(df.fieldname))
		clean = {}
		for key, value in row.items():
			if key == "doctype" and value == df.options:
				continue
			if key == "name":
				if not isinstance(value, str) or not value:
					raise ToolError(_("{0} row name must be a non-empty string").format(df.fieldname))
				if value in seen:
					raise ToolError(
						_("{0} row {1} is given more than once").format(df.fieldname, repr(value))
					)
				seen.add(value)
				if value not in existing_rows:
					raise ToolError(
						_("{0} row {1} does not belong to this document").format(df.fieldname, repr(value))
					)
				clean["name"] = value
				continue
			if key in ROW_KEYS:
				continue
			try:
				child_df = _field(child_meta, key, permlevels, submitted)
			except ReadOnlyField:
				dropped.append({"table": df.fieldname, "row": idx + 1, "field": key, "asked": value})
				continue
			if child_df.fieldtype in TABLE_FIELDTYPES:
				raise ToolError(_("Nested tables are not supported ({0})").format(key))
			clean[key] = value
		out.append(clean)
	return out


def _clean_values(meta, values, *, doc=None, submitted=False, dropped=None):
	"""Validate `values` for a new document (`doc` None) or an existing one; return a cleaned copy.

	Table values are lists of row dicts validated against the child meta. `modified` is accepted for
	updates only so that Frappe's timestamp check can refuse a stale write.

	A read-only field (an item's gst_treatment, a row's amount) is filled by ERPNext itself, so it does not
	refuse the whole document: it is left out and added to `dropped`, for _not_set to report. Values that
	hold nothing else are refused, since then nothing asked for would happen.
	"""
	dropped = [] if dropped is None else dropped
	if values is None:
		return {}
	if not isinstance(values, dict):
		raise ToolError(_("values must be an object of field values"))
	permlevels = _writable_permlevels(meta)
	out = {}
	refused = None
	for key, value in values.items():
		if key == "doctype" and value == meta.name:
			continue
		if key == "modified" and doc is not None:
			if not isinstance(value, str) or not value:
				raise ToolError(_("modified must be the document's timestamp string"))
			out[key] = value
			continue
		if key == "name" and doc is None:
			if not isinstance(value, str) or not value:
				raise ToolError(_("name must be a non-empty string"))
			out[key] = value
			continue
		try:
			df = _field(meta, key, permlevels, submitted)
		except ReadOnlyField as e:
			refused = refused or e
			dropped.append({"field": key, "asked": value})
			continue
		if df.fieldtype in TABLE_FIELDTYPES:
			existing = {row.name for row in doc.get(key) or []} if doc is not None else set()
			out[key] = _clean_rows(df, value, permlevels, submitted, existing, dropped)
		else:
			out[key] = value
	if refused and not set(out) - {"modified", "name"}:
		raise refused
	return out


def _not_set(doc, dropped):
	"""The left-out read-only fields whose value on the saved document is not what was asked for."""
	out = []
	for d in dropped:
		target = doc
		if d.get("table"):
			rows = doc.get(d["table"]) or []
			target = rows[d["row"] - 1] if d["row"] <= len(rows) else None
		now = target.get(d["field"]) if target is not None else None
		asked = d["asked"]
		same = flt(now) == flt(asked) if isinstance(asked, int | float) else cstr(now) == cstr(asked)
		if not same:
			out.append({**d, "is": now})
	return out


def _with_notes(result, doc, dropped):
	"""The result plus what the caller should know before going on."""
	notes = _not_set(doc, dropped)
	if notes:
		result["not_set"] = jsonable(notes)
		result["not_set_note"] = _(
			"These fields are read-only: ERPNext filled them itself. The document is saved; do not send them again."
		)
	from frappe_mcp.settlement import settlement_note

	note = settlement_note(doc)
	if note:
		result["settlement"] = note
	return result


def _apply(doc, values, mode="replace"):
	"""Set cleaned `values` on `doc`. Rows naming an existing row update it in place."""
	meta = doc.meta
	for key, value in values.items():
		if key == "modified":
			# Frappe compares this with the stored timestamp on save (TimestampMismatchError)
			doc.modified = value
			continue
		df = meta.get_field(key) if key != "name" else None
		if not df or df.fieldtype not in TABLE_FIELDTYPES:
			doc.set(key, value)
			continue
		current = {row.name: row for row in doc.get(key) or []}
		rows = []
		for row in value:
			if row.get("name"):
				existing = current[row["name"]]
				existing.update({k: v for k, v in row.items() if k != "name"})
				rows.append(existing)
			else:
				rows.append(row)
		if mode == "append":
			# rows naming an existing row were updated in place above; only new rows are added
			for row in rows:
				if isinstance(row, dict):
					doc.append(key, row)
		else:
			doc.set(key, [])
			for row in rows:
				doc.append(key, row)
		for idx, row in enumerate(doc.get(key), start=1):
			row.idx = idx
	_keep_posting_date(doc, values)


def _keep_posting_date(doc, values):
	"""Invoices and stock documents set posting_date back to today on save unless "Edit Posting Date and
	Time" is ticked, so a date the caller gave ticks it, as a user would on the form."""
	if (
		(values.get("posting_date") or values.get("posting_time"))
		and "set_posting_time" not in values
		and doc.meta.has_field("set_posting_time")
	):
		doc.set_posting_time = 1


# ---------------------------------------------------------------- helpers


def _load(meta, name, ptype):
	"""Fetch an existing document by its exact name and check `ptype` on it."""
	if not isinstance(name, str) or not name:
		raise ToolError(_("name must be a non-empty string"))
	if meta.issingle:
		if name != meta.name:
			raise ToolError(_("{0} is a single DocType; use name {0}").format(meta.name))
	elif not canonical_name(meta.name, name):
		raise ToolError(_("{0} {1} not found").format(meta.name, name))
	doc = frappe.get_doc(meta.name, name)
	doc.check_permission(ptype)
	check_document_references(meta, doc)
	return doc


def _check_doctype(doctype, ptype):
	"""check_doctype for a write: also refuse DocTypes on the write blocklist."""
	meta = check_doctype(doctype, ptype)
	check_write_blocked(meta.name)
	return meta


def _snapshot_callbacks():
	"""Lengths of the queues a failed write may have added to (none are undone by a savepoint)."""
	return {
		"before_commit": len(frappe.db.before_commit._functions),
		"after_commit": len(frappe.db.after_commit._functions),
		"_webhook_queue": _queue_len("_webhook_queue"),
		"_realtime_log": _queue_len("_realtime_log"),
	}


def _queue_len(attr):
	queue = getattr(frappe.local, attr, None)
	return None if queue is None else len(queue)


def _discard_callbacks(snapshot):
	"""Drop commit callbacks, queued webhooks and realtime events added since `snapshot`."""
	for attr in ("before_commit", "after_commit"):
		functions = getattr(frappe.db, attr)._functions
		while len(functions) > snapshot[attr]:
			functions.pop()
	for attr in ("_webhook_queue", "_realtime_log"):
		before = snapshot[attr]
		if before is None or (attr == "_webhook_queue" and before == 0):
			# the queue (and its flush callback, dropped above) was created by the failed work
			if hasattr(frappe.local, attr):
				delattr(frappe.local, attr)
		elif getattr(frappe.local, attr, None) is not None:
			del getattr(frappe.local, attr)[before:]


def _not_single(meta):
	if meta.issingle:
		raise ToolError(_("{0} is a single DocType; use update_document").format(meta.name))


def _result(doc):
	data = {
		"doctype": doc.doctype,
		"name": doc.name,
		"docstatus": int(doc.docstatus or 0),
		"modified": doc.modified,
	}
	data["doc"] = stripped_document(doc)
	return jsonable(data)


def _loggable(doctype, args):
	"""Copy of the tool arguments with Password values removed (they are refused, but never logged)
	and the values of secret-like keys redacted."""
	args = copy.deepcopy(args)
	values = args.get("values")
	if isinstance(values, dict) and isinstance(doctype, str) and canonical_name("DocType", doctype):
		try:
			args["values"] = strip_secrets(doctype, values)
		except Exception:
			args["values"] = "<not logged>"
	return audit.redact(args)


def _summary(doctype, result):
	"""(reference doctype, reference name, logged result) of a successful document tool call."""
	return doctype, result.get("name"), {"name": result.get("name"), "docstatus": result.get("docstatus")}


def _value(value):
	return value() if callable(value) else value


def _run(tool, args, work, *, method=None, logged_args=None, summarize=None):
	"""Run `work()` -> (doc, action, result) under a savepoint, with audit log and timeline comment.

	`action` may also be a list of (doc, action) pairs to comment on several documents. `method`
	(logged as the action method) may be a callable, evaluated when the log row is written. `summarize`
	(result) -> (doctype, name, logged result) overrides what the success log row records.
	"""
	doctype, name = args.get("doctype"), args.get("name")
	if logged_args is None:
		logged_args = _loggable(doctype, args)
	callbacks = _snapshot_callbacks()
	frappe.db.savepoint(SAVEPOINT)
	try:
		check_write_access()
		doc, action, result = work()
	except Exception as e:
		# undo the half-done change first, so that only the log rows written below survive
		try:
			frappe.db.rollback(save_point=SAVEPOINT)
		except Exception:
			frappe.db.rollback()
		_discard_callbacks(callbacks)
		error = to_tool_error(e, tool)
		audit.log_write(tool, doctype, name, _value(method), logged_args, None, "Error", error=str(error))
		raise error from None
	comments = action if isinstance(action, list) else [(doc, action)]
	for target, text in comments:
		if target is not None and text:
			audit.comment(target, text)
	ref_doctype, ref_name, logged = (summarize or (lambda r: _summary(doctype, r)))(result)
	audit.log_write(tool, ref_doctype, ref_name, _value(method), logged_args, logged, "Success")
	return result


# ---------------------------------------------------------------- tools


def create_document(*, doctype, values):
	def work():
		meta = _check_doctype(doctype, "create")
		_not_single(meta)
		dropped = []
		clean = _clean_values(meta, values, dropped=dropped)
		doc = frappe.new_doc(meta.name)
		_apply(doc, clean)
		check_document_references(meta, doc)
		doc.insert()
		safety.tag(doc)
		return doc, "Created", _with_notes(_result(doc), doc, dropped)

	return _run("create_document", {"doctype": doctype, "values": values}, work)


def update_document(*, doctype, name, values, child_tables_mode="replace"):
	def work():
		if child_tables_mode not in CHILD_TABLE_MODES:
			raise ToolError(_("child_tables_mode must be one of: {0}").format(", ".join(CHILD_TABLE_MODES)))
		meta = _check_doctype(doctype, "write")
		check_admin_target(meta.name, name, values if isinstance(values, dict) else None)
		doc = _load(meta, name, "write")
		if doc.docstatus == 2:
			raise ToolError(
				_("{0} {1} is cancelled and cannot be changed; use amend_document").format(meta.name, name)
			)
		dropped = []
		clean = _clean_values(meta, values, doc=doc, submitted=doc.docstatus == 1, dropped=dropped)
		if not clean:
			raise ToolError(_("values must contain at least one field to change"))
		safety.check_workflow_values(doc, clean)
		_apply(doc, clean, child_tables_mode)
		check_document_references(meta, doc)
		doc.save()
		return (
			doc,
			"Updated",
			_with_notes(_result(doc), doc, dropped if child_tables_mode == "replace" else []),
		)

	args = {"doctype": doctype, "name": name, "values": values, "child_tables_mode": child_tables_mode}
	return _run("update_document", args, work)


def submit_document(*, doctype, name):
	def work():
		meta = _check_doctype(doctype, "submit")
		_not_single(meta)
		doc = _load(meta, name, "submit")
		if doc.docstatus != 0:
			raise ToolError(_("Only draft documents can be submitted"))
		doc.submit()
		return doc, "Submitted", _with_notes(_result(doc), doc, [])

	return _run("submit_document", {"doctype": doctype, "name": name}, work)


def cancel_document(*, doctype, name):
	def work():
		meta = _check_doctype(doctype, "cancel")
		_not_single(meta)
		doc = _load(meta, name, "cancel")
		if doc.docstatus != 1:
			raise ToolError(_("Only submitted documents can be cancelled"))
		doc.cancel()
		return doc, "Cancelled", _result(doc)

	return _run("cancel_document", {"doctype": doctype, "name": name}, work)


def amend_document(*, doctype, name, values=None):
	def work():
		meta = _check_doctype(doctype, "amend")
		_check_doctype(doctype, "create")
		_not_single(meta)
		original = _load(meta, name, "amend")
		if original.docstatus != 2:
			raise ToolError(_("Only cancelled documents can be amended"))
		dropped = []
		clean = _clean_values(meta, values, dropped=dropped)
		clean.pop("name", None)
		doc = frappe.copy_doc(original)
		doc.amended_from = original.name
		# copy_doc keeps docstatus under tests; the amendment is always a fresh draft
		for d in [doc, *doc.get_all_children()]:
			d.docstatus = 0
		_apply(doc, clean)
		check_document_references(meta, doc)
		doc.insert()
		safety.tag(doc)
		return doc, "Amended", _with_notes(_result(doc), doc, dropped)

	return _run("amend_document", {"doctype": doctype, "name": name, "values": values}, work)


def delete_document(*, doctype, name):
	def work():
		meta = _check_doctype(doctype, "delete")
		_not_single(meta)
		check_admin_target(meta.name, name)
		doc = _load(meta, name, "delete")
		frappe.delete_doc(meta.name, doc.name)
		return doc, None, {"doctype": meta.name, "name": doc.name, "deleted": True}

	return _run("delete_document", {"doctype": doctype, "name": name}, work)


def get_new_document_defaults(*, doctype):
	meta = check_doctype(doctype, "create")
	_not_single(meta)
	doc = frappe.new_doc(meta.name)
	return jsonable(stripped_document(doc))


# ---------------------------------------------------------------- registry

_DOCTYPE = {"type": "string", "description": "Exact DocType name, e.g. 'Sales Invoice'"}
_NAME = {"type": "string", "description": "Exact document name (ID)"}
_VALUES = {
	"type": "object",
	"description": (
		"Field values by fieldname. Child tables are lists of row objects, "
		'e.g. {"items": [{"item_code": "X", "qty": 1}]}.'
	),
}

READ_ANNOTATIONS = {"readOnlyHint": True, "openWorldHint": False}
WRITE_ANNOTATIONS = {
	"readOnlyHint": False,
	"destructiveHint": True,
	"idempotentHint": False,
	"openWorldHint": False,
}


WRITE_TOOLS = {
	"create_document": {
		"func": create_document,
		"description": ("Create a new document (saved as draft for submittable DocTypes)."),
		"inputSchema": schema({"doctype": _DOCTYPE, "values": _VALUES}, ["doctype", "values"]),
		"annotations": WRITE_ANNOTATIONS,
	},
	"update_document": {
		"func": update_document,
		"description": (
			"Change fields of an existing document and save it. Submitted documents accept only "
			"'allow on submit' fields. Child tables are replaced by the given rows (rows that carry an "
			"existing row 'name' are updated in place) unless child_tables_mode is 'append'. With "
			"values.modified, the change is refused if the document was edited after that time."
		),
		"inputSchema": schema(
			{
				"doctype": _DOCTYPE,
				"name": _NAME,
				"values": _VALUES,
				"child_tables_mode": {"type": "string", "enum": list(CHILD_TABLE_MODES)},
			},
			["doctype", "name", "values"],
		),
		"annotations": WRITE_ANNOTATIONS,
	},
	"submit_document": {
		"func": submit_document,
		"description": "Submit a draft document (docstatus 0 -> 1), e.g. post a Journal Entry.",
		"inputSchema": schema({"doctype": _DOCTYPE, "name": _NAME}, ["doctype", "name"]),
		"annotations": WRITE_ANNOTATIONS,
	},
	"cancel_document": {
		"func": cancel_document,
		"description": "Cancel a submitted document (docstatus 1 -> 2).",
		"inputSchema": schema({"doctype": _DOCTYPE, "name": _NAME}, ["doctype", "name"]),
		"annotations": WRITE_ANNOTATIONS,
	},
	"amend_document": {
		"func": amend_document,
		"description": (
			"Create an amended draft copy (<name>-1) of a cancelled document, optionally changing values."
		),
		"inputSchema": schema({"doctype": _DOCTYPE, "name": _NAME, "values": _VALUES}, ["doctype", "name"]),
		"annotations": WRITE_ANNOTATIONS,
	},
	"delete_document": {
		"func": delete_document,
		"description": "Delete a draft or cancelled document; submitted documents cannot be deleted.",
		"inputSchema": schema({"doctype": _DOCTYPE, "name": _NAME}, ["doctype", "name"]),
		"annotations": WRITE_ANNOTATIONS,
	},
	"get_new_document_defaults": {
		"func": get_new_document_defaults,
		"description": "Default values a new document of this DocType would get. Changes nothing.",
		"inputSchema": schema({"doctype": _DOCTYPE}, ["doctype"]),
		"annotations": READ_ANNOTATIONS,
	},
}
