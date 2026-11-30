"""How to do something in this site, for a user who asks ("how do I make an invoice?").

`how_to` answers from the site itself, not from generic ERPNext knowledge: direct links to the new
form, the list and the reports; the fields this site requires (custom ones included); the naming
series; the workflow, its states and who may move a document on; what must exist first; and what the
asking user may do. When the app has an official guide page for the DocType, its link is added
(checked once and remembered, so sites without internet just leave it out).
"""

import frappe
from frappe import _
from frappe.utils import get_url

from frappe_mcp.guards import TABLE_FIELDTYPES, ToolError, check_doctype, is_blocked
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import READ_ANNOTATIONS

MAX_REPORTS = 10
MAX_PREREQUISITES = 12
PERMISSION_TYPES = (
	"read",
	"create",
	"write",
	"submit",
	"cancel",
	"delete",
	"report",
	"export",
	"print",
	"email",
)
# official guides per app; a page exists for most of its main DocTypes, so each link is checked
DOCS_BASE = {
	"erpnext": "https://docs.frappe.io/erpnext/",
	"hrms": "https://docs.frappe.io/hr/",
	"crm": "https://docs.frappe.io/crm/",
	"helpdesk": "https://docs.frappe.io/helpdesk/",
	"lms": "https://docs.frappe.io/lms/",
	"lending": "https://docs.frappe.io/lending/",
}
DOCS_CACHE_SECONDS = 7 * 24 * 3600
DOCS_TIMEOUT_SECONDS = 2


def _slug(doctype):
	return doctype.lower().replace(" ", "-")


def _app_of(meta):
	return frappe.db.get_value("Module Def", meta.module, "app_name")


def _official_guide(app, doctype):
	"""The app's official guide page for this DocType, if one exists (checked once a week)."""
	base = DOCS_BASE.get(app)
	if not base:
		return None
	url = base + _slug(doctype)
	key = f"frappe_mcp:docs:{url}"
	known = frappe.cache.get_value(key)
	if known is not None:
		return url if known == "1" else None
	import requests

	try:
		ok = requests.head(url, timeout=DOCS_TIMEOUT_SECONDS, allow_redirects=True).status_code == 200
	except requests.RequestException:
		return None  # offline or slow: say nothing, try again next time
	frappe.cache.set_value(key, "1" if ok else "0", expires_in_sec=DOCS_CACHE_SECONDS)
	return url if ok else None


def _field(df, custom_names):
	out = {"field": df.fieldname, "label": df.label, "type": df.fieldtype}
	if df.options and df.fieldtype in ("Link", "Select", "Table", "Table MultiSelect", "Dynamic Link"):
		out["options"] = (
			df.options if df.fieldtype != "Select" else [o for o in df.options.split("\n") if o][:20]
		)
	if df.default:
		out["default"] = df.default
	if df.fieldname in custom_names:
		out["custom"] = True
	return out


# set by ERPNext from the party, company or price list, not typed by the user
AUTO_FIELDS = {
	"currency",
	"conversion_rate",
	"price_list_currency",
	"plc_conversion_rate",
	"selling_price_list",
	"buying_price_list",
	"debit_to",
	"credit_to",
	"party_account_currency",
	"company_currency",
	"letter_head",
	"naming_series",
	"status",
	"title",
	# line fields ERPNext fills from the item and the company
	"item_name",
	"description",
	"uom",
	"stock_uom",
	"conversion_factor",
	"income_account",
	"expense_account",
	"cost_center",
	"base_rate",
	"base_amount",
	"amount",
	"net_rate",
	"net_amount",
}
# not always marked required, but nearly every real document needs them
KEY_FIELDS = ("customer", "supplier", "employee", "party_type", "party")


def _is_auto(df):
	return bool(
		df.read_only
		or df.get("fetch_from")
		or df.default
		or df.fieldname in AUTO_FIELDS
		or (
			df.fieldtype in ("Float", "Currency")
			and ("conversion" in df.fieldname or "exchange_rate" in df.fieldname)
		)
	)


def _row_columns(child):
	"""The columns a user fills in a child table's grid (in list view, editable), marking the required."""
	cols = []
	for c in child.fields:
		if c.fieldtype in TABLE_FIELDTYPES or c.hidden or _is_auto(c):
			continue
		if c.in_list_view or c.reqd:
			col = {"field": c.fieldname, "label": c.label, "type": c.fieldtype}
			if c.reqd:
				col["required"] = True
			if c.fieldtype == "Link":
				col["options"] = c.options
			cols.append(col)
	return cols


def _required_fields(meta):
	"""(you_fill, set_automatically, required_when): what a new document needs, in form order."""
	custom = (
		set(frappe.get_all("Custom Field", filters={"dt": meta.name}, pluck="fieldname"))
		if frappe.db.exists("DocType", "Custom Field")
		else set()
	)
	you_fill, automatic, conditional = [], [], []
	for df in meta.fields:
		if df.fieldname == "amended_from" or (df.hidden and not df.reqd):
			continue
		if df.fieldname in KEY_FIELDS and not df.reqd and not _is_auto(df):
			entry = _field(df, custom)
			entry["usually_needed"] = True
			you_fill.append(entry)
			continue
		if df.reqd:
			if _is_auto(df) and df.fieldtype not in TABLE_FIELDTYPES:
				automatic.append(df.fieldname)
				continue
			entry = _field(df, custom)
			if df.fieldtype in TABLE_FIELDTYPES and df.options and not is_blocked(df.options):
				entry["row_columns"] = _row_columns(frappe.get_meta(df.options))
			you_fill.append(entry)
		elif df.get("mandatory_depends_on") and not _is_auto(df):
			entry = _field(df, custom)
			entry["required_when"] = df.mandatory_depends_on
			conditional.append(entry)
	return you_fill, automatic, conditional


def _naming(meta):
	df = meta.get_field("naming_series")
	if df and df.options:
		series = [o for o in df.options.split("\n") if o.strip()]
		return {"naming_series": series[:10], "default": df.default or (series[0] if series else None)}
	if meta.autoname:
		return {"rule": meta.autoname}
	return None


def _prerequisites(meta):
	"""Records a new document must point at (required Link fields), and whether any exist yet."""
	out, seen = [], set()
	for df in meta.fields:
		if not (df.reqd and df.fieldtype == "Link" and df.options) or df.options in seen:
			continue
		seen.add(df.options)
		target = df.options
		if is_blocked(target) or not frappe.db.exists("DocType", target):
			continue
		entry = {"field": df.fieldname, "doctype": target}
		if frappe.has_permission(target, "read"):
			entry["records"] = frappe.db.count(target) if not frappe.get_meta(target).issingle else None
			if entry["records"] == 0:
				entry["new_form"] = get_url(f"/app/{_slug(target)}/new")
		out.append(entry)
		if len(out) >= MAX_PREREQUISITES:
			break
	return out


def _workflow(doctype):
	name = frappe.db.get_value("Workflow", {"document_type": doctype, "is_active": 1}, "name")
	if not name or is_blocked("Workflow"):
		return None
	field = frappe.db.get_value("Workflow", name, "workflow_state_field")
	states = frappe.get_all(
		"Workflow Document State",
		filters={"parent": name},
		fields=["state", "doc_status"],
		order_by="idx asc",
	)
	transitions = frappe.get_all(
		"Workflow Transition",
		filters={"parent": name},
		fields=["state", "action", "next_state", "allowed"],
		order_by="idx asc",
	)
	my_roles = set(frappe.get_roles())
	return {
		"name": name,
		"state_field": field,
		"states": [s.state for s in states],
		"transitions": [
			{
				"from": t.state,
				"action": t.action,
				"to": t.next_state,
				"role": t.allowed,
				"you_can": t.allowed in my_roles,
			}
			for t in transitions
		],
	}


def _reports(doctype):
	from frappe_mcp.tools import _report_allowed

	out = []
	for r in frappe.get_all(
		"Report",
		filters={"ref_doctype": doctype, "disabled": 0},
		fields=["name", "report_type", "ref_doctype", "prepared_report"],
		order_by="name asc",
	):
		if not _report_allowed(r):
			out.append({"name": r.name, "link": get_url(f"/app/query-report/{r.name}")})
		if len(out) >= MAX_REPORTS:
			break
	return out


def how_to(*, doctype, name=None):
	meta = check_doctype(doctype, "read")
	doctype = meta.name
	slug = _slug(doctype)
	app = _app_of(meta)
	can = {p: bool(frappe.has_permission(doctype, p)) for p in PERMISSION_TYPES}

	links = {}
	if meta.issingle:
		links["settings"] = get_url(f"/app/{slug}")
	else:
		links["list"] = get_url(f"/app/{slug}")
		if can["create"]:
			links["new"] = get_url(f"/app/{slug}/new")
		if can["report"]:
			links["report_view"] = get_url(f"/app/{slug}/view/report")
	if name:
		if not frappe.db.exists(doctype, name):
			raise ToolError(_("{0} {1} not found").format(doctype, name))
		frappe.get_doc(doctype, name).check_permission("read")
		links["document"] = get_url(f"/app/{slug}/{name}")

	required, automatic, conditional = _required_fields(meta)
	steps = []
	if meta.is_submittable:
		steps.append(_("Fill the required fields and save: it is saved as a Draft."))
		steps.append(_("Submit it to make it final (it posts to the ledgers where it has any)."))
		steps.append(_("A submitted document cannot be edited: Cancel it, then Amend to correct it."))
	elif not meta.issingle:
		steps.append(_("Fill the required fields and save; it can be edited later."))

	guide = _official_guide(app, doctype)
	return jsonable(
		{
			"doctype": doctype,
			"app": app,
			"module": meta.module,
			"description": meta.description or None,
			"frappe_version": frappe.__version__,
			"links": links,
			"you_can": [p for p, ok in can.items() if ok],
			"you_cannot": [p for p, ok in can.items() if not ok],
			"you_fill": required,
			"set_automatically": automatic,
			"required_when": conditional,
			"naming": _naming(meta),
			"must_exist_first": _prerequisites(meta),
			"workflow": _workflow(doctype),
			"steps": steps,
			"reports": _reports(doctype),
			**({"official_guide": guide} if guide else {}),
			"present_as": _(
				"Answer in the user's words with the steps for THIS site: give 'new' (or 'document') as a "
				"clickable link first, name the required fields including custom ones, say what must exist "
				"first (with its link), and who approves under the workflow. Offer to do it for them when "
				"writes are allowed. Add the official guide link last, if present."
			),
		}
	)


HOWTO_TOOLS = {
	"how_to": {
		"func": how_to,
		"annotations": READ_ANNOTATIONS,
		"title": "How To",
		"description": (
			'When a user asks how to do something ("how do I make an invoice?", "where do I add a '
			'supplier?", "how is leave approved here?"): the steps for THIS site, for one DocType. Returns '
			"direct links (new form, list, report view, a given document), the fields this site requires "
			"including custom ones, the naming series, what must exist first, the active workflow with "
			"who may approve each step, what the user may do, related reports, and the official guide page "
			"when one exists. Use the DocType the question is about (find it with describe_app or "
			"list_doctypes if unsure)."
		),
		"inputSchema": schema(
			{
				"doctype": {
					"type": "string",
					"description": "DocType the question is about, e.g. 'Sales Invoice'",
				},
				"name": {"type": "string", "description": "Optional: an existing document to link to"},
			},
			["doctype"],
		),
	},
}
