"""Read-only "why did it change?": one measure over two periods, and what moved it.

The tool returns numbers only (the totals of both periods, the change, the biggest drivers up and
down, what is new and what was lost, and what the listed drivers leave unexplained); the assistant
writes the explanation from them. Everything goes through `aggregate`, so it runs as the session user
with role and user permissions, and costs one grouped query per period per dimension, not one per key.
Only submitted documents count; credit notes carry negative base_* values, so a plain sum nets them.
"""

import frappe
from frappe import _
from frappe.utils import add_days, date_diff, flt, getdate

from frappe_mcp.basis import answer_basis
from frappe_mcp.dashboard_tools import _company_for
from frappe_mcp.guards import ToolError, check_doctype
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import READ_ANNOTATIONS

MAX_GROUPS = 5000  # keys read per period and dimension, as the other grouped tools scan
DEFAULT_LIMIT = 5
MAX_LIMIT = 20
NOT_SET = "(not set)"

# What each measure becomes on a child table's rows; None when there is no matching column
MEASURES = {
	"base_net_total": "base_net_amount",
	"base_total": "base_amount",
	"base_grand_total": None,
}
# To add a DocType: give its date field. Its dimensions are found from its own metadata.
DOCTYPES = {
	"Sales Invoice": {"date": "posting_date"},
	"Sales Order": {"date": "transaction_date"},
	"Purchase Invoice": {"date": "posting_date"},
	"Purchase Order": {"date": "transaction_date"},
}
# Child tables whose rows are summed when breaking down by one of their Link fields, with the column
# each measure becomes there (sales_team is of the net total, by allocated_amount)
CHILD_TABLES = {
	"items": dict(MEASURES),
	"sales_team": {"base_net_total": "allocated_amount"},
}
# Link fields that say nothing about why a figure moved
NOISE_FIELDS = ("company", "currency", "amended_from", "return_against", "price_list_currency")
NOISE_OPTIONS = (
	"Company",
	"Currency",
	"Account",
	"Fiscal Year",
	"Print Heading",
	"Letter Head",
	"Language",
	"Terms and Conditions",
	"Address",
	"Contact",
	"Payment Terms Template",
	"Price List",
	"Tax Category",
	"Mode of Payment",
	"UOM",
)
# kept first in the list the assistant sees
USUAL = (
	"customer",
	"supplier",
	"territory",
	"item_group",
	"item_code",
	"sales_person",
	"cost_center",
	"project",
)


def _dimensions(doctype):
	"""{name: {child, amounts, label_doctype, label_field}} from the Link fields of the DocType (and of
	its item and sales team rows): customer, supplier, territory, cost centre, project, a custom
	app's links, item group, item code... A parent field wins a name both have."""
	found = {}

	def add(meta, child=None):
		for df in meta.fields:
			if df.fieldtype != "Link" or not df.options:
				continue
			if df.fieldname in NOISE_FIELDS or df.options in NOISE_OPTIONS or df.fieldname in found:
				continue
			title = (
				frappe.get_meta(df.options).title_field if frappe.db.exists("DocType", df.options) else None
			)
			found[df.fieldname] = {
				"child": child,
				"amounts": CHILD_TABLES.get(child),
				"label_doctype": df.options if title and title != "name" else None,
				"label_field": title,
			}

	meta = frappe.get_meta(doctype)
	add(meta)
	for table in CHILD_TABLES:
		df = meta.get_field(table)
		if df and df.fieldtype == "Table":
			add(frappe.get_meta(df.options), table)
	usual = [k for k in USUAL if k in found]
	return {k: found[k] for k in (*usual, *sorted(set(found) - set(usual)))}


def _period(value, name):
	if not isinstance(value, dict) or not value.get("from") or not value.get("to"):
		raise ToolError(_("{0} must be an object {{from, to}} of dates (YYYY-MM-DD)").format(name))
	try:
		start, end = getdate(value["from"]), getdate(value["to"])
	except Exception:
		raise ToolError(_("{0} must hold dates as YYYY-MM-DD").format(name))
	if start > end:
		raise ToolError(_("{0}: from is after to").format(name))
	return start, end


def _user_filters(filters):
	"""The extra filters as a list of [field, op, value] on the document itself."""
	if not filters:
		return []
	if isinstance(filters, dict):
		filters = [[k, *v] if isinstance(v, list | tuple) else [k, "=", v] for k, v in filters.items()]
	if not isinstance(filters, list | tuple) or any(not isinstance(f, list | tuple) for f in filters):
		raise ToolError(_("filters must be an object or a list of [field, operator, value]"))
	if any(len(f) != 3 for f in filters):
		raise ToolError(_("filters here work on the document's own fields, not on a child table"))
	return [list(f) for f in filters]


def _ask(doctype, filters, measure_field, group_by=None, child=None, count=False):
	from frappe_mcp.tools import aggregate

	metrics = [{"function": "sum", "field": measure_field}]
	if count:
		metrics.append({"function": "count", "field": "name"})
	return aggregate(
		doctype=doctype,
		metrics=metrics,
		group_by=group_by,
		filters=filters,
		order_by=f"sum_{measure_field} desc" if group_by else None,
		limit=MAX_GROUPS if group_by else 1000,
		child=child,
		row_cap=MAX_GROUPS,
	)["rows"]


def _totals(doctype, meta, filters, measure):
	"""{total, count} of the period: returns subtract from the total and are left out of the count."""
	by_return = meta.has_field("is_return")
	rows = _ask(doctype, filters, measure, "is_return" if by_return else None, count=True)
	total = sum(flt(r.get(f"sum_{measure}")) for r in rows)
	count = sum(int(r.get("count_name") or 0) for r in rows if not r.get("is_return"))
	return {"total": total, "count": count}


def _groups(doctype, filters, measure_field, dimension, spec):
	"""{key: amount} for one period, from one grouped query, and whether the row cap cut it short."""
	rows = _ask(doctype, filters, measure_field, dimension, spec.get("child"))
	amounts = {}
	for r in rows:
		key = r.get(dimension)
		amounts[key] = amounts.get(key, 0.0) + flt(r.get(f"sum_{measure_field}"))
	return amounts, len(rows) >= MAX_GROUPS


def _labels(spec, keys):
	"""Display names for `keys` (customer_name for a customer), one query; the key where unreadable."""
	labels = {k: k or NOT_SET for k in keys}
	doctype, field = spec["label_doctype"], spec["label_field"]
	if not doctype or not keys:
		return labels
	try:
		for r in frappe.get_list(
			doctype,
			filters={"name": ["in", [k for k in keys if k]]},
			fields=["name", field],
			limit_page_length=len(keys),
		):
			labels[r.name] = r.get(field) or r.name
	except frappe.PermissionError:
		frappe.clear_last_message()
	return labels


def _move(change, total_change):
	return None if abs(total_change) < 0.005 else round(change / total_change, 4)


def compare_periods(
	*,
	doctype,
	current,
	by,
	previous=None,
	measure="base_net_total",
	company=None,
	filters=None,
	limit=None,
):
	if doctype not in DOCTYPES:
		raise ToolError(_("doctype must be one of {0}").format(", ".join(DOCTYPES)))
	config = DOCTYPES[doctype]
	meta = check_doctype(doctype)
	if measure not in MEASURES:
		raise ToolError(_("measure must be one of {0}").format(", ".join(MEASURES)))
	dimensions = _dimensions(doctype)
	if by not in dimensions:
		raise ToolError(_("by must be one of {0} for {1}").format(", ".join(dimensions), doctype))
	spec = dimensions[by]
	measure_field = measure
	if spec["child"]:
		measure_field = spec["amounts"].get(measure)
		if measure_field is None:
			raise ToolError(_("{0} is not available by {1}; use base_net_total").format(measure, by))
	try:
		limit = DEFAULT_LIMIT if limit is None else max(1, min(int(limit), MAX_LIMIT))
	except (TypeError, ValueError):
		limit = DEFAULT_LIMIT

	start, end = _period(current, "current")
	if previous:
		prev_start, prev_end = _period(previous, "previous")
	else:
		days = date_diff(end, start) + 1
		prev_end = add_days(start, -1)
		prev_start = add_days(prev_end, -(days - 1))
	company = _company_for(company)
	extra = _user_filters(filters)

	def period_filters(frm, to):
		return [
			["docstatus", "=", 1],
			["company", "=", company],
			[config["date"], "between", [str(frm), str(to)]],
			*extra,
		]

	now_filters, before_filters = period_filters(start, end), period_filters(prev_start, prev_end)
	now = _totals(doctype, meta, now_filters, measure)
	before = _totals(doctype, meta, before_filters, measure)
	now_by, cut_now = _groups(doctype, now_filters, measure_field, by, spec)
	before_by, cut_before = _groups(doctype, before_filters, measure_field, by, spec)

	change = now["total"] - before["total"]
	both = [k for k in now_by if k in before_by]
	moves = {k: now_by[k] - before_by[k] for k in both}
	only_now = sorted((k for k in now_by if k not in before_by), key=lambda k: -now_by[k])[:limit]
	only_before = sorted((k for k in before_by if k not in now_by), key=lambda k: -before_by[k])[:limit]
	up = sorted((k for k in both if moves[k] > 0), key=lambda k: -moves[k])[:limit]
	down = sorted((k for k in both if moves[k] < 0), key=lambda k: moves[k])[:limit]
	labels = _labels(spec, [*up, *down, *only_now, *only_before])

	def line(key):
		cur, prev = now_by.get(key, 0.0), before_by.get(key, 0.0)
		return {
			"key": key,
			"label": labels[key],
			"current": round(cur, 2),
			"previous": round(prev, 2),
			"change": round(cur - prev, 2),
			"share_of_change": _move(cur - prev, change),
		}

	lines = {
		name: [line(k) for k in keys]
		for name, keys in (("up", up), ("down", down), ("new", only_now), ("lost", only_before))
	}
	explained = sum(item["change"] for items in lines.values() for item in items)
	out = {
		"doctype": doctype,
		"measure": measure,
		"company": company,
		"currency": frappe.get_cached_value("Company", company, "default_currency"),
		"current": {"from": str(start), "to": str(end), **_round(now)},
		"previous": {"from": str(prev_start), "to": str(prev_end), **_round(before)},
		"change": round(change, 2) + 0.0,
		"change_pct": None if abs(before["total"]) < 0.005 else round(change / abs(before["total"]) * 100, 2),
		"by": by,
		"drivers_up": lines["up"],
		"drivers_down": lines["down"],
		"new": lines["new"],
		"lost": lines["lost"],
		"other_change": round(change - explained, 2) + 0.0,
		"basis_current": answer_basis(meta, now_filters),
		"basis_previous": answer_basis(meta, before_filters),
	}
	if cut_now or cut_before:
		out["note"] = _(
			"More than {0} {1} values in a period: the smallest were not read, so they fall into other_change."
		).format(MAX_GROUPS, by)
	return jsonable(out)


def _round(period):
	return {"total": round(period["total"], 2), "count": period["count"]}


COMPARE_TOOLS = {
	"compare_periods": {
		"func": compare_periods,
		"requires": ["Sales Invoice"],
		"annotations": READ_ANNOTATIONS,
		"title": "Compare Periods",
		"description": (
			"Why did a figure change between two periods: the totals of both, the change and its percentage, "
			"the biggest drivers up and down by customer, supplier, item group, item, territory or sales "
			"person, what is new and what was lost, and the part the listed drivers leave unexplained "
			"(other_change). Submitted documents only; credit notes net off. Numbers only: explain from "
			"them and never invent a cause. Each period carries a basis for checking it against the records."
		),
		"inputSchema": schema(
			{
				"doctype": {"type": "string", "enum": list(DOCTYPES)},
				"measure": {
					"type": "string",
					"enum": list(MEASURES),
					"description": "Default base_net_total, in company currency; base_grand_total only by customer, supplier or territory",
				},
				"current": {
					"type": "object",
					"description": "{from, to} as YYYY-MM-DD",
					"properties": {"from": {"type": "string"}, "to": {"type": "string"}},
					"required": ["from", "to"],
				},
				"previous": {
					"type": "object",
					"description": "{from, to}; default the same number of days immediately before current",
					"properties": {"from": {"type": "string"}, "to": {"type": "string"}},
					"required": ["from", "to"],
				},
				"by": {
					"type": "string",
					"description": (
						"What to break the change down by: any Link field of the document or of its items "
						"or sales team, e.g. customer, supplier, territory, item_group, item_code, "
						"sales_person, cost_center, project, or a custom link. An unsuitable name is "
						"refused with the valid ones for that DocType."
					),
				},
				"company": {"type": "string", "description": "Default the user's default company"},
				"filters": {
					"description": "Extra filters on the document, an object {field: value | [operator, value]} or a list of [field, operator, value] (not on child tables)",
					"type": ["object", "array"],
				},
				"limit": {
					"type": "integer",
					"minimum": 1,
					"maximum": MAX_LIMIT,
					"description": f"Drivers per list, default {DEFAULT_LIMIT}",
				},
			},
			required=["doctype", "current", "by"],
		),
	},
}
