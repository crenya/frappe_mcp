"""Read-only ERPNext summary tools: answers that would otherwise take many search/aggregate calls.

They run as the session user through `frappe.get_list` (role and user permissions apply) and are
listed only when their DocTypes exist, so the app keeps working without ERPNext.
"""

import frappe
from frappe import _
from frappe.utils import date_diff, flt, getdate, today

from frappe_mcp.guards import (
	ToolError,
	add_reference_filters,
	check_doctype,
	clamp_limit,
	get_fieldtype,
	readable_permlevels,
	validate_fields,
)
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import READ_ANNOTATIONS

# documents read per call before the summary is marked truncated
MAX_SCANNED = 5000
AGING_BUCKETS = (
	("not_due", None, 0),
	("1_30", 1, 30),
	("31_60", 31, 60),
	("61_90", 61, 90),
	("over_90", 91, None),
)


def aging_bucket(days_overdue):
	for key, low, high in AGING_BUCKETS:
		if (low is None or days_overdue >= low) and (high is None or days_overdue <= high):
			return key


def _as_of(value):
	if value in (None, ""):
		return getdate(today())
	try:
		return getdate(value)
	except Exception:
		raise ToolError(_("as_of must be a date (YYYY-MM-DD)"))


def readable_fields(doctype, wanted):
	"""The fields of `wanted` that exist on `doctype` and the user may read (ERPNext versions and
	customisations differ, so optional fields are dropped instead of failing the call)."""
	meta = frappe.get_meta(doctype)
	permlevels = readable_permlevels(meta)
	out = []
	for field in wanted:
		try:
			get_fieldtype(meta, field, permlevels)
		except ToolError:
			continue
		out.append(field)
	return out


def section(fn, *args, **kwargs):
	"""Run one part of a combined answer; a part the user may not read becomes {"error": ...}."""
	try:
		return fn(*args, **kwargs)
	except (ToolError, frappe.PermissionError) as e:
		return {"error": str(e) or _("Not permitted")}


def lead_source_field():
	"""Lead's source field: `source` up to ERPNext v15, `utm_source` from v16."""
	meta = frappe.get_meta("Lead")
	return next((f for f in ("source", "utm_source") if meta.has_field(f)), None)


def query(doctype, filters, wanted, order_by=None, limit=None):
	"""Permission-checked list query on the readable subset of `wanted`."""
	meta = check_doctype(doctype)
	return frappe.get_list(
		doctype,
		filters=add_reference_filters(meta, filters),
		fields=readable_fields(doctype, wanted),
		order_by=order_by,
		limit_page_length=limit or MAX_SCANNED,
	)


def _scan(doctype, filters, fields, order_by):
	meta = check_doctype(doctype)
	validate_fields(doctype, fields)
	rows = frappe.get_list(
		doctype,
		filters=add_reference_filters(meta, filters),
		fields=fields,
		order_by=order_by,
		limit_page_length=MAX_SCANNED + 1,
	)
	return rows[:MAX_SCANNED], len(rows) > MAX_SCANNED


def summarize_receivables(invoices, as_of, limit):
	"""Group outstanding invoices by (customer, currency) into aging buckets."""
	parties = {}
	for inv in invoices:
		days = date_diff(as_of, inv.due_date or inv.posting_date)
		key = (inv.customer, inv.currency)
		party = parties.setdefault(
			key,
			{
				"customer": inv.customer,
				"customer_name": inv.customer_name,
				"currency": inv.currency,
				"outstanding": 0.0,
				"overdue": 0.0,
				**{bucket: 0.0 for bucket, _low, _high in AGING_BUCKETS},
				"invoice_count": 0,
				"max_days_overdue": 0,
				"oldest_overdue_invoice": None,
			},
		)
		amount = flt(inv.outstanding_amount)
		party[aging_bucket(days)] += amount
		party["outstanding"] += amount
		party["invoice_count"] += 1
		if days > 0:
			party["overdue"] += amount
			if days > party["max_days_overdue"]:
				party["max_days_overdue"] = days
				party["oldest_overdue_invoice"] = inv.name

	rows = sorted(parties.values(), key=lambda p: (-p["overdue"], -p["outstanding"]))
	totals = {}
	for party in rows:
		total = totals.setdefault(
			party["currency"],
			{"outstanding": 0.0, "overdue": 0.0, **{b: 0.0 for b, _low, _high in AGING_BUCKETS}},
		)
		for field in total:
			total[field] += party[field]
	return rows[:limit], totals, len(rows)


def receivables_summary(*, company=None, customer=None, as_of=None, min_days_overdue=None, limit=None):
	as_of = _as_of(as_of)
	limit = clamp_limit(limit)
	# as of a date: invoices dated after it are not owed yet (as in ERPNext's Accounts Receivable)
	filters = [["docstatus", "=", 1], ["outstanding_amount", ">", 0], ["posting_date", "<=", as_of]]
	if company:
		filters.append(["company", "=", company])
	if customer:
		filters.append(["customer", "=", customer])
	if min_days_overdue:
		filters.append(["due_date", "<=", frappe.utils.add_days(as_of, -int(min_days_overdue))])

	invoices, truncated = _scan(
		"Sales Invoice",
		filters,
		["name", "customer", "customer_name", "currency", "posting_date", "due_date", "outstanding_amount"],
		"due_date asc",
	)
	rows, totals, customer_count = summarize_receivables(invoices, as_of, limit)
	return jsonable(
		{
			"as_of": as_of,
			"buckets": [b for b, _low, _high in AGING_BUCKETS],
			"rows": rows,
			"totals_by_currency": totals,
			"customer_count": customer_count,
			"invoices_scanned": len(invoices),
			"truncated": truncated,
			"note": _(
				"Amounts are in invoice currency. Credit notes and unallocated payments are not netted; "
				"use run_report 'Accounts Receivable' for the ledger view."
			),
		}
	)


def overdue_purchase_orders(*, company=None, supplier=None, as_of=None, min_days_late=None, limit=None):
	as_of = _as_of(as_of)
	limit = clamp_limit(limit)
	cutoff = frappe.utils.add_days(as_of, -max(int(min_days_late or 0), 1))
	filters = [
		["docstatus", "=", 1],
		["per_received", "<", 100],
		["status", "not in", ["Closed", "Completed", "On Hold", "Delivered"]],
		["schedule_date", "<=", cutoff],
	]
	if company:
		filters.append(["company", "=", company])
	if supplier:
		filters.append(["supplier", "=", supplier])

	orders, truncated = _scan(
		"Purchase Order",
		filters,
		[
			"name",
			"supplier",
			"supplier_name",
			"transaction_date",
			"schedule_date",
			"currency",
			"grand_total",
			"per_received",
			"status",
		],
		"schedule_date asc",
	)
	suppliers = {}
	for po in orders:
		po.days_late = date_diff(as_of, po.schedule_date)
		s = suppliers.setdefault(
			po.supplier,
			{"supplier": po.supplier, "supplier_name": po.supplier_name, "orders": 0, "max_days_late": 0},
		)
		s["orders"] += 1
		s["max_days_late"] = max(s["max_days_late"], po.days_late)

	return jsonable(
		{
			"as_of": as_of,
			"rows": orders[:limit],
			"order_count": len(orders),
			"suppliers": sorted(suppliers.values(), key=lambda s: (-s["max_days_late"], -s["orders"])),
			"truncated": truncated,
			"note": _(
				"schedule_date is the order's Required By date; lines may have their own dates "
				"(get_document shows items with received_qty)."
			),
		}
	)


_DATE = {"type": "string", "description": "YYYY-MM-DD, default today"}
_LIMIT = {"type": "integer", "minimum": 1, "description": "Max rows (capped by MCP Settings)"}
_COMPANY = {"type": "string", "description": "Company name; all permitted companies when omitted"}

BUSINESS_TOOLS = {
	"receivables_summary": {
		"func": receivables_summary,
		"requires": ["Sales Invoice"],
		"annotations": READ_ANNOTATIONS,
		"title": "Receivables Summary",
		"description": (
			"Accounts receivable aging: unpaid submitted Sales Invoices grouped by customer and "
			"currency into buckets by days past due date (not_due, 1_30, 31_60, 61_90, over_90), "
			"largest overdue first, with totals, for collections, AR follow-up and cash forecasts."
		),
		"inputSchema": schema(
			{
				"company": _COMPANY,
				"customer": {"type": "string"},
				"as_of": _DATE,
				"min_days_overdue": {
					"type": "integer",
					"minimum": 0,
					"description": "Only invoices at least this late",
				},
				"limit": _LIMIT,
			}
		),
	},
	"overdue_purchase_orders": {
		"func": overdue_purchase_orders,
		"requires": ["Purchase Order"],
		"annotations": READ_ANNOTATIONS,
		"title": "Overdue Purchase Orders",
		"description": (
			"Submitted Purchase Orders not fully received whose Required By date has passed, oldest "
			"first, with days late and a per-supplier summary."
		),
		"inputSchema": schema(
			{
				"company": _COMPANY,
				"supplier": {"type": "string"},
				"as_of": _DATE,
				"min_days_late": {"type": "integer", "minimum": 0},
				"limit": _LIMIT,
			}
		),
	},
}
