"""Read-only Sales and CRM answers: one customer at a glance, and the lead / opportunity pipeline
(ERPNext Lead and Opportunity, and the Frappe CRM app's CRM Lead and CRM Deal when installed).

Each part of an answer is permission-checked on its own: a part the user may not read is
returned as {"error": ...} instead of failing the whole call.
"""

import frappe
from frappe import _
from frappe.utils import add_days, date_diff, flt, getdate, today

from frappe_mcp.business_tools import (
	_as_of,
	lead_source_field,
	query,
	readable_fields,
	receivables_summary,
	section,
)
from frappe_mcp.guards import ToolError, add_reference_filters, check_doctype, clamp_limit, no_permission
from frappe_mcp.utils import jsonable, schema, sql_function
from frappe_mcp.write_tools import READ_ANNOTATIONS

OPEN_OPPORTUNITY = ["Open", "Replied", "Quotation"]
UNWORKED_LEAD = ["Lead", "Open"]
CLOSED_LEAD = ["Converted", "Do Not Contact", "Lost Quotation", "Opportunity", "Quotation"]


def _customer_profile(customer):
	check_doctype("Customer")
	if not frappe.db.exists("Customer", customer):
		raise ToolError(_("Customer {0} not found").format(customer))
	doc = frappe.get_doc("Customer", customer)
	if not doc.has_permission("read"):
		raise no_permission(doc, "read")
	doc.apply_fieldlevel_read_permissions()
	fields = readable_fields(
		"Customer",
		[
			"customer_name",
			"customer_type",
			"customer_group",
			"territory",
			"default_currency",
			"payment_terms",
			"email_id",
			"mobile_no",
			"disabled",
			"creation",
		],
	)
	profile = {"name": doc.name, **{f: doc.get(f) for f in fields}}
	if doc.get("credit_limits"):  # emptied above when its permlevel is not readable
		profile["credit_limits"] = [
			{"company": row.company, "credit_limit": row.credit_limit}
			for row in doc.get("credit_limits") or []
		]
	return profile


def _sales_totals(customer, as_of):
	meta = check_doctype("Sales Invoice")
	if not readable_fields("Sales Invoice", ["base_grand_total"]):
		raise ToolError(_("No permission to read Sales Invoice totals"))

	def total(start, end):
		filters = [
			["customer", "=", customer],
			["docstatus", "=", 1],
			["posting_date", ">", start],
			["posting_date", "<=", end],
		]
		rows = frappe.get_list(
			"Sales Invoice",
			filters=add_reference_filters(meta, filters),
			fields=[
				sql_function("sum", "base_grand_total", "total"),
				sql_function("count", "name", "invoices"),
			],
		)
		row = rows[0] if rows else {}
		return {"total": flt(row.get("total")), "invoices": int(row.get("invoices") or 0)}

	year_ago = add_days(as_of, -365)
	return {
		"last_12_months": total(year_ago, as_of),
		"previous_12_months": total(add_days(year_ago, -365), year_ago),
		"currency": "company currency",
	}


def customer_360(*, customer, as_of=None):
	if not isinstance(customer, str) or not customer:
		raise ToolError(_("customer must be a non-empty string"))
	as_of = _as_of(as_of)
	profile = _customer_profile(customer)  # unknown or unreadable customer fails the whole call

	result = {
		"customer": profile,
		"receivables": section(receivables_summary, customer=customer, as_of=as_of),
		"sales": section(_sales_totals, customer, as_of),
		"recent_sales_orders": section(
			query,
			"Sales Order",
			[["customer", "=", customer], ["docstatus", "=", 1]],
			["name", "transaction_date", "status", "currency", "grand_total", "per_delivered", "per_billed"],
			"transaction_date desc",
			5,
		),
		"open_quotations": section(
			query,
			"Quotation",
			[["quotation_to", "=", "Customer"], ["party_name", "=", customer], ["status", "=", "Open"]],
			["name", "transaction_date", "valid_till", "currency", "grand_total", "docstatus"],
			"transaction_date desc",
			10,
		),
		"open_opportunities": section(
			query,
			"Opportunity",
			[
				["opportunity_from", "=", "Customer"],
				["party_name", "=", customer],
				["status", "in", OPEN_OPPORTUNITY],
			],
			["name", "status", "sales_stage", "opportunity_amount", "currency", "expected_closing"],
			"modified desc",
			10,
		),
		"last_payment": section(
			query,
			"Payment Entry",
			[
				["party_type", "=", "Customer"],
				["party", "=", customer],
				["payment_type", "=", "Receive"],
				["docstatus", "=", 1],
			],
			["name", "posting_date", "paid_amount", "paid_from_account_currency", "mode_of_payment"],
			"posting_date desc",
			1,
		),
	}
	return jsonable({"as_of": as_of, **result})


def _opportunities(company, owner, as_of, stale_days, limit):
	filters = [["status", "in", OPEN_OPPORTUNITY]]
	if company:
		filters.append(["company", "=", company])
	if owner:
		filters.append(["opportunity_owner", "=", owner])
	rows = query(
		"Opportunity",
		filters,
		[
			"name",
			"title",
			"opportunity_from",
			"party_name",
			"customer_name",
			"status",
			"sales_stage",
			"opportunity_owner",
			"currency",
			"opportunity_amount",
			"base_opportunity_amount",
			"probability",
			"expected_closing",
			"modified",
		],
		"expected_closing asc",
	)
	stages, overdue, stale = {}, [], []
	for row in rows:
		stage = row.get("sales_stage") or _("(no stage)")
		bucket = stages.setdefault(stage, {"sales_stage": stage, "count": 0, "amount": 0.0, "weighted": 0.0})
		amount = flt(row.get("base_opportunity_amount") or row.get("opportunity_amount"))
		bucket["count"] += 1
		bucket["amount"] += amount
		bucket["weighted"] += amount * flt(row.get("probability")) / 100
		if row.get("expected_closing") and getdate(row.expected_closing) < as_of:
			row.days_past_closing = date_diff(as_of, row.expected_closing)
			overdue.append(row)
		idle = date_diff(as_of, row.modified)
		if idle >= stale_days:
			row.days_idle = idle
			stale.append(row)
	return {
		"open_count": len(rows),
		"by_stage": sorted(stages.values(), key=lambda s: -s["amount"]),
		"past_expected_closing": overdue[:limit],
		"stale": sorted(stale, key=lambda r: -r.days_idle)[:limit],
		"amount_currency": "company currency where available",
	}


def _leads(company, owner, as_of, stale_days, limit):
	source_field = lead_source_field()
	filters = [["status", "not in", CLOSED_LEAD]]
	if company and readable_fields("Lead", ["company"]):
		filters.append(["company", "=", company])
	if owner:
		filters.append(["lead_owner", "=", owner])
	rows = query(
		"Lead",
		filters,
		[
			"name",
			"lead_name",
			"company_name",
			"status",
			*([source_field] if source_field else []),
			"lead_owner",
			"email_id",
			"creation",
			"modified",
		],
		"creation desc",
	)
	sources, unworked = {}, []
	for row in rows:
		if source_field and source_field != "source":
			row["source"] = row.pop(source_field, None)
		source = row.get("source") or _("(no source)")
		sources[source] = sources.get(source, 0) + 1
		if row.get("status") in UNWORKED_LEAD:
			row.days_waiting = date_diff(as_of, row.creation)
			unworked.append(row)
	return {
		"open_count": len(rows),
		"not_contacted_rule": _("status Lead or Open, oldest first"),
		"by_source": [{"source": k, "count": v} for k, v in sorted(sources.items(), key=lambda kv: -kv[1])],
		"not_contacted": sorted(unworked, key=lambda r: -r.days_waiting)[:limit],
	}


def _status_types(doctype):
	"""Frappe CRM statuses are records with a type (Open, Ongoing, On Hold, Won, Lost) and, for deals,
	a probability; older versions have no type, so Won/Lost are recognised by name."""
	fields = ["name"] + [f for f in ("type", "probability") if frappe.get_meta(doctype).has_field(f)]
	rows = frappe.get_all(doctype, fields=fields)
	for row in rows:
		row.type = row.get("type") or (row.name if row.name in ("Won", "Lost") else "Open")
	return {row.name: row for row in rows}


def _crm_deals(owner, as_of, stale_days, limit):
	statuses = _status_types("CRM Deal Status")
	closed = [name for name, row in statuses.items() if row.type in ("Won", "Lost")]
	filters = [["status", "not in", closed or [""]]]
	if owner:
		filters.append(["deal_owner", "=", owner])
	rows = query(
		"CRM Deal",
		filters,
		[
			"name",
			"organization",
			"lead_name",
			"status",
			"deal_owner",
			"currency",
			"exchange_rate",
			"deal_value",
			"expected_deal_value",
			"annual_revenue",
			"probability",
			"expected_closure_date",
			"sla_status",
			"response_by",
			"modified",
		],
		"modified desc",
	)
	stages, overdue, stale, sla_failed = {}, [], [], []
	for row in rows:
		status = statuses.get(row.status) or frappe._dict()
		amount = flt(row.get("deal_value") or row.get("expected_deal_value") or row.get("annual_revenue"))
		amount *= flt(row.get("exchange_rate")) or 1
		probability = flt(row.get("probability") or status.get("probability"))
		bucket = stages.setdefault(
			row.status,
			{"status": row.status, "type": status.get("type"), "count": 0, "amount": 0.0, "weighted": 0.0},
		)
		bucket["count"] += 1
		bucket["amount"] += amount
		bucket["weighted"] += amount * probability / 100
		if row.get("expected_closure_date") and getdate(row.expected_closure_date) < as_of:
			row.days_past_closing = date_diff(as_of, row.expected_closure_date)
			overdue.append(row)
		idle = date_diff(as_of, row.modified)
		if idle >= stale_days:
			row.days_idle = idle
			stale.append(row)
		if row.get("sla_status") == "Failed":
			sla_failed.append(row)
	return {
		"open_count": len(rows),
		"by_status": sorted(stages.values(), key=lambda s: -s["amount"]),
		"past_expected_closing": sorted(overdue, key=lambda r: -r.days_past_closing)[:limit],
		"stale": sorted(stale, key=lambda r: -r.days_idle)[:limit],
		"sla_failed": sla_failed[:limit],
		"amount_currency": "base currency (deal value x exchange rate)",
	}


def _crm_leads(owner, as_of, limit):
	statuses = _status_types("CRM Lead Status")
	closed = [name for name, row in statuses.items() if row.type in ("Won", "Lost")]
	filters = [["converted", "=", 0], ["status", "not in", closed or [""]]]
	if owner:
		filters.append(["lead_owner", "=", owner])
	rows = query(
		"CRM Lead",
		filters,
		[
			"name",
			"lead_name",
			"organization",
			"status",
			"source",
			"lead_owner",
			"email",
			"mobile_no",
			"lead_temperature",
			"sla_status",
			"first_responded_on",
			"creation",
			"modified",
		],
		"creation desc",
	)
	sources, unworked = {}, []
	for row in rows:
		source = row.get("source") or _("(no source)")
		sources[source] = sources.get(source, 0) + 1
		status_type = (statuses.get(row.status) or frappe._dict()).get("type")
		if status_type == "Open" or ("first_responded_on" in row and not row.first_responded_on):
			row.days_waiting = date_diff(as_of, row.creation)
			unworked.append(row)
	return {
		"open_count": len(rows),
		"not_contacted_rule": _("status of type Open, or no first response yet; oldest first"),
		"by_source": [{"source": k, "count": v} for k, v in sorted(sources.items(), key=lambda kv: -kv[1])],
		"not_contacted": sorted(unworked, key=lambda r: -r.days_waiting)[:limit],
		"sla_failed": [r for r in rows if r.get("sla_status") == "Failed"][:limit],
	}


def crm_pipeline(*, company=None, owner=None, as_of=None, stale_days=None, limit=None):
	as_of = _as_of(as_of)
	limit = clamp_limit(limit)
	try:
		stale_days = int(stale_days or 14)
	except (TypeError, ValueError):
		raise ToolError(_("stale_days must be an integer"))
	if stale_days < 1:
		raise ToolError(_("stale_days must be at least 1"))
	return jsonable(
		{
			"as_of": getdate(as_of),
			"stale_days": stale_days,
			**_present(
				"Opportunity", opportunities=lambda: _opportunities(company, owner, as_of, stale_days, limit)
			),
			**_present("Lead", leads=lambda: _leads(company, owner, as_of, stale_days, limit)),
			**_present("CRM Deal", crm_deals=lambda: _crm_deals(owner, as_of, stale_days, limit)),
			**_present("CRM Lead", crm_leads=lambda: _crm_leads(owner, as_of, limit)),
		}
	)


def _present(doctype, **part):
	"""The part, run as a section, when its DocType exists (ERPNext and Frappe CRM are optional)."""
	if not frappe.db.exists("DocType", doctype):
		return {}
	return {key: section(fn) for key, fn in part.items()}


_DATE = {"type": "string", "description": "YYYY-MM-DD, default today"}
_LIMIT = {"type": "integer", "minimum": 1, "description": "Max rows per list (capped by MCP Settings)"}

SALES_TOOLS = {
	"customer_360": {
		"func": customer_360,
		"requires": ["Customer", "Sales Invoice"],
		"annotations": READ_ANNOTATIONS,
		"title": "Customer 360",
		"description": (
			"Everything about one customer in one call: profile and credit limits, receivables aging, "
			"sales in the last 12 months vs the 12 before, recent sales orders, open quotations and "
			"opportunities, last payment. Parts the user may not read come back as {error}."
		),
		"inputSchema": schema(
			{"customer": {"type": "string", "description": "Customer ID (name)"}, "as_of": _DATE},
			["customer"],
		),
	},
	"crm_pipeline": {
		"func": crm_pipeline,
		"requires_any": ["Opportunity", "CRM Deal"],
		"annotations": READ_ANNOTATIONS,
		"title": "CRM Pipeline",
		"description": (
			"Open opportunities by sales stage (count, amount, probability-weighted amount), those past "
			"their expected closing date, those idle for stale_days, plus open leads by source and leads "
			"not yet contacted. Covers ERPNext (opportunities, leads) and the Frappe CRM app (crm_deals, "
			"crm_leads, with SLA failures) when installed. "
			"company applies to ERPNext only."
		),
		"inputSchema": schema(
			{
				"company": {"type": "string"},
				"owner": {
					"type": "string",
					"description": "User ID: only this owner's leads and opportunities",
				},
				"as_of": _DATE,
				"stale_days": {"type": "integer", "minimum": 1, "description": "Idle threshold, default 14"},
				"limit": _LIMIT,
			}
		),
	},
}
