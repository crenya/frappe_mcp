"""Update or add many records from the rows of a sheet, without an AI reading the rows.

The caller sends rows in batches; each row is matched to a record by the fields named in `match_by` (a phone
number matches however it is written) and saved through the same guarded functions as a single document:
permissions, blocklists, validations, MCP tag and audit log. One row that fails is reported and the others go on.
Sending the same rows again is safe: a record that already holds the values is left alone, and a row whose
record exists is never added twice.
"""

import re
import time

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt, getdate

from frappe_mcp.business_tools import MAX_SCANNED
from frappe_mcp.guards import (
	TABLE_FIELDTYPES,
	ToolError,
	add_reference_filters,
	check_admin_target,
	check_write_access,
	is_blocked,
	to_tool_error,
	validate_fields,
)
from frappe_mcp.undo_tools import check_change_id, remember_change
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import (
	_DOCTYPE,
	WRITE_ANNOTATIONS,
	_check_doctype,
	_field,
	_not_single,
	_writable_permlevels,
	create_document,
	update_document,
)

MAX_ROWS = 200
MAX_MATCH_FIELDS = 3
SECONDS = 20  # a slow site answers in time and says where to go on
PHONE_BATCH = 20
PHONE_DIGITS = 8  # two numbers are the same when one ends with the other, at least this long
MODES = ("update", "create", "both")
SAMPLES = 5
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")
NUMBERS = ("Int", "Float", "Currency", "Percent", "Check")
NUMBER = re.compile(r"-?[\d,]*\.?\d+")


def _is_phone(df):
	return bool(df) and (
		df.fieldtype == "Phone"
		or (
			df.fieldtype == "Data"
			and (df.options == "Phone" or re.search("mobile|phone|whatsapp", df.fieldname))
		)
	)


def _digits(value):
	return re.sub(r"\D", "", cstr(value)).lstrip("0")


def _same_phone(a, b):
	a, b = _digits(a), _digits(b)
	short, long = sorted((a, b), key=len)
	return a == b != "" or (len(short) >= PHONE_DIGITS and long.endswith(short))


def _text(value):
	return " ".join(cstr(value).split()).casefold()


class _Finder:
	"""The records the rows may stand for, read as the session user."""

	def __init__(self, meta, match_by, fields):
		self.meta, self.match_by = meta, match_by
		self.first = match_by[0]
		self.phone = {f for f in match_by if f != "name" and _is_phone(meta.get_field(f))}
		self.fields = list(dict.fromkeys(["name", *match_by, *fields]))
		self.found = {}

	def _get(self, filters, or_filters=None):
		rows = frappe.get_list(
			self.meta.name,
			filters=add_reference_filters(self.meta, filters),
			or_filters=or_filters,
			fields=self.fields,
			limit_page_length=MAX_SCANNED,
		)
		if len(rows) >= MAX_SCANNED:
			raise ToolError(
				_("Too many records match on {0}; match by a field that tells them apart").format(self.first)
			)
		self.found.update({r.name: r for r in rows})

	def load(self, keys):
		values = sorted({cstr(k[self.first]).strip() for k in keys})
		if not values:
			return
		self._get([[self.first, "in", values]])
		if self.first not in self.phone:
			return
		# written another way: +91 98470 12345, 098470-12345. The last digits narrow it, _same_phone decides
		tails = sorted({_digits(v)[-4:] for v in values if len(_digits(v)) >= PHONE_DIGITS})
		for start in range(0, len(tails), PHONE_BATCH):
			self._get([], [[self.first, "like", f"%{t}"] for t in tails[start : start + PHONE_BATCH]])

	def match(self, key):
		def same(record, field):
			if field in self.phone:
				return _same_phone(record.get(field), key[field])
			return _text(record.get(field)) == _text(key[field])

		return [r for r in self.found.values() if all(same(r, f) for f in self.match_by)]

	def saved(self, name, values):
		record = self.found.setdefault(name, frappe._dict(name=name))
		record.update({k: v for k, v in values.items() if k in self.fields})


def _same_value(df, now, new):
	if df.fieldtype in NUMBERS:
		return bool(NUMBER.fullmatch(cstr(new).strip())) and flt(now) == flt(new)
	if df.fieldtype in ("Date", "Datetime"):
		return bool(now) and cstr(now)[: len(cstr(new))] == cstr(new)
	return cstr(now).strip() == cstr(new).strip()


class _Checker:
	"""What would stop a value from being saved, as far as it shows without saving."""

	def __init__(self, meta, fields):
		self.meta, self.links = meta, {}
		levels = _writable_permlevels(meta)
		self.df = {f: _field(meta, f, levels, False) for f in fields}
		for f, df in self.df.items():
			if df.fieldtype in TABLE_FIELDTYPES:
				raise ToolError(
					_("{0} is a table; only the record's own fields can be set from rows").format(f)
				)

	def problem(self, values):
		for field, value in values.items():
			df = self.df[field]
			if df.fieldtype == "Select" and df.options:
				options = [o.strip() for o in df.options.split("\n")]
				if cstr(value).strip() not in options:
					return _("{0}: {1} is not one of {2}").format(
						field, value, ", ".join(filter(None, options))
					)
			elif df.fieldtype == "Link" and not self._exists(df.options, value):
				return _("{0}: there is no {1} called {2}").format(field, df.options, value)
			elif df.fieldtype in ("Date", "Datetime"):
				try:
					ok = bool(ISO_DATE.match(cstr(value))) and bool(getdate(cstr(value)[:10]))
				except Exception:
					ok = False
				if not ok:
					return _("{0}: write the date {1} as YYYY-MM-DD").format(field, value)
			elif df.fieldtype in NUMBERS and not NUMBER.fullmatch(cstr(value).strip()):
				return _("{0}: {1} is not a number").format(field, value)
		return None

	def _exists(self, doctype, name):
		if is_blocked(doctype):
			return True  # nothing about it is told here; the save decides
		key = (doctype, cstr(name))
		if key not in self.links:
			self.links[key] = bool(frappe.db.exists(doctype, name))
		return self.links[key]


def _rows(rows, match_by):
	"""[(row number, values)] with blank cells left out: a blank never clears a field."""
	if not isinstance(rows, list) or not rows:
		raise ToolError(_("rows must be a list of rows"))
	if len(rows) > MAX_ROWS:
		raise ToolError(_("At most {0} rows at a time").format(MAX_ROWS))
	out = []
	for i, row in enumerate(rows, start=1):
		values = row.get("values") if isinstance(row, dict) else None
		if not isinstance(values, dict):
			raise ToolError(_('Each row must be {"row": number, "values": {field: value}}'))
		if any(isinstance(v, dict | list) for v in values.values()):
			raise ToolError(_("Row {0}: a value must be text or a number").format(row.get("row") or i))
		out.append((cint(row.get("row")) or i, {k: v for k, v in values.items() if cstr(v).strip()}))
	return out


def save_rows(*, doctype, rows, match_by, mode="update", apply=False, change_id=None):
	check_write_access()
	change_id = check_change_id(change_id) if change_id else frappe.generate_hash(length=20)
	if mode not in MODES:
		raise ToolError(_("mode must be one of: {0}").format(", ".join(MODES)))
	if isinstance(match_by, str):
		match_by = [match_by]
	if not isinstance(match_by, list) or not 1 <= len(match_by) <= MAX_MATCH_FIELDS:
		raise ToolError(_("match_by must be 1 to {0} field names").format(MAX_MATCH_FIELDS))
	meta = None
	for ptype in {"update": ("write",), "create": ("create",), "both": ("write", "create")}[mode]:
		meta = _check_doctype(doctype, ptype)
	_not_single(meta)
	rows = _rows(rows, match_by)
	used = list(dict.fromkeys(f for _n, values in rows for f in values))
	changing = [f for f in used if f not in match_by]
	validate_fields(meta.name, list(dict.fromkeys([*match_by, *used])))
	if mode == "update" and not changing:
		raise ToolError(_("The rows hold nothing to change besides {0}").format(", ".join(match_by)))
	checker = _Checker(meta, [f for f in used if f not in match_by or (mode != "update" and f != "name")])

	finder = _Finder(meta, match_by, changing)
	finder.load([values for _n, values in rows if all(values.get(f) for f in match_by)])

	counts, problems, samples, saved = {}, [], [], []
	started, next_index = time.monotonic(), None

	def note(result, number=None, message=None, **more):
		counts[result] = counts.get(result, 0) + 1
		if message:
			problems.append({"row": number, "result": result, "message": message, **more})

	for index, (number, values) in enumerate(rows):
		if apply and index and time.monotonic() - started > SECONDS:
			next_index = index
			break
		missing = [f for f in match_by if not values.get(f)]
		if missing:
			note("no_key", number, _("{0} is empty").format(", ".join(missing)))
			continue
		found = finder.match(values)
		if len(found) > 1:
			names = sorted(r.name for r in found)
			note("several_found", number, _("{0} records match").format(len(names)), records=names[:5])
			continue
		if not found and mode == "update":
			note("not_found", number, _("no record matches"))
			continue
		if found and mode == "create":
			note("exists")
			continue
		new = {f: v for f, v in values.items() if f not in match_by} if found else values
		record = found[0] if found else None
		if record:
			new = {f: v for f, v in new.items() if not _same_value(checker.df[f], record.get(f), v)}
			if not new:
				note("unchanged")
				continue
		if problem := checker.problem({f: v for f, v in new.items() if f in checker.df}):
			note("error", number, problem)
			continue
		result = "updated" if record else "created"
		name = record.name if record else None
		if record and len(samples) < SAMPLES:
			samples.append(
				{"row": number, "record": name, "from": {f: record.get(f) for f in new}, "to": new}
			)
		elif not record and len(samples) < SAMPLES:
			samples.append({"row": number, "record": None, "to": new})
		if not apply:
			if record:
				check_admin_target(meta.name, name, new)
			else:
				finder.saved(f"\0{number}", new)  # a second row of the same new record
			note(result)
			continue
		try:
			if record:
				before = {f: record.get(f) for f in new}
				doc = update_document(doctype=meta.name, name=name, values=new)
				# as the site keeps it: a hook may have tidied the value
				saved.append(
					{"name": name, "from": before, "to": {f: doc["doc"].get(f, v) for f, v in new.items()}}
				)
			else:
				doc = create_document(doctype=meta.name, values=new)
				name = doc["name"]
				saved.append({"name": name, "created": frappe.db.get_value(meta.name, name, "modified")})
		except Exception as e:
			note("error", number, str(to_tool_error(e, "save_rows")), **({"records": [name]} if name else {}))
			continue
		finder.saved(name, new)
		note(result)

	out = {
		"doctype": meta.name,
		"applied": bool(apply),
		"rows": len(rows) if next_index is None else next_index,
		"counts": counts,
		"samples": samples,
		"problems": problems,
	}
	if saved:
		remember_change(change_id, meta.name, saved)
		out["change_id"] = change_id
	if next_index is not None:
		out["next_index"] = next_index
		out["note"] = _(
			"Stopped to answer in time: send the rows from position {0} (counted from 0) on again."
		).format(next_index)
	elif not apply:
		out["note"] = _(
			"Nothing was changed. Tell the user these counts, and call again with apply true once they agree."
		)
	return jsonable(out)


ROW_TOOLS = {
	"save_rows": {
		"func": save_rows,
		"annotations": WRITE_ANNOTATIONS,
		"title": "Save Rows",
		"description": (
			"Update or add many records of one DocType from the rows of a sheet, up to 200 rows a call. Each row is "
			"matched to its record by the match_by fields (a mobile number matches with or without country code), "
			"so records are never added twice and the same rows can be sent again. Without apply nothing is changed: "
			"it returns how many rows would be updated or created, are the same already, match no record or several, "
			"or hold a value that cannot be saved. Call it so first, tell the user, then with apply true. Blank "
			"cells are left alone. What it saved can be undone by its change_id for 30 days. Needs Allow Write."
		),
		"inputSchema": schema(
			{
				"doctype": _DOCTYPE,
				"rows": {
					"type": "array",
					"maxItems": MAX_ROWS,
					"items": {
						"type": "object",
						"properties": {
							"row": {"type": "integer", "description": "The row's number in the sheet"},
							"values": {
								"type": "object",
								"description": "Field name to value; dates as YYYY-MM-DD",
							},
						},
						"required": ["values"],
					},
				},
				"match_by": {
					"type": "array",
					"items": {"type": "string"},
					"minItems": 1,
					"maxItems": MAX_MATCH_FIELDS,
					"description": "Fields that tell which record a row is, e.g. ['mobile_no'] or ['name']",
				},
				"mode": {
					"type": "string",
					"enum": list(MODES),
					"description": "update changes records that exist (default); create only adds; both does either",
				},
				"apply": {"type": "boolean", "description": "true saves; left out, it only checks"},
				"change_id": {
					"type": "string",
					"description": "For the next batches of one change: the change_id the first one returned, so they are undone together",
				},
			},
			["doctype", "rows", "match_by"],
		),
	},
}
