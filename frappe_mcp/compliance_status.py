"""Document statuses that need attention, found from what is installed on the site.

No country and no app is named here. The discovery reads DocType metadata: the Select fields of the
transaction DocTypes (invoices, delivery notes, payment and journal entries, salary slips) and of any
DocType a non-core app adds that links to one of them (the "additional fields" or "log" table of a
tax or e-invoicing app), and keeps those whose options hold a problem value (Failed, Rejected, ...) or
a waiting value (Pending, Queued, ...). Fields added to a transaction by an app's Custom Fields count
as much as fields of the app's own DocTypes; the core apps' own status fields do not. The result is
cached for an hour and cleared on migrate or when a Custom Field changes.

Counting runs as the session user through `query`, so permissions apply and a DocType the user cannot
read is left out. No language model is involved.
"""

import os

import frappe
from frappe import _
from frappe.utils import add_days, add_to_date, getdate, now_datetime

from frappe_mcp.business_tools import _as_of, query
from frappe_mcp.guards import ToolError
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import READ_ANNOTATIONS

CACHE_KEY = "frappe_mcp:status_fields"
CACHE_SECONDS = 3600
CORE_APPS = ("frappe", "erpnext", "hrms")
TRANSACTIONS = (
	"Sales Invoice",
	"Purchase Invoice",
	"POS Invoice",
	"Delivery Note",
	"Payment Entry",
	"Journal Entry",
	"Salary Slip",
)
FINANCIAL = ("Sales Invoice", "Purchase Invoice", "POS Invoice", "Payment Entry", "Journal Entry")
PROBLEM = ("failed", "rejected", "error", "invalid", "cancelled by authority", "not submitted")
WAITING = ("pending", "queued", "not generated", "resend", "to be submitted", "in progress")
# what the core and the workflow already say; never a compliance status
IGNORED_FIELDS = ("status", "docstatus", "workflow_state")
WINDOW_DAYS = 30
WAITING_HOURS = 24
LATEST_FIELDS = ("is_latest", "latest", "is_current", "current")
PARTY_FIELDS = ("customer", "supplier", "party", "employee")
MAX_SCAN_FILES = 4000


# ------------------------------------------------------------------ discovery


def classify(options):
	"""(problem values, waiting values) among the options of a Select field, matched ignoring case."""
	values = [o.strip() for o in (options or "").split("\n") if o.strip()]
	return (
		[v for v in values if v.lower() in PROBLEM],
		[v for v in values if v.lower() in WAITING],
	)


def _module_apps():
	return {m.name: m.app_name for m in frappe.get_all("Module Def", fields=["name", "app_name"])}


def _app_title(app):
	try:
		titles = frappe.get_hooks("app_title", app_name=app)
	except Exception:
		titles = []
	return (titles or [app.replace("_", " ").title()])[0]


def _owner_by_source(fieldnames, apps):
	"""For Custom Fields that carry no module: the non-core app whose source mentions the field name.
	Looks only at Python and JSON files, once per discovery."""
	owners = {}
	wanted = {f: (f'"{f}"', f"'{f}'") for f in fieldnames}
	for app in apps:
		try:
			root = frappe.get_app_path(app)
		except Exception:
			continue
		seen = 0
		for folder, dirs, files in os.walk(root):
			dirs[:] = [d for d in dirs if d not in ("node_modules", "public", "__pycache__", "tests", "test")]
			for name in files:
				if not name.endswith((".py", ".json")) or seen > MAX_SCAN_FILES:
					continue
				seen += 1
				path = os.path.join(folder, name)
				try:
					if os.path.getsize(path) > 2_000_000:
						continue
					with open(path, encoding="utf-8", errors="ignore") as f:
						text = f.read()
				except OSError:
					continue
				for field, needles in wanted.items():
					if field not in owners and any(n in text for n in needles):
						owners[field] = app
	return owners


def _record(doctype, df, app, **extra):
	problem, waiting = classify(df.options)
	return {
		"doctype": doctype,
		"field": df.fieldname,
		"label": df.label or df.fieldname,
		"app": app,
		"app_title": _app_title(app) if app else None,
		"problem_values": problem,
		"waiting_values": waiting,
		"parent_doctype": doctype,
		"link_field": None,
		"type_field": None,
		"latest_field": None,
		"date_field": "creation",
		**extra,
	}


def _date_field(meta):
	return "posting_date" if meta.has_field("posting_date") else "creation"


def _link_to_transactions(meta):
	"""(link field, type field, [transaction DocTypes]) when `meta` points at a transaction."""
	for df in meta.fields:
		if df.fieldtype == "Link" and df.options in TRANSACTIONS:
			return df.fieldname, None, [df.options]
		if df.fieldtype == "Dynamic Link" and df.options:
			type_df = meta.get_field(df.options)
			if type_df and type_df.fieldtype == "Select":
				targets = [o for o in (type_df.options or "").split("\n") if o in TRANSACTIONS]
				if targets:
					return df.fieldname, df.options, targets
	return None


def discover():
	"""The status fields found on this site, cached for an hour. A list of records
	{doctype, field, label, app, app_title, problem_values, waiting_values, parent_doctype, link_field,
	type_field, latest_field, date_field}; `parent_doctype` is the transaction the documents are, and
	for a side-car DocType (`doctype` is then the app's own) `link_field` points at it."""
	cached = frappe.cache.get_value(CACHE_KEY)
	if cached is not None:
		return cached
	found = _discover()
	frappe.cache.set_value(CACHE_KEY, found, expires_in_sec=CACHE_SECONDS)
	return found


def clear_cache(doc=None, method=None):
	frappe.cache.delete_value(CACHE_KEY)


def _discover():
	installed = frappe.get_installed_apps()
	extra_apps = [a for a in installed if a not in CORE_APPS]
	module_app = _module_apps()
	found = []

	transactions = [dt for dt in TRANSACTIONS if frappe.db.exists("DocType", dt)]
	custom = frappe.get_all(
		"Custom Field",
		filters={"dt": ["in", transactions], "fieldtype": "Select"},
		fields=["dt", "fieldname", "module"],
	)
	custom_of = {(c.dt, c.fieldname): module_app.get(c.module) for c in custom}
	unowned = [f for (_dt, f), app in custom_of.items() if app not in extra_apps and app not in CORE_APPS]
	by_source = _owner_by_source(set(unowned), extra_apps) if unowned and extra_apps else {}

	for doctype in transactions:
		meta = frappe.get_meta(doctype)
		for df in meta.fields:
			if df.fieldtype != "Select" or df.fieldname in IGNORED_FIELDS:
				continue
			if (doctype, df.fieldname) not in custom_of:
				continue  # a standard field of a core transaction
			app = custom_of[(doctype, df.fieldname)]
			if app in CORE_APPS:
				continue
			if app not in extra_apps:
				app = by_source.get(df.fieldname)  # None: the site's own customisation
			rec = _record(doctype, df, app, date_field=_date_field(meta))
			if rec["problem_values"] or rec["waiting_values"]:
				found.append(rec)

	own_modules = [m for m, a in module_app.items() if a in extra_apps]
	side_cars = (
		frappe.get_all(
			"DocType",
			filters={"module": ["in", own_modules], "istable": 0, "issingle": 0},
			pluck="name",
		)
		if own_modules
		else []
	)
	for doctype in side_cars:
		meta = frappe.get_meta(doctype)
		target = _link_to_transactions(meta)
		if not target:
			continue
		link_field, type_field, parents = target
		app = module_app.get(meta.module)
		latest = next((f for f in LATEST_FIELDS if meta.has_field(f)), None)
		for df in meta.fields:
			if df.fieldtype != "Select" or df.fieldname in ("workflow_state", "docstatus"):
				continue
			for parent in parents:
				rec = _record(
					doctype,
					df,
					app,
					parent_doctype=parent,
					link_field=link_field,
					type_field=type_field,
					latest_field=latest,
				)
				if rec["problem_values"] or rec["waiting_values"]:
					found.append(rec)
	return sorted(found, key=lambda r: (r["parent_doctype"], r["doctype"], r["field"]))


# ------------------------------------------------------------------ reading the documents


def _readable(doctype):
	try:
		return frappe.db.exists("DocType", doctype) and frappe.has_permission(doctype, "read")
	except Exception:
		return False


def rows_for(rec, kind, as_of=None):
	"""Submitted documents of `rec` that are in a problem or waiting status, newest window only:
	(rows [{name, party, value, date}], the filters that list them on the site as (doctype, filters)).
	Raises ToolError or PermissionError when the user may not read what is needed."""
	as_of = getdate(as_of) if as_of else getdate()
	values = rec["problem_values"] if kind == "problem" else rec["waiting_values"]
	since = add_days(as_of, -WINDOW_DAYS)
	cutoff = add_to_date(now_datetime(), hours=-WAITING_HOURS)
	parent, field = rec["parent_doctype"], rec["field"]
	meta = frappe.get_meta(parent)
	party = next((f for f in PARTY_FIELDS if meta.has_field(f)), None)
	timing = [["creation", "<", cutoff]] if kind == "waiting" else []

	if not rec["link_field"]:
		date = rec["date_field"]
		rows = query(
			parent,
			[["docstatus", "=", 1], [field, "in", values], [date, ">=", since], *timing],
			["name", field, date, *([party] if party else [])],
			f"{date} asc",
		)
		listing = (parent, {"docstatus": 1, field: ["in", values]})
		return (
			[
				{
					"name": r.name,
					"party": r.get(party) if party else None,
					"value": r.get(field),
					"date": r.get(date),
				}
				for r in rows
			],
			listing,
		)

	side = rec["doctype"]
	filters = [[field, "in", values], ["creation", ">=", since], *timing]
	listing_filters = {field: ["in", values]}
	if rec["type_field"]:
		filters.append([rec["type_field"], "=", parent])
	if rec["latest_field"]:
		filters.append([rec["latest_field"], "=", 1])
		listing_filters[rec["latest_field"]] = 1
	else:
		# a log keeps history: a document counts by its most recent row only
		latest = _latest_rows(rec, values, since, cutoff if timing else None, parent)
		if not latest:
			return [], (side, listing_filters)
		filters.append(["name", "in", latest])
	rows = query(side, filters, ["name", field, "creation", rec["link_field"]], "creation asc")
	names = list({r.get(rec["link_field"]) for r in rows if r.get(rec["link_field"])})
	parents = (
		{
			r.name: r.get(party) if party else None
			for r in query(
				parent, [["name", "in", names], ["docstatus", "=", 1]], ["name", *([party] if party else [])]
			)
		}
		if names
		else {}
	)
	return (
		[
			{
				"name": r.get(rec["link_field"]),
				"party": parents[r.get(rec["link_field"])],
				"value": r.get(field),
				"date": r.creation,
			}
			for r in rows
			if r.get(rec["link_field"]) in parents
		],
		(side, listing_filters),
	)


def _latest_rows(rec, values, since, cutoff, parent):
	"""Names of the rows in one of `values` that are the most recent for their document (greatest
	creation, then name), found in SQL: no later row of the same link (and type) exists. The choice
	of rows is plain SQL; the rows are then read again through the user's permissions."""
	side, link, kind = rec["doctype"], rec["link_field"], rec["type_field"]
	params = {"values": tuple(values), "since": since, "parent": parent, "cutoff": cutoff}
	sql = f"""select t.name from `tab{side}` t
		where t.`{rec["field"]}` in %(values)s and t.creation >= %(since)s
		{"and t.creation < %(cutoff)s" if cutoff else ""}
		{f"and t.`{kind}` = %(parent)s" if kind else ""}
		and not exists (
			select 1 from `tab{side}` n
			where n.`{link}` = t.`{link}` {f"and n.`{kind}` = t.`{kind}`" if kind else ""}
			and (n.creation > t.creation or (n.creation = t.creation and n.name > t.name))
		)"""
	return [r[0] for r in frappe.db.sql(sql, params)]


def attention(as_of=None):
	"""The discovered fields the user may read, each with its current problem and waiting counts."""
	out, unreadable = [], []
	for rec in discover():
		if not (_readable(rec["parent_doctype"]) and _readable(rec["doctype"])):
			unreadable.append(f"{rec['doctype']}.{rec['field']}")
			continue
		counts = {}
		for kind in ("problem", "waiting"):
			if not rec[f"{kind}_values"]:
				counts[kind] = None
				continue
			try:
				counts[kind] = len(rows_for(rec, kind, as_of)[0])
			except (ToolError, frappe.PermissionError):
				frappe.clear_last_message()
				counts[kind] = None
		out.append({**rec, "problem_count": counts["problem"], "waiting_count": counts["waiting"]})
	return out, unreadable


def compliance_status(*, app=None, doctype=None, as_of=None):
	as_of = _as_of(as_of)
	fields, unreadable = attention(as_of)
	fields = [
		f
		for f in fields
		if (not app or f["app"] == app) and (not doctype or doctype in (f["doctype"], f["parent_doctype"]))
	]
	return jsonable(
		{
			"as_of": as_of,
			"fields": fields,
			"not_readable": unreadable,
			"note": _(
				"Status fields found on this site from its installed apps and custom fields. problem_count is "
				"submitted documents in a problem status in the last {0} days; waiting_count those still "
				"waiting after {1} hours. Nothing here assumes a country: what a status means is the app's."
			).format(WINDOW_DAYS, WAITING_HOURS),
		}
	)


COMPLIANCE_TOOLS = {
	"compliance_status": {
		"func": compliance_status,
		"annotations": READ_ANNOTATIONS,
		"title": "Compliance Status",
		"description": (
			"Tax, e-invoicing and other compliance statuses this site tracks on its documents, found from "
			"the installed apps and custom fields (not from a fixed country or app list): for each status "
			"field, its DocType, the app behind it, the values that mean a problem or a wait, and how many "
			"submitted documents are in each now. Call it for questions about tax, e-invoicing or "
			"compliance instead of assuming a country."
		),
		"inputSchema": schema(
			{
				"app": {
					"type": "string",
					"description": "Only fields of this app (its name, e.g. india_compliance)",
				},
				"doctype": {"type": "string", "description": "Only fields of this DocType"},
				"as_of": {"type": "string", "description": "YYYY-MM-DD, default today"},
			}
		),
	},
}
