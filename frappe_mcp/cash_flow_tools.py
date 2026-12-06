"""Cash flow by month for a waterfall chart: opening, money in, money out, net and closing balance of
the company's bank and cash accounts, from the general ledger, with the biggest sources of money in
and out of each month. Read-only; runs as the session user through `frappe.get_list` (role and user
permissions apply). No language model is involved: the figures are sums over GL Entry."""

import calendar

import frappe
from frappe import _
from frappe.utils import add_days, flt, get_first_day, getdate, today

from frappe_mcp.basis import answer_basis
from frappe_mcp.business_tools import MAX_SCANNED, _as_of
from frappe_mcp.dashboard_tools import BANK_TYPES, _company_for, _grouped, _need, _Skip
from frappe_mcp.guards import ToolError, add_reference_filters
from frappe_mcp.utils import jsonable, schema, sql_function
from frappe_mcp.write_tools import READ_ANNOTATIONS

DEFAULT_MONTHS = 6
MAX_MONTHS = 24
TOP = 5
PARTY_TYPES = ("Customer", "Supplier", "Employee")


def _need_or_refuse(doctype, fields=()):
	try:
		return _need(doctype, fields)
	except _Skip as e:
		raise ToolError(str(e)) from None


def _accounts(company, wanted):
	"""Leaf bank and cash accounts of the company the user may read; `wanted` (names or parts of names) narrows them."""
	meta = _need_or_refuse("Account", ["account_type", "is_group", "company"])
	names = frappe.get_list(
		"Account",
		filters=add_reference_filters(
			meta, [["company", "=", company], ["is_group", "=", 0], ["account_type", "in", BANK_TYPES]]
		),
		pluck="name",
		limit_page_length=MAX_SCANNED,
	)
	if not wanted:
		if not names:
			raise ToolError(_("{0} has no bank or cash accounts the user may read").format(company))
		return sorted(names)
	if isinstance(wanted, str):
		wanted = [wanted]
	chosen = []
	for w in wanted:
		exact = [n for n in names if n == w]
		part = exact or [n for n in names if str(w).lower() in n.lower()]
		if not part:
			raise ToolError(
				_("{0} is not a bank or cash account of {1}. Accounts: {2}").format(
					w, company, ", ".join(sorted(names)[:10])
				)
			)
		chosen += part
	return sorted(set(chosen))


def _months(as_of, count):
	"""[(label, first day, last day counted)] for the `count` calendar months ending with as_of's month."""
	out = []
	for back in range(count - 1, -1, -1):
		first = get_first_day(as_of, d_months=-back)
		last = min(add_days(get_first_day(first, d_months=1), -1), as_of)
		out.append((first.strftime("%b %y"), first, last))
	return out


def _filters(company, accounts, **extra):
	filters = [["company", "=", company], ["is_cancelled", "=", 0], ["account", "in", accounts]]
	return filters + [[k, *v] if isinstance(v, list) else [k, "=", v] for k, v in extra.items()]


def _party_names(names):
	"""{against value: (party type, party name)} for values that are a Customer, Supplier or Employee the user may read."""
	found = {}
	for doctype, title in (
		("Customer", "customer_name"),
		("Supplier", "supplier_name"),
		("Employee", "employee_name"),
	):
		if (
			not names
			or not frappe.db.exists("DocType", doctype)
			or not frappe.has_permission(doctype, "read")
		):
			continue
		for row in frappe.get_list(
			doctype,
			filters=[["name", "in", list(names)]],
			fields=["name", title],
			limit_page_length=len(names),
		):
			found.setdefault(row.name, (doctype, row.get(title) or row.name))
	return found


def _top(meta, company, accounts, first, last, side):
	"""The biggest counter-parties of money in (`debit`) or out (`credit`) in a period, grouped in SQL by
	the entry's against party / account."""
	rows = _grouped(
		"GL Entry",
		meta,
		[*_filters(company, accounts), ["posting_date", "between", [str(first), str(last)]], [side, ">", 0]],
		["against", sql_function("sum", side, "total")],
		"against",
		order_by="total desc",
		limit=TOP,
	)
	parties = _party_names({r.against for r in rows if r.against})
	out = []
	for r in rows:
		kind, name = parties.get(r.against) or ("Account", r.against or _("Not stated"))
		out.append({"source": name, "type": kind, "amount": round(flt(r.total), 2)})
	return out


def cash_flow(*, company=None, months=None, accounts=None, as_of=None):
	try:
		months = DEFAULT_MONTHS if months in (None, "") else int(months)
	except (TypeError, ValueError):
		raise ToolError(_("months must be a whole number from 1 to {0}").format(MAX_MONTHS)) from None
	if not 1 <= months <= MAX_MONTHS:
		raise ToolError(_("months must be between 1 and {0}").format(MAX_MONTHS))
	as_of = _as_of(as_of)
	company = _company_for(company)
	currency = frappe.get_cached_value("Company", company, "default_currency")
	meta = _need_or_refuse(
		"GL Entry", ["account", "debit", "credit", "posting_date", "is_cancelled", "against"]
	)
	names = _accounts(company, accounts)
	spans = _months(as_of, months)
	start = spans[0][1]

	before = _grouped(
		"GL Entry",
		meta,
		[*_filters(company, names), ["posting_date", "<", str(start)]],
		[sql_function("sum", "debit", "debit"), sql_function("sum", "credit", "credit")],
		None,
	)
	opening = flt(before[0].debit) - flt(before[0].credit) if before else 0.0
	rows = _grouped(
		"GL Entry",
		meta,
		[*_filters(company, names), ["posting_date", "between", [str(start), str(as_of)]]],
		["posting_date", sql_function("sum", "debit", "debit"), sql_function("sum", "credit", "credit")],
		"posting_date",
	)
	by_day = [(getdate(r.posting_date), flt(r.debit), flt(r.credit)) for r in rows]

	out_months, top_in, top_out = [], [], []
	balance = opening
	for label, first, last in spans:
		money_in = sum(d for day, d, _c in by_day if first <= day <= last)
		money_out = sum(c for day, _d, c in by_day if first <= day <= last)
		net = money_in - money_out
		out_months.append(
			{
				"label": label,
				"from": first,
				"to": last,
				"opening": round(balance, 2),
				"in": round(money_in, 2),
				"out": round(money_out, 2),
				"net": round(net, 2),
				"closing": round(balance + net, 2),
			}
		)
		balance += net
		top_in.append({"month": label, "sources": _top(meta, company, names, first, last, "debit")})
		top_out.append({"month": label, "sources": _top(meta, company, names, first, last, "credit")})

	filters = [
		["company", "=", company],
		["is_cancelled", "=", 0],
		["posting_date", "between", [str(start), str(as_of)]],
	]
	basis = answer_basis(meta, filters)
	basis["filters"].append(_("Account is one of {0} bank and cash accounts").format(len(names)))
	basis["note"] = _(
		"Money in is debits and money out is credits to those accounts, so a transfer between two of "
		"them counts as both"
	)
	return jsonable(
		{
			"company": company,
			"currency": currency,
			"accounts": names,
			"months": out_months,
			"top_in": top_in,
			"top_out": top_out,
			"chart": {
				"type": "waterfall",
				"title": _("Cash flow"),
				"unit": currency,
				"labels": [m["label"] for m in out_months],
				"series": [{"name": _("Net"), "values": [m["net"] for m in out_months]}],
				"start": out_months[0]["opening"],
				"end": out_months[-1]["closing"],
				"basis": basis,
			},
			"basis": basis,
		}
	)


CASH_FLOW_TOOLS = {
	"cash_flow": {
		"func": cash_flow,
		"requires": ["GL Entry"],
		"annotations": READ_ANNOTATIONS,
		"title": "Cash Flow",
		"description": (
			"Cash flow by month for the company's bank and cash accounts (all leaf Bank and Cash accounts, "
			"or the ones in accounts): opening balance, money in (debits), money out (credits), net and "
			"closing balance per month from the general ledger, the top 5 sources of money in and out of "
			"each month (the party where the entry has one, else the other account), and a waterfall chart "
			"spec {type, title, unit, labels, series, start, end, basis} to show as a chart block. Needs "
			"permission to read GL Entry and Account."
		),
		"inputSchema": schema(
			{
				"company": {
					"type": "string",
					"description": "Company name, default the user's default company",
				},
				"months": {
					"type": "integer",
					"minimum": 1,
					"maximum": MAX_MONTHS,
					"description": f"Calendar months ending with this one, default {DEFAULT_MONTHS}",
				},
				"accounts": {
					"type": "array",
					"items": {"type": "string"},
					"description": "Bank or cash ledger accounts (names or parts of names); default all",
				},
				"as_of": {"type": "string", "description": "YYYY-MM-DD, default today"},
			}
		),
	},
}
