"""Read-only business dashboard: the figures an owner looks at first, computed from the books.

Every card and chart runs as the session user through `frappe.get_list` (role and user permissions
apply, including User Permissions on Company), and only when the user may read the DocTypes behind
it; the rest are named in `skipped` with a reason. A handful of grouped queries serve all of it, and
the result is cached for a few minutes per user, company and date. No language model is involved:
an app shows the cards and charts as they are.
"""

import calendar

import frappe
from frappe import _
from frappe.utils import add_days, flt, fmt_money, get_first_day, getdate

from frappe_mcp.basis import answer_basis
from frappe_mcp.business_tools import MAX_SCANNED, _as_of, readable_fields, receivables_summary
from frappe_mcp.guards import ToolError, add_reference_filters, check_doctype
from frappe_mcp.utils import jsonable, schema, sql_function
from frappe_mcp.write_tools import READ_ANNOTATIONS

CACHE_SECONDS = 300
BANK_TYPES = ("Bank", "Cash")
AGEING_LABELS = (
	("not_due", "Not yet due"),
	("1_30", "1\u201330 days"),
	("31_60", "31\u201360 days"),
	("61_90", "61\u201390 days"),
	("over_90", "Over 90 days"),
)


class _Skip(Exception):
	"""A card or chart that cannot be computed, with the reason to show."""


def _company_for(company):
	"""The company asked for, else the user's default (as site_info picks it); it must be one the user may read."""
	if not company:
		company = frappe.defaults.get_user_default("Company")
		if not company:
			names = frappe.get_list("Company", pluck="name", limit_page_length=2)
			company = names[0] if len(names) == 1 else None
	if not company:
		raise ToolError(_("Pass company: the user has no default company"))
	if not frappe.has_permission("Company", "read"):
		raise ToolError(_("No permission to read Company"))
	if not frappe.get_list("Company", filters={"name": company}, pluck="name", limit_page_length=1):
		raise ToolError(_("Company {0} is not available to this user").format(company))
	return company


def _need(doctype, fields=()):
	"""Meta of `doctype` when the user may read it and its `fields`; otherwise skip with the reason."""
	if not frappe.db.exists("DocType", doctype):
		raise _Skip(_("{0} is not installed").format(doctype))
	if not frappe.has_permission(doctype, "read"):
		raise _Skip(_("No permission to read {0}").format(doctype))
	try:
		meta = check_doctype(doctype)
	except (ToolError, frappe.PermissionError) as e:
		raise _Skip(str(e) or _("Not permitted"))
	missing = set(fields) - set(readable_fields(doctype, fields))
	if missing:
		raise _Skip(_("No permission to read {0} of {1}").format(", ".join(sorted(missing)), doctype))
	return meta


def _grouped(doctype, meta, filters, fields, group_by, order_by=None, limit=None):
	return frappe.get_list(
		doctype,
		filters=add_reference_filters(meta, filters),
		fields=fields,
		group_by=group_by,
		order_by=order_by,
		limit_page_length=limit or MAX_SCANNED,
	)


def _sum(doctype, meta, filters, field):
	rows = _grouped(doctype, meta, filters, [sql_function("sum", field, "total")], None)
	return flt(rows[0].total) if rows else 0.0


def _month_start(d, months_back=0):
	return get_first_day(d, d_months=-months_back)


def _card(key, label, value, unit, vs, better, basis, previous=None, note=None, **extra):
	return {
		"key": key,
		"label": label,
		"value": round(flt(value), 2),
		"unit": unit,
		"previous": None if previous is None else round(flt(previous), 2),
		"vs": vs,
		"better": better,
		"note": note,
		**extra,
		"basis": basis,
	}


def _sales_filters(company, start, end):
	return [
		["docstatus", "=", 1],
		["company", "=", company],
		["posting_date", "between", [str(start), str(end)]],
	]


# ------------------------------------------------------------------ sales


def _sales(company, as_of, currency, out, skipped):
	"""Cards sales_today and sales_mtd and chart sales_by_month, from one query by day."""
	keys = ("sales_today", "sales_mtd", "sales_by_month")
	try:
		meta = _need("Sales Invoice", ["posting_date", "base_net_total", "is_return", "company"])
	except _Skip as e:
		skipped.extend({"key": k, "reason": str(e)} for k in keys)
		return

	first_month = _month_start(as_of, 11)
	last_month_start = _month_start(as_of, 1)
	last_month_days = calendar.monthrange(last_month_start.year, last_month_start.month)[1]
	same_days = min(as_of.day, last_month_days)
	last_month_end = add_days(last_month_start, same_days - 1)
	week_ago = add_days(as_of, -7)
	this_month = _month_start(as_of)
	start = min(first_month, week_ago)

	rows = _grouped(
		"Sales Invoice",
		meta,
		_sales_filters(company, start, as_of),
		[
			"posting_date",
			"is_return",
			sql_function("sum", "base_net_total", "total"),
			sql_function("count", "name", "invoices"),
		],
		"posting_date, is_return",
	)
	by_day, invoices_by_day = {}, {}
	for r in rows:
		d = getdate(r.posting_date)
		by_day[d] = by_day.get(d, 0.0) + flt(r.total)
		if not r.is_return:
			invoices_by_day[d] = invoices_by_day.get(d, 0) + int(r.invoices)

	def total(frm, to):
		return sum(v for d, v in by_day.items() if frm <= d <= to)

	def count(frm, to):
		return sum(v for d, v in invoices_by_day.items() if frm <= d <= to)

	out["cards"].append(
		_card(
			"sales_today",
			_("Sales today"),
			by_day.get(as_of, 0.0),
			currency,
			_("vs same weekday last week"),
			"up",
			answer_basis(meta, _sales_filters(company, as_of, as_of)),
			previous=by_day.get(week_ago, 0.0),
		)
	)
	n = count(this_month, as_of)
	out["cards"].append(
		_card(
			"sales_mtd",
			_("Sales this month"),
			total(this_month, as_of),
			currency,
			_("vs same days last month"),
			"up",
			answer_basis(meta, _sales_filters(company, this_month, as_of)),
			previous=total(last_month_start, last_month_end),
			note=_("{0} invoices").format(n) if n != 1 else _("1 invoice"),
		)
	)

	labels, values = [], []
	for back in range(11, -1, -1):
		m = _month_start(as_of, back)
		labels.append(m.strftime("%b %y"))
		values.append(round(total(m, add_days(_month_start(m, -1), -1)), 2))
	out["charts"].append(
		{
			"key": "sales_by_month",
			"type": "bar",
			"title": _("Sales by month"),
			"unit": currency,
			"labels": labels,
			"series": [{"name": _("Sales"), "values": values}],
			"basis": answer_basis(meta, _sales_filters(company, first_month, as_of)),
		}
	)


def _top_customers(company, as_of, currency, out, skipped):
	try:
		meta = _need("Sales Invoice", ["customer", "customer_name", "base_net_total", "posting_date"])
	except _Skip as e:
		skipped.append({"key": "top_customers_mtd", "reason": str(e)})
		return
	filters = _sales_filters(company, _month_start(as_of), as_of)
	rows = _grouped(
		"Sales Invoice",
		meta,
		filters,
		["customer", "customer_name", sql_function("sum", "base_net_total", "total")],
		"customer, customer_name",
		order_by="total desc",
		limit=5,
	)
	rows = [r for r in rows if flt(r.total) > 0]
	if not rows:
		skipped.append({"key": "top_customers_mtd", "reason": _("no sales this month")})
		return
	out["charts"].append(
		{
			"key": "top_customers_mtd",
			"type": "hbar",
			"title": _("Top customers this month"),
			"unit": currency,
			"labels": [r.customer_name or r.customer for r in rows],
			"series": [{"name": _("Sales"), "values": [round(flt(r.total), 2) for r in rows]}],
			"basis": answer_basis(meta, filters, shown=len(rows)),
		}
	)


# ------------------------------------------------------------------ receivables and payables


def _receivables(company, as_of, currency, out, skipped):
	"""Card receivables and chart receivables_ageing, from receivables_summary's own code path."""
	keys = ("receivables", "receivables_ageing")
	try:
		meta = _need("Sales Invoice", ["customer", "outstanding_amount", "due_date", "currency"])
	except _Skip as e:
		skipped.extend({"key": k, "reason": str(e)} for k in keys)
		return
	result = receivables_summary(company=company, as_of=as_of, limit=1)
	totals = result["totals_by_currency"].get(currency) or {}
	other = [c for c in result["totals_by_currency"] if c != currency]
	filters = [
		["docstatus", "=", 1],
		["outstanding_amount", ">", 0],
		["company", "=", company],
		["posting_date", "<=", as_of],
	]
	basis = answer_basis(meta, filters)
	if other:
		basis["filters"].append(_("only invoices in {0}").format(currency))
	notes = []
	if result["truncated"]:
		notes.append(_("first {0} invoices only").format(result["invoices_scanned"]))
	if other:
		notes.append(_("{0} invoices left out").format(", ".join(sorted(other))))
	outstanding = flt(totals.get("outstanding"))
	out["cards"].append(
		_card(
			"receivables",
			_("Receivables"),
			outstanding,
			currency,
			"",
			"down",
			basis,
			note="; ".join(notes) or None,
			overdue=round(flt(totals.get("overdue")), 2),
		)
	)
	if outstanding <= 0:
		skipped.append({"key": "receivables_ageing", "reason": _("nothing outstanding")})
		return
	out["charts"].append(
		{
			"key": "receivables_ageing",
			"type": "ring",
			"title": _("Receivables by age"),
			"unit": currency,
			"labels": [label for _key, label in AGEING_LABELS],
			"series": [
				{
					"name": _("Outstanding"),
					"values": [round(max(flt(totals.get(key)), 0), 2) for key, _label in AGEING_LABELS],
				}
			],
			"basis": basis,
		}
	)


def _payables(company, as_of, currency, out, skipped):
	"""What must be paid by a week from now: past due bills count too, as in Today."""
	try:
		meta = _need("Purchase Invoice", ["outstanding_amount", "due_date", "currency"])
	except _Skip as e:
		skipped.append({"key": "payables_7d", "reason": str(e)})
		return
	filters = [
		["docstatus", "=", 1],
		["company", "=", company],
		["currency", "=", currency],
		["outstanding_amount", ">", 0],
		["due_date", "<=", str(add_days(as_of, 7))],
	]
	past_due = _sum(
		"Purchase Invoice", meta, [*filters[:-1], ["due_date", "<", str(as_of)]], "outstanding_amount"
	)
	out["cards"].append(
		_card(
			"payables_7d",
			_("To pay within 7 days"),
			_sum("Purchase Invoice", meta, filters, "outstanding_amount"),
			currency,
			"",
			"down",
			answer_basis(meta, filters),
			note=_("{0} already past due").format(fmt_money(past_due, currency=currency))
			if past_due
			else None,
		)
	)


# ------------------------------------------------------------------ cash and stock


def _cash_bank(company, as_of, currency, out, skipped):
	try:
		account_meta = _need("Account", ["account_type", "is_group", "company"])
		meta = _need("GL Entry", ["account", "debit", "credit", "posting_date", "is_cancelled"])
	except _Skip as e:
		skipped.append({"key": "cash_bank", "reason": str(e)})
		return
	accounts = frappe.get_list(
		"Account",
		filters=add_reference_filters(
			account_meta,
			[["company", "=", company], ["is_group", "=", 0], ["account_type", "in", BANK_TYPES]],
		),
		pluck="name",
		limit_page_length=MAX_SCANNED,
	)
	if not accounts:
		skipped.append({"key": "cash_bank", "reason": _("no bank or cash accounts")})
		return

	def balance(on):
		filters = [
			["company", "=", company],
			["is_cancelled", "=", 0],
			["account", "in", accounts],
			["posting_date", "<=", str(on)],
		]
		rows = _grouped(
			"GL Entry",
			meta,
			filters,
			[sql_function("sum", "debit", "debit"), sql_function("sum", "credit", "credit")],
			None,
		)
		return (flt(rows[0].debit) - flt(rows[0].credit)) if rows else 0.0, filters

	value, filters = balance(as_of)
	out["cards"].append(
		_card(
			"cash_bank",
			_("Cash and bank"),
			value,
			currency,
			_("vs 30 days ago"),
			"up",
			answer_basis(meta, filters),
			previous=balance(add_days(as_of, -30))[0],
			note=_("{0} accounts").format(len(accounts)),
		)
	)


def _stock(company, as_of, out, skipped):
	try:
		meta = _need("Bin")
		_need("Item")
		_need("Stock Ledger Entry")
	except _Skip as e:
		skipped.append({"key": "stock_below_reorder", "reason": str(e)})
		return
	from frappe_mcp.stock_tools import reorder_note, stock_reorder

	result = stock_reorder(company=company, as_of=as_of, limit=1)
	count = result["line_count"]
	basis = answer_basis(meta, [], total=count)
	basis["filters"] = [
		_("projected stock below the item's reorder level, or below zero"),
		_("warehouses of {0}").format(company),
	]
	out["cards"].append(
		_card(
			"stock_below_reorder",
			_("Stock lines to reorder"),
			count,
			"",
			"",
			"down",
			basis,
			note=_("partial: too many bins to scan") if result["truncated"] else reorder_note(result),
		)
	)


# ------------------------------------------------------------------ the tool

CARD_ORDER = (
	"sales_today",
	"sales_mtd",
	"receivables",
	"payables_7d",
	"cash_bank",
	"stock_below_reorder",
)
CHART_ORDER = ("sales_by_month", "receivables_ageing", "top_customers_mtd")


def _cache_key(company, as_of, department="business"):
	key = f"frappe_mcp:dashboard:{frappe.session.user}:{company}:{as_of}"
	return key if department == "business" else f"{key}:{department}"


def business_dashboard(*, company=None, as_of=None, department="business"):
	from frappe_mcp import department_dashboards

	department = (department or "business").strip().lower()
	if department not in department_dashboards.DEPARTMENTS:
		raise ToolError(
			_("department must be one of: {0}").format(", ".join(department_dashboards.DEPARTMENTS))
		)
	as_of = _as_of(as_of)
	company = _company_for(company)
	if department != "business":
		department_dashboards.check_available(department)
	key = _cache_key(company, as_of, department)
	cached = frappe.cache.get_value(key)
	if cached:
		return cached

	currency = frappe.get_cached_value("Company", company, "default_currency")
	out = {
		"company": company,
		"currency": currency,
		"as_of": str(as_of),
		"department": department,
		"cards": [],
		"charts": [],
	}
	if department != "business":
		out["skipped"] = department_dashboards.build(department, company, as_of, currency, out)
		result = jsonable(out)
		frappe.cache.set_value(key, result, expires_in_sec=CACHE_SECONDS)
		return result
	skipped = []
	for step in (
		lambda: _sales(company, as_of, currency, out, skipped),
		lambda: _receivables(company, as_of, currency, out, skipped),
		lambda: _payables(company, as_of, currency, out, skipped),
		lambda: _cash_bank(company, as_of, currency, out, skipped),
		lambda: _stock(company, as_of, out, skipped),
		lambda: _top_customers(company, as_of, currency, out, skipped),
	):
		step()
	out["cards"].sort(key=lambda c: CARD_ORDER.index(c["key"]))
	out["charts"].sort(key=lambda c: CHART_ORDER.index(c["key"]))
	out["skipped"] = sorted(skipped, key=lambda s: (CARD_ORDER + CHART_ORDER).index(s["key"]))
	result = jsonable(out)
	frappe.cache.set_value(key, result, expires_in_sec=CACHE_SECONDS)
	return result


DASHBOARD_TOOLS = {
	"business_dashboard": {
		"func": business_dashboard,
		"requires": ["Sales Invoice"],
		"annotations": READ_ANNOTATIONS,
		"title": "Business Dashboard",
		"description": (
			"How the business is doing, in company currency: cards for sales today and this month "
			"against earlier periods, receivables (with the overdue part), payables due in 7 days, cash "
			"and bank balance and stock lines below reorder level, plus charts of sales by month, "
			"receivables by age and top customers this month. Each figure carries a basis for checking it "
			"against the records. Only what the user may read is computed; the rest is listed in skipped. "
			"Cached for five minutes. department picks the view: business (default), or sales, buying, "
			"stock, hr, crm or support, each with its own 4-7 cards and 2-3 charts in the same shape "
			"(offered only when the site has the DocTypes; hr shows no payroll or salary figures)."
		),
		"inputSchema": schema(
			{
				"company": {
					"type": "string",
					"description": "Company name, default the user's default company",
				},
				"as_of": {"type": "string", "description": "YYYY-MM-DD, default today"},
				"department": {
					"type": "string",
					"enum": ["business", "sales", "buying", "stock", "hr", "crm", "support"],
					"description": "Which dashboard, default business",
				},
			}
		),
	},
}
