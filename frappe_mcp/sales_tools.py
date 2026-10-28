"""Read-only Sales and CRM answers: one customer at a glance, and the lead / opportunity pipeline.

Each part of an answer is permission-checked on its own: a part the user may not read is
returned as {"error": ...} instead of failing the whole call.
"""

import frappe
from frappe import _
from frappe.utils import add_days, date_diff, flt, getdate, today

from frappe_mcp.business_tools import (
	_as_of,
	query,
	readable_fields,
	receivables_summary,
	section,
)
from frappe_mcp.guards import ToolError, add_reference_filters, check_doctype, clamp_limit
from frappe_mcp.utils import jsonable, schema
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
		raise ToolError(_("No permission to read Customer {0}").format(customer))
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
			fields=["sum(`base_grand_total`) as total", "count(`name`) as invoices"],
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
			"source",
			"lead_owner",
			"email_id",
			"creation",
			"modified",
		],
		"creation desc",
	)
	sources, unworked = {}, []
	for row in rows:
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
			"opportunities": section(_opportunities, company, owner, as_of, stale_days, limit),
			"leads": section(_leads, company, owner, as_of, stale_days, limit),
		}
	)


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
		"requires": ["Opportunity", "Lead"],
		"annotations": READ_ANNOTATIONS,
		"title": "CRM Pipeline",
		"description": (
			"Open opportunities by sales stage (count, amount, probability-weighted amount), those past "
			"their expected closing date, those idle for stale_days, plus open leads by source and leads "
			"not yet contacted. Use for pipeline reviews and CRM follow-up."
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
