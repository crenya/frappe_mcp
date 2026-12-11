"""Department dashboards for business_dashboard(department=...): sales, buying, stock, hr, crm and
support, in the same shape as the business dashboard (cards and charts, each with a basis, and what
could not be computed in `skipped`).

Everything runs as the session user through `frappe.get_list`, so role and user permissions apply; a
card or chart whose DocType or fields the user may not read is skipped with the reason. A department is
offered only when its DocTypes exist on the site. HR shows no payroll or salary figure. No language
model is involved: the figures are sums and counts over the records."""

import frappe
from frappe import _
from frappe.utils import add_days, flt, fmt_money, get_first_day, getdate

from frappe_mcp.basis import answer_basis
from frappe_mcp.business_tools import lead_source_field
from frappe_mcp.dashboard_tools import (
	_card,
	_grouped,
	_need,
	_payables,
	_Skip,
	_stock,
)
from frappe_mcp.guards import ToolError
from frappe_mcp.utils import sql_function

# what each department needs: (alternatives per requirement), and what to install when it is missing
REQUIREMENTS = {
	"sales": ([("Sales Order",), ("Quotation",), ("Sales Invoice",)], "ERPNext Selling"),
	"buying": ([("Purchase Order",), ("Purchase Invoice",)], "ERPNext Buying"),
	"stock": ([("Bin",), ("Stock Ledger Entry",)], "ERPNext Stock"),
	"hr": ([("Employee",), ("Attendance",), ("Leave Application",)], "HRMS"),
	"crm": ([("Opportunity",), ("Lead",)], "ERPNext CRM"),
	"support": ([("Issue", "HD Ticket")], "ERPNext Support (Issue) or Helpdesk (HD Ticket)"),
}
OPEN_QUOTATION = ("Open", "Replied", "Partially Ordered")
OPEN_PO = ("To Receive and Bill", "To Receive", "To Bill")
RECEIVE_PO = ("To Receive and Bill", "To Receive")
TO_DELIVER = ("To Deliver and Bill", "To Deliver")
OPEN_OPPORTUNITY = ("Open", "Quotation", "Replied")
CLOSED_TICKET = ("Resolved", "Closed")
BASE_AMOUNT = "base_opportunity_amount"  # shown as the amount in company currency
SLOW_SCAN = 50000  # items read when looking for slow movers
VS_LAST_MONTH = _("vs same days last month")


def check_available(department):
	"""Refuse a department whose DocTypes the site does not have, naming what is missing."""
	needs, install = REQUIREMENTS[department]
	missing = [" or ".join(alts) for alts in needs if not any(frappe.db.exists("DocType", d) for d in alts)]
	if missing:
		raise ToolError(
			_("The {0} dashboard needs {1}, which this site does not have ({2})").format(
				department, ", ".join(missing), install
			)
		)


def _ticket_doctype():
	return "Issue" if frappe.db.exists("DocType", "Issue") else "HD Ticket"


# ------------------------------------------------------------------ shared helpers


class _Ctx:
	def __init__(self, company, as_of, currency, out, skipped):
		self.company, self.as_of, self.currency = company, as_of, currency
		self.out, self.skipped = out, skipped
		self.month = get_first_day(as_of)
		last = get_first_day(as_of, d_months=-1)
		self.last_month = last
		last_days = (get_first_day(last, d_months=1) - last).days
		self.last_same = add_days(last, min(as_of.day, last_days) - 1)

	def skip(self, key, reason):
		self.skipped.append({"key": key, "reason": reason})

	def money(self, value):
		return fmt_money(value, currency=self.currency)


def _span(field, start, end):
	return [field, "between", [str(start), str(end)]]


def _stamp(field, start, end):
	"""A datetime field between two dates, the end day included."""
	return [field, "between", [f"{start} 00:00:00", f"{end} 23:59:59"]]


def _totals(doctype, meta, filters, field=None):
	"""(sum of `field` or 0, number of rows) of the filtered records, in one query."""
	if doctype == "Opportunity" and field == BASE_AMOUNT:
		rows = _opportunity_rows(meta, filters)
		return sum(r["base"] for r in rows), sum(r["cnt"] for r in rows)
	fields = [sql_function("count", "name", "cnt")]
	if field:
		fields.append(sql_function("sum", field, "total"))
	rows = _grouped(doctype, meta, filters, fields, None)
	if not rows:
		return 0.0, 0
	return (flt(rows[0].get("total")) if field else 0.0), int(rows[0].cnt or 0)


def _opportunity_rows(meta, filters, group=None):
	"""Opportunities grouped by `group` (a field or None) with their amount in company currency:
	[{group, base, cnt}]. Base Opportunity Amount is not always filled in, so the amount in the
	opportunity's currency is converted at its own rate (no rate means company currency)."""
	fields = [
		sql_function("sum", "opportunity_amount", "total"),
		sql_function("count", "name", "cnt"),
		"conversion_rate",
	]
	by = "conversion_rate"
	if group:
		fields.insert(0, group)
		by = f"{group}, conversion_rate"
	merged = {}
	for r in _grouped("Opportunity", meta, filters, fields, by):
		key = r.get(group) if group else None
		row = merged.setdefault(key, {"group": key, "base": 0.0, "cnt": 0})
		row["base"] += flt(r.total) * (flt(r.conversion_rate) or 1)
		row["cnt"] += int(r.cnt or 0)
	return list(merged.values())


def _by_month(doctype, meta, filters, date_field, field, as_of, months=12):
	"""[(label, first day, total)] per calendar month, from one query grouped by day."""
	first = get_first_day(as_of, d_months=-(months - 1))
	rows = _grouped(
		doctype,
		meta,
		[*filters, _span(date_field, first, as_of)],
		[date_field, sql_function("sum", field, "total")],
		date_field,
	)
	by_day = [(getdate(r.get(date_field)), flt(r.total)) for r in rows]
	out = []
	for back in range(months - 1, -1, -1):
		start = get_first_day(as_of, d_months=-back)
		end = add_days(get_first_day(start, d_months=1), -1)
		out.append((start.strftime("%b %y"), start, sum(v for d, v in by_day if start <= d <= end)))
	return out, first


def _chart(key, kind, title, unit, labels, series, basis):
	return {
		"key": key,
		"type": kind,
		"title": title,
		"unit": unit,
		"labels": labels,
		"series": [{"name": name, "values": [round(flt(v), 2) for v in values]} for name, values in series],
		"basis": basis,
	}


def _ring_or_bar(labels):
	"""A ring for 2 to 5 parts, else horizontal bars."""
	return "ring" if 2 <= len(labels) <= 5 else "hbar"


def _mtd_card(ctx, key, label, doctype, date_field, field, base, better, basis_fields=(), count_note=None):
	"""A month-to-date total against the same days last month; `count_note` is a (one, many) pair of
	phrases for the number of records."""
	meta = _need(doctype, [date_field, *([field] if field else []), *basis_fields])
	this_filters = [*base, _span(date_field, ctx.month, ctx.as_of)]
	prev_filters = [*base, _span(date_field, ctx.last_month, ctx.last_same)]
	total, n = _totals(doctype, meta, this_filters, field)
	previous, _n = _totals(doctype, meta, prev_filters, field)
	note = None
	if count_note:
		note = count_note[0].format(n) if n == 1 else count_note[1].format(n)
	ctx.out["cards"].append(
		_card(
			key,
			label,
			total if field else n,
			ctx.currency if field else "",
			VS_LAST_MONTH,
			better,
			answer_basis(meta, this_filters),
			previous=previous if field else _totals(doctype, meta, prev_filters)[1],
			note=note,
		)
	)
	return meta, total, n


def _company_filter(meta, company):
	return [["company", "=", company]] if meta.has_field("company") else []


# ------------------------------------------------------------------ sales


def _sales_orders_card(ctx):
	_mtd_card(
		ctx,
		"orders_mtd",
		_("Orders this month"),
		"Sales Order",
		"transaction_date",
		"base_net_total",
		[["docstatus", "=", 1], ["company", "=", ctx.company]],
		"up",
		["company"],
		(_("{0} order"), _("{0} orders")),
	)


def _sales_quotations_card(ctx):
	meta = _need("Quotation", ["status", "base_net_total", "company"])
	filters = [["docstatus", "=", 1], ["company", "=", ctx.company], ["status", "in", list(OPEN_QUOTATION)]]
	total, n = _totals("Quotation", meta, filters, "base_net_total")
	ctx.out["cards"].append(
		_card(
			"quotations_open",
			_("Open quotations"),
			total,
			ctx.currency,
			"",
			"up",
			answer_basis(meta, filters),
			note=_("{0} quotation").format(n) if n == 1 else _("{0} quotations").format(n),
			count=n,
		)
	)


def _sales_to_deliver_card(ctx):
	meta = _need("Sales Order", ["status", "per_delivered", "base_net_total", "company"])
	filters = [
		["docstatus", "=", 1],
		["company", "=", ctx.company],
		["status", "in", list(TO_DELIVER)],
		["per_delivered", "<", 100],
	]
	total, n = _totals("Sales Order", meta, filters, "base_net_total")
	ctx.out["cards"].append(
		_card(
			"orders_to_deliver",
			_("Orders to deliver"),
			n,
			"",
			"",
			"down",
			answer_basis(meta, filters),
			note=_("worth {0}").format(ctx.money(total)),
			amount=round(total, 2),
		)
	)


def _sales_average_card(ctx):
	meta = _need("Sales Invoice", ["posting_date", "base_net_total", "is_return", "company"])
	base = [["docstatus", "=", 1], ["company", "=", ctx.company], ["is_return", "=", 0]]
	this_filters = [*base, _span("posting_date", ctx.month, ctx.as_of)]
	total, n = _totals("Sales Invoice", meta, this_filters, "base_net_total")
	prev_total, prev_n = _totals(
		"Sales Invoice", meta, [*base, _span("posting_date", ctx.last_month, ctx.last_same)], "base_net_total"
	)
	ctx.out["cards"].append(
		_card(
			"avg_invoice_mtd",
			_("Average invoice this month"),
			total / n if n else 0,
			ctx.currency,
			VS_LAST_MONTH,
			"up",
			answer_basis(meta, this_filters),
			previous=prev_total / prev_n if prev_n else 0,
			note=_("{0} invoice").format(n) if n == 1 else _("{0} invoices").format(n),
		)
	)


def _sales_item_group_chart(ctx):
	meta = _need("Sales Invoice", ["posting_date", "company"])
	filters = [
		["docstatus", "=", 1],
		["company", "=", ctx.company],
		_span("posting_date", ctx.month, ctx.as_of),
	]
	from frappe_mcp.tools import aggregate

	try:
		result = aggregate(
			doctype="Sales Invoice",
			child="items",
			group_by="item_group",
			metrics=[{"function": "sum", "field": "base_net_amount"}],
			filters=filters,
			order_by="sum_base_net_amount desc",
			limit=8,
		)
	except (ToolError, frappe.PermissionError) as e:
		raise _Skip(str(e)) from None
	rows = [r for r in result["rows"] if flt(r.get("sum_base_net_amount")) > 0]
	if not rows:
		return ctx.skip("sales_by_item_group_mtd", _("no sales this month"))
	ctx.out["charts"].append(
		_chart(
			"sales_by_item_group_mtd",
			"hbar",
			_("Sales by item group this month"),
			ctx.currency,
			[r.get("item_group") or _("No item group") for r in rows],
			[(_("Sales"), [r["sum_base_net_amount"] for r in rows])],
			answer_basis(meta, filters, shown=len(rows)),
		)
	)


def _orders_by_month_chart(ctx):
	meta = _need("Sales Order", ["transaction_date", "base_net_total", "company"])
	filters = [["docstatus", "=", 1], ["company", "=", ctx.company]]
	months, first = _by_month("Sales Order", meta, filters, "transaction_date", "base_net_total", ctx.as_of)
	ctx.out["charts"].append(
		_chart(
			"orders_by_month",
			"bar",
			_("Orders by month"),
			ctx.currency,
			[m[0] for m in months],
			[(_("Orders"), [m[2] for m in months])],
			answer_basis(meta, [*filters, _span("transaction_date", first, ctx.as_of)]),
		)
	)


# ------------------------------------------------------------------ buying


def _purchases_card(ctx):
	_mtd_card(
		ctx,
		"purchases_mtd",
		_("Purchases this month"),
		"Purchase Invoice",
		"posting_date",
		"base_net_total",
		[["docstatus", "=", 1], ["company", "=", ctx.company]],
		"down",
		["company"],
		(_("{0} bill"), _("{0} bills")),
	)


def _open_pos_card(ctx):
	meta = _need("Purchase Order", ["status", "base_net_total", "company"])
	filters = [["docstatus", "=", 1], ["company", "=", ctx.company], ["status", "in", list(OPEN_PO)]]
	total, n = _totals("Purchase Order", meta, filters, "base_net_total")
	ctx.out["cards"].append(
		_card(
			"open_pos",
			_("Open purchase orders"),
			total,
			ctx.currency,
			"",
			"down",
			answer_basis(meta, filters),
			note=_("{0} order").format(n) if n == 1 else _("{0} orders").format(n),
			count=n,
		)
	)


def _late_pos_card(ctx):
	meta = _need("Purchase Order", ["status", "schedule_date", "per_received", "base_net_total", "company"])
	filters = [
		["docstatus", "=", 1],
		["company", "=", ctx.company],
		["status", "in", list(RECEIVE_PO)],
		["schedule_date", "<", str(ctx.as_of)],
		["per_received", "<", 100],
	]
	total, n = _totals("Purchase Order", meta, filters, "base_net_total")
	ctx.out["cards"].append(
		_card(
			"pos_late",
			_("Late purchase orders"),
			n,
			"",
			"",
			"down",
			answer_basis(meta, filters),
			note=_("worth {0}").format(ctx.money(total)),
			amount=round(total, 2),
		)
	)


def _purchases_by_supplier_chart(ctx):
	meta = _need("Purchase Invoice", ["supplier", "supplier_name", "base_net_total", "posting_date"])
	filters = [
		["docstatus", "=", 1],
		["company", "=", ctx.company],
		_span("posting_date", ctx.month, ctx.as_of),
	]
	rows = _grouped(
		"Purchase Invoice",
		meta,
		filters,
		["supplier", "supplier_name", sql_function("sum", "base_net_total", "total")],
		"supplier, supplier_name",
		order_by="total desc",
		limit=5,
	)
	rows = [r for r in rows if flt(r.total) > 0]
	if not rows:
		return ctx.skip("purchases_by_supplier_mtd", _("no purchases this month"))
	ctx.out["charts"].append(
		_chart(
			"purchases_by_supplier_mtd",
			"hbar",
			_("Purchases by supplier this month"),
			ctx.currency,
			[r.supplier_name or r.supplier for r in rows],
			[(_("Purchases"), [r.total for r in rows])],
			answer_basis(meta, filters, shown=len(rows)),
		)
	)


def _purchases_by_month_chart(ctx):
	meta = _need("Purchase Invoice", ["posting_date", "base_net_total", "company"])
	filters = [["docstatus", "=", 1], ["company", "=", ctx.company]]
	months, first = _by_month("Purchase Invoice", meta, filters, "posting_date", "base_net_total", ctx.as_of)
	ctx.out["charts"].append(
		_chart(
			"purchases_by_month",
			"bar",
			_("Purchases by month"),
			ctx.currency,
			[m[0] for m in months],
			[(_("Purchases"), [m[2] for m in months])],
			answer_basis(meta, [*filters, _span("posting_date", first, ctx.as_of)]),
		)
	)


# ------------------------------------------------------------------ stock


def _sle_meta():
	return _need(
		"Stock Ledger Entry",
		[
			"item_code",
			"warehouse",
			"company",
			"posting_date",
			"actual_qty",
			"stock_value_difference",
			"is_cancelled",
		],
	)


def _sle_filters(ctx, *extra):
	return [["company", "=", ctx.company], ["is_cancelled", "=", 0], *extra]


def _stock_value_card(ctx):
	meta = _sle_meta()
	filters = _sle_filters(ctx, ["posting_date", "<=", str(ctx.as_of)])
	value, _n = _totals("Stock Ledger Entry", meta, filters, "stock_value_difference")
	previous, _n = _totals(
		"Stock Ledger Entry",
		meta,
		_sle_filters(ctx, ["posting_date", "<=", str(add_days(ctx.as_of, -30))]),
		"stock_value_difference",
	)
	basis = answer_basis(meta, filters)
	basis["note"] = _("Sum of Stock Value Difference, the figure the Stock Balance report adds up")
	ctx.out["cards"].append(
		_card(
			"stock_value",
			_("Stock value"),
			value,
			ctx.currency,
			_("vs 30 days ago"),
			"up",
			basis,
			previous=previous,
		)
	)


def _stock_movement(ctx):
	"""Cards stock_received_mtd and stock_issued_mtd and chart stock_in_out_by_month, from two queries by day."""
	keys = ("stock_received_mtd", "stock_issued_mtd", "stock_in_out_by_month")
	try:
		meta = _sle_meta()
	except _Skip as e:
		for k in keys:
			ctx.skip(k, str(e))
		return
	first = get_first_day(ctx.as_of, d_months=-11)
	start = min(first, ctx.last_month)
	sides = {}
	for name, op in (("in", ">"), ("out", "<")):
		rows = _grouped(
			"Stock Ledger Entry",
			meta,
			_sle_filters(ctx, _span("posting_date", start, ctx.as_of), ["stock_value_difference", op, 0]),
			["posting_date", sql_function("sum", "stock_value_difference", "total")],
			"posting_date",
		)
		sides[name] = [(getdate(r.posting_date), abs(flt(r.total))) for r in rows]

	def total(name, frm, to):
		return sum(v for d, v in sides[name] if frm <= d <= to)

	filters = _sle_filters(ctx, _span("posting_date", ctx.month, ctx.as_of))
	for key, label, name, op in (
		("stock_received_mtd", _("Stock received this month"), "in", ">"),
		("stock_issued_mtd", _("Stock issued this month"), "out", "<"),
	):
		basis = answer_basis(meta, [*filters, ["stock_value_difference", op, 0]])
		basis["note"] = _("Value of stock ledger movements, including transfers between warehouses")
		ctx.out["cards"].append(
			_card(
				key,
				label,
				total(name, ctx.month, ctx.as_of),
				ctx.currency,
				VS_LAST_MONTH,
				"up" if name == "in" else "down",
				basis,
				previous=total(name, ctx.last_month, ctx.last_same),
			)
		)
	labels, received, issued = [], [], []
	for back in range(11, -1, -1):
		m = get_first_day(ctx.as_of, d_months=-back)
		end = add_days(get_first_day(m, d_months=1), -1)
		labels.append(m.strftime("%b %y"))
		received.append(total("in", m, end))
		issued.append(total("out", m, end))
	ctx.out["charts"].append(
		_chart(
			"stock_in_out_by_month",
			"bar",
			_("Stock received and issued by month"),
			ctx.currency,
			labels,
			[(_("Received"), received), (_("Issued"), issued)],
			answer_basis(meta, _sle_filters(ctx, _span("posting_date", first, ctx.as_of))),
		)
	)


def _stock_slow_movers(ctx):
	meta = _sle_meta()
	since = add_days(ctx.as_of, -90)
	held = _grouped(
		"Stock Ledger Entry",
		meta,
		_sle_filters(ctx, ["posting_date", "<=", str(ctx.as_of)]),
		[
			"item_code",
			sql_function("sum", "actual_qty", "qty"),
			sql_function("sum", "stock_value_difference", "value"),
		],
		"item_code",
		limit=SLOW_SCAN,
	)
	moved = _grouped(
		"Stock Ledger Entry",
		meta,
		_sle_filters(ctx, _span("posting_date", since, ctx.as_of), ["actual_qty", "<", 0]),
		["item_code"],
		"item_code",
		limit=SLOW_SCAN,
	)
	out_codes = {r.item_code for r in moved}
	slow = [r for r in held if flt(r.qty) > 0 and r.item_code not in out_codes]
	partial = len(held) >= SLOW_SCAN or len(moved) >= SLOW_SCAN
	basis = answer_basis(meta, _sle_filters(ctx, ["posting_date", "<=", str(ctx.as_of)]), shown=len(slow))
	basis["note"] = _("Items in stock with no stock ledger outflow in the last 90 days (from {0})").format(
		since
	)
	ctx.out["cards"].append(
		_card(
			"slow_movers",
			_("Slow movers (no issue in 90 days)"),
			len(slow),
			"",
			"",
			"down",
			basis,
			note=_("worth {0}").format(ctx.money(sum(flt(r.value) for r in slow)))
			+ (_("; partial: too many items to scan") if partial else ""),
			amount=round(sum(flt(r.value) for r in slow), 2),
		)
	)


def _stock_by_warehouse_chart(ctx):
	meta = _sle_meta()
	filters = _sle_filters(ctx, ["posting_date", "<=", str(ctx.as_of)])
	rows = _grouped(
		"Stock Ledger Entry",
		meta,
		filters,
		["warehouse", sql_function("sum", "stock_value_difference", "total")],
		"warehouse",
	)
	rows = sorted((r for r in rows if flt(r.total) > 0), key=lambda r: -flt(r.total))[:8]
	if not rows:
		return ctx.skip("stock_by_warehouse", _("no stock on hand"))
	ctx.out["charts"].append(
		_chart(
			"stock_by_warehouse",
			"hbar",
			_("Stock value by warehouse"),
			ctx.currency,
			[r.warehouse for r in rows],
			[(_("Stock value"), [r.total for r in rows])],
			answer_basis(meta, filters, shown=len(rows)),
		)
	)


# ------------------------------------------------------------------ hr (no payroll, no salary)


def _employee_filters(ctx, meta, *extra):
	return [*_company_filter(meta, ctx.company), *extra]


def _hr_active(ctx):
	meta = _need("Employee", ["status", "company"])
	filters = _employee_filters(ctx, meta, ["status", "=", "Active"])
	_t, n = _totals("Employee", meta, filters)
	ctx.out["cards"].append(
		_card("active_employees", _("Active employees"), n, "", "", "up", answer_basis(meta, filters))
	)


def _hr_present(ctx):
	meta = _need("Attendance", ["status", "attendance_date", "company"])
	filters = [
		["docstatus", "=", 1],
		*_company_filter(meta, ctx.company),
		["attendance_date", "=", str(ctx.as_of)],
		["status", "in", ["Present", "Work From Home"]],
	]
	_t, n = _totals("Attendance", meta, filters)
	ctx.out["cards"].append(
		_card("present_today", _("Present today"), n, "", "", "up", answer_basis(meta, filters))
	)


def _hr_on_leave(ctx):
	meta = _need("Leave Application", ["status", "from_date", "to_date", "company"])
	filters = [
		["docstatus", "=", 1],
		*_company_filter(meta, ctx.company),
		["status", "=", "Approved"],
		["from_date", "<=", str(ctx.as_of)],
		["to_date", ">=", str(ctx.as_of)],
	]
	_t, n = _totals("Leave Application", meta, filters)
	ctx.out["cards"].append(
		_card("on_leave_today", _("On leave today"), n, "", "", "down", answer_basis(meta, filters))
	)


def _hr_to_approve(ctx):
	meta = _need("Leave Application", ["status", "company"])
	filters = [*_company_filter(meta, ctx.company), ["docstatus", "=", 0], ["status", "=", "Open"]]
	_t, n = _totals("Leave Application", meta, filters)
	ctx.out["cards"].append(
		_card(
			"leave_to_approve",
			_("Leave applications to approve"),
			n,
			"",
			"",
			"down",
			answer_basis(meta, filters),
		)
	)


def _hr_movement(ctx, key, label, field, better):
	meta = _need("Employee", [field, "company"])
	base = _employee_filters(ctx, meta)
	this_filters = [*base, _span(field, ctx.month, ctx.as_of)]
	_t, n = _totals("Employee", meta, this_filters)
	_t, previous = _totals("Employee", meta, [*base, _span(field, ctx.last_month, ctx.last_same)])
	ctx.out["cards"].append(
		_card(key, label, n, "", VS_LAST_MONTH, better, answer_basis(meta, this_filters), previous=previous)
	)


def _hr_joiners(ctx):
	_hr_movement(ctx, "joiners_mtd", _("Joiners this month"), "date_of_joining", "up")


def _hr_leavers(ctx):
	_hr_movement(ctx, "leavers_mtd", _("Leavers this month"), "relieving_date", "down")


def _hr_openings(ctx):
	meta = _need("Job Opening", ["status"])
	filters = [*_company_filter(meta, ctx.company), ["status", "=", "Open"]]
	_t, n = _totals("Job Opening", meta, filters)
	ctx.out["cards"].append(
		_card("open_job_openings", _("Open job openings"), n, "", "", "up", answer_basis(meta, filters))
	)


def _hr_headcount_chart(ctx):
	meta = _need("Employee", ["status", "department", "company"])
	filters = _employee_filters(ctx, meta, ["status", "=", "Active"])
	rows = _grouped(
		"Employee",
		meta,
		filters,
		["department", sql_function("count", "name", "total")],
		"department",
		order_by="total desc",
		limit=8,
	)
	if not rows:
		return ctx.skip("headcount_by_department", _("no active employees"))
	ctx.out["charts"].append(
		_chart(
			"headcount_by_department",
			"hbar",
			_("Headcount by department"),
			"",
			[r.department or _("No department") for r in rows],
			[(_("Employees"), [r.total for r in rows])],
			answer_basis(meta, filters, shown=len(rows)),
		)
	)


def _hr_leave_chart(ctx):
	meta = _need("Leave Application", ["status", "leave_type", "from_date", "total_leave_days", "company"])
	filters = [
		["docstatus", "=", 1],
		*_company_filter(meta, ctx.company),
		["status", "=", "Approved"],
		_span("from_date", ctx.month, ctx.as_of),
	]
	rows = _grouped(
		"Leave Application",
		meta,
		filters,
		["leave_type", sql_function("sum", "total_leave_days", "total")],
		"leave_type",
		order_by="total desc",
		limit=8,
	)
	if not rows:
		return ctx.skip("leave_by_type_mtd", _("no approved leave starting this month"))
	labels = [r.leave_type for r in rows]
	basis = answer_basis(meta, filters, shown=len(rows))
	basis["note"] = _("Days of approved leave that start this month")
	ctx.out["charts"].append(
		_chart(
			"leave_by_type_mtd",
			_ring_or_bar(labels),
			_("Leave taken by type this month"),
			_("days"),
			labels,
			[(_("Days"), [r.total for r in rows])],
			basis,
		)
	)


# ------------------------------------------------------------------ crm


def _crm_open_filters(ctx, meta):
	return [*_company_filter(meta, ctx.company), ["status", "in", list(OPEN_OPPORTUNITY)]]


def _crm_open(ctx):
	meta = _need("Opportunity", ["status", "opportunity_amount", "conversion_rate", "company"])
	filters = _crm_open_filters(ctx, meta)
	weighted_ok = meta.has_field("probability")
	rows = _opportunity_rows(meta, filters, "probability" if weighted_ok else None)
	total = sum(r["base"] for r in rows)
	n = sum(r["cnt"] for r in rows)
	extra, note = {}, _("{0} open").format(n)
	if weighted_ok:
		weighted = sum(r["base"] * flt(r["group"]) / 100 for r in rows)
		extra["weighted"] = round(weighted, 2)
		note += _(", weighted by probability {0}").format(ctx.money(weighted))
	ctx.out["cards"].append(
		_card(
			"open_opportunities",
			_("Open opportunities"),
			total,
			ctx.currency,
			"",
			"up",
			answer_basis(meta, filters),
			note=note,
			count=n,
			**extra,
		)
	)


def _won_source(ctx):
	"""(doctype, date field, amount field, filters, how the site records a win): an Opportunity with
	status Converted when the site uses them, else a Quotation with status Ordered."""
	converted = {"status": "Converted"}
	if frappe.db.exists("DocType", "Opportunity") and frappe.get_meta("Opportunity").has_field("company"):
		converted["company"] = ctx.company
	if frappe.db.exists("DocType", "Opportunity") and frappe.db.exists("Opportunity", converted):
		meta = _need("Opportunity", ["status", "opportunity_amount", "conversion_rate", "company"])
		return (
			meta,
			"modified",
			BASE_AMOUNT,
			[*_company_filter(meta, ctx.company), ["status", "=", "Converted"]],
			_("Opportunities with status Converted, by the date they were last changed"),
		)
	meta = _need("Quotation", ["status", "transaction_date", "base_net_total", "company"])
	return (
		meta,
		"transaction_date",
		"base_net_total",
		[["docstatus", "=", 1], ["company", "=", ctx.company], ["status", "=", "Ordered"]],
		_("Quotations with status Ordered, by quotation date"),
	)


def _window(field, start, end):
	return _stamp(field, start, end) if field == "modified" else _span(field, start, end)


def _crm_won(ctx):
	meta, date_field, amount_field, base, how = _won_source(ctx)
	this_filters = [*base, _window(date_field, ctx.month, ctx.as_of)]
	total, n = _totals(meta.name, meta, this_filters, amount_field)
	_pt, prev_n = _totals(
		meta.name, meta, [*base, _window(date_field, ctx.last_month, ctx.last_same)], amount_field
	)
	basis = answer_basis(meta, this_filters)
	basis["note"] = how
	ctx.out["cards"].append(
		_card(
			"won_mtd",
			_("Won this month"),
			n,
			"",
			VS_LAST_MONTH,
			"up",
			basis,
			previous=prev_n,
			note=_("worth {0}").format(ctx.money(total)),
			amount=round(total, 2),
		)
	)


def _crm_created(ctx, key, label, doctype, extra=()):
	meta = _need(doctype, ["company"] if frappe.get_meta(doctype).has_field("company") else [])
	base = [*_company_filter(meta, ctx.company), *extra]
	this_filters = [*base, _stamp("creation", ctx.month, ctx.as_of)]
	_t, n = _totals(doctype, meta, this_filters)
	_t, previous = _totals(doctype, meta, [*base, _stamp("creation", ctx.last_month, ctx.last_same)])
	ctx.out["cards"].append(
		_card(key, label, n, "", VS_LAST_MONTH, "up", answer_basis(meta, this_filters), previous=previous)
	)


def _crm_new_leads(ctx):
	_crm_created(ctx, "new_leads_mtd", _("New leads this month"), "Lead")


def _crm_new_opportunities(ctx):
	_crm_created(ctx, "new_opportunities_mtd", _("New opportunities this month"), "Opportunity")


def _crm_stage_chart(ctx):
	meta = _need("Opportunity", ["status", "sales_stage", "opportunity_amount", "conversion_rate", "company"])
	filters = _crm_open_filters(ctx, meta)
	rows = sorted(_opportunity_rows(meta, filters, "sales_stage"), key=lambda r: -r["base"])[:8]
	if not rows:
		return ctx.skip("opportunities_by_stage", _("no open opportunities"))
	ctx.out["charts"].append(
		_chart(
			"opportunities_by_stage",
			"hbar",
			_("Open opportunities by stage"),
			ctx.currency,
			[r["group"] or _("No stage") for r in rows],
			[(_("Value"), [r["base"] for r in rows])],
			answer_basis(meta, filters, shown=len(rows)),
		)
	)


def _crm_won_chart(ctx):
	meta, date_field, amount_field, base, how = _won_source(ctx)
	labels, values = [], []
	for back in range(11, -1, -1):
		start = get_first_day(ctx.as_of, d_months=-back)
		end = min(add_days(get_first_day(start, d_months=1), -1), ctx.as_of)
		labels.append(start.strftime("%b %y"))
		values.append(_totals(meta.name, meta, [*base, _window(date_field, start, end)], amount_field)[0])
	first = get_first_day(ctx.as_of, d_months=-11)
	basis = answer_basis(meta, [*base, _window(date_field, first, ctx.as_of)])
	basis["note"] = how
	ctx.out["charts"].append(
		_chart("won_by_month", "bar", _("Won by month"), ctx.currency, labels, [(_("Won"), values)], basis)
	)


def _crm_leads_source_chart(ctx):
	field = lead_source_field() or "source"
	meta = _need("Lead", [field, "company"])
	since = add_days(ctx.as_of, -89)
	filters = [*_company_filter(meta, ctx.company), _stamp("creation", since, ctx.as_of)]
	rows = _grouped(
		"Lead",
		meta,
		filters,
		[f"{field} as source", sql_function("count", "name", "total")],
		field,
		order_by="total desc",
		limit=8,
	)
	if not rows:
		return ctx.skip("leads_by_source", _("no leads in the last 90 days"))
	labels = [r.source or _("No source") for r in rows]
	ctx.out["charts"].append(
		_chart(
			"leads_by_source",
			_ring_or_bar(labels),
			_("Leads by source (last 90 days)"),
			"",
			labels,
			[(_("Leads"), [r.total for r in rows])],
			answer_basis(meta, filters, shown=len(rows)),
		)
	)


# ------------------------------------------------------------------ support


def _ticket_meta(fields):
	doctype = _ticket_doctype()
	return doctype, _need(doctype, fields)


def _open_ticket_filters(meta, company):
	return [*_company_filter(meta, company), ["status", "not in", list(CLOSED_TICKET)]]


def _support_open(ctx):
	doctype, meta = _ticket_meta(["status"])
	filters = _open_ticket_filters(meta, ctx.company)
	_t, n = _totals(doctype, meta, filters)
	ctx.out["cards"].append(
		_card("open_tickets", _("Open tickets"), n, "", "", "down", answer_basis(meta, filters))
	)


def _support_past_sla(ctx):
	doctype, meta = _ticket_meta(["status", "agreement_status"])
	filters = [*_open_ticket_filters(meta, ctx.company), ["agreement_status", "=", "Failed"]]
	_t, n = _totals(doctype, meta, filters)
	basis = answer_basis(meta, filters)
	basis["note"] = _("Tickets whose Service Level Agreement shows Failed; needs an SLA to be set up")
	ctx.out["cards"].append(_card("past_sla", _("Past SLA"), n, "", "", "down", basis))


def _closed_field(meta):
	return "resolution_date" if meta.has_field("resolution_date") else "modified"


def _tickets_between(doctype, meta, company, kind, start, end):
	if kind == "opened":
		filters = [*_company_filter(meta, company), _span("opening_date", start, end)]
	else:
		field = _closed_field(meta)
		filters = [
			*_company_filter(meta, company),
			["status", "in", list(CLOSED_TICKET)],
			_window(field, start, end),
		]
	return _totals(doctype, meta, filters)[1], filters


def _support_week_cards(ctx):
	doctype, meta = _ticket_meta(["status", "opening_date"])
	start, prev_start, prev_end = add_days(ctx.as_of, -6), add_days(ctx.as_of, -13), add_days(ctx.as_of, -7)
	for key, label, kind, better in (
		("opened_7d", _("Opened in the last 7 days"), "opened", "down"),
		("closed_7d", _("Closed in the last 7 days"), "closed", "up"),
	):
		n, filters = _tickets_between(doctype, meta, ctx.company, kind, start, ctx.as_of)
		previous, _f = _tickets_between(doctype, meta, ctx.company, kind, prev_start, prev_end)
		basis = answer_basis(meta, filters)
		if kind == "closed" and _closed_field(meta) == "modified":
			basis["note"] = _("Resolved or closed tickets, by the date they were last changed")
		ctx.out["cards"].append(
			_card(key, label, n, "", _("vs the 7 days before"), better, basis, previous=previous)
		)


def _support_first_response(ctx):
	doctype, meta = _ticket_meta(["first_response_time", "first_responded_on", "opening_date"])
	since = add_days(ctx.as_of, -29)
	filters = [
		*_company_filter(meta, ctx.company),
		_span("opening_date", since, ctx.as_of),
		["first_responded_on", "is", "set"],
	]
	rows = _grouped(
		doctype,
		meta,
		filters,
		[sql_function("avg", "first_response_time", "seconds"), sql_function("count", "name", "cnt")],
		None,
	)
	if not rows or not rows[0].cnt:
		return ctx.skip("avg_first_response", _("no ticket opened in the last 30 days has a first response"))
	basis = answer_basis(meta, filters)
	basis["note"] = _("Average First Response Time of tickets opened in the last 30 days")
	ctx.out["cards"].append(
		_card(
			"avg_first_response",
			_("Average first response (30 days)"),
			flt(rows[0].seconds) / 3600,
			_("hours"),
			"",
			"down",
			basis,
			note=_("{0} tickets").format(rows[0].cnt),
		)
	)


def _support_priority_chart(ctx):
	doctype, meta = _ticket_meta(["status", "priority"])
	filters = _open_ticket_filters(meta, ctx.company)
	rows = _grouped(
		doctype,
		meta,
		filters,
		["priority", sql_function("count", "name", "total")],
		"priority",
		order_by="total desc",
		limit=8,
	)
	if not rows:
		return ctx.skip("open_by_priority", _("no open tickets"))
	labels = [r.priority or _("No priority") for r in rows]
	ctx.out["charts"].append(
		_chart(
			"open_by_priority",
			_ring_or_bar(labels),
			_("Open tickets by priority"),
			"",
			labels,
			[(_("Tickets"), [r.total for r in rows])],
			answer_basis(meta, filters, shown=len(rows)),
		)
	)


def _support_week_chart(ctx):
	doctype, meta = _ticket_meta(["status", "opening_date"])
	labels, opened, closed = [], [], []
	for back in range(7, -1, -1):
		end = add_days(ctx.as_of, -7 * back)
		start = add_days(end, -6)
		labels.append(start.strftime("%d %b"))
		opened.append(_tickets_between(doctype, meta, ctx.company, "opened", start, end)[0])
		closed.append(_tickets_between(doctype, meta, ctx.company, "closed", start, end)[0])
	filters = [
		*_company_filter(meta, ctx.company),
		_span("opening_date", add_days(ctx.as_of, -55), ctx.as_of),
	]
	basis = answer_basis(meta, filters)
	basis["note"] = _(
		"Each week is 7 days ending as_of and labelled by its first day; closed counts resolved or closed tickets"
	)
	ctx.out["charts"].append(
		_chart(
			"opened_vs_closed_by_week",
			"bar",
			_("Tickets opened and closed by week"),
			"",
			labels,
			[(_("Opened"), opened), (_("Closed"), closed)],
			basis,
		)
	)


# ------------------------------------------------------------------ the departments


def _wrap_payables(ctx):
	_payables(ctx.company, ctx.as_of, ctx.currency, ctx.out, ctx.skipped)


def _wrap_reorder(ctx):
	_stock(ctx.company, ctx.as_of, ctx.out, ctx.skipped)


# department -> (card keys and chart keys in display order, [(keys, step)])
STEPS = {
	"sales": [
		(("orders_mtd",), _sales_orders_card),
		(("quotations_open",), _sales_quotations_card),
		(("orders_to_deliver",), _sales_to_deliver_card),
		(("avg_invoice_mtd",), _sales_average_card),
		(("sales_by_item_group_mtd",), _sales_item_group_chart),
		(("orders_by_month",), _orders_by_month_chart),
	],
	"buying": [
		(("purchases_mtd",), _purchases_card),
		(("open_pos",), _open_pos_card),
		(("pos_late",), _late_pos_card),
		(("payables_7d",), _wrap_payables),
		(("purchases_by_supplier_mtd",), _purchases_by_supplier_chart),
		(("purchases_by_month",), _purchases_by_month_chart),
	],
	"stock": [
		(("stock_value",), _stock_value_card),
		(("stock_below_reorder",), _wrap_reorder),
		(("stock_received_mtd", "stock_issued_mtd", "stock_in_out_by_month"), _stock_movement),
		(("slow_movers",), _stock_slow_movers),
		(("stock_by_warehouse",), _stock_by_warehouse_chart),
	],
	"hr": [
		(("active_employees",), _hr_active),
		(("present_today",), _hr_present),
		(("on_leave_today",), _hr_on_leave),
		(("leave_to_approve",), _hr_to_approve),
		(("joiners_mtd",), _hr_joiners),
		(("leavers_mtd",), _hr_leavers),
		(("open_job_openings",), _hr_openings),
		(("headcount_by_department",), _hr_headcount_chart),
		(("leave_by_type_mtd",), _hr_leave_chart),
	],
	"crm": [
		(("open_opportunities",), _crm_open),
		(("won_mtd",), _crm_won),
		(("new_leads_mtd",), _crm_new_leads),
		(("new_opportunities_mtd",), _crm_new_opportunities),
		(("opportunities_by_stage",), _crm_stage_chart),
		(("won_by_month",), _crm_won_chart),
		(("leads_by_source",), _crm_leads_source_chart),
	],
	"support": [
		(("open_tickets",), _support_open),
		(("past_sla",), _support_past_sla),
		(("opened_7d", "closed_7d"), _support_week_cards),
		(("avg_first_response",), _support_first_response),
		(("open_by_priority",), _support_priority_chart),
		(("opened_vs_closed_by_week",), _support_week_chart),
	],
}
DEPARTMENTS = ("business", *STEPS)


def build(department, company, as_of, currency, out):
	"""Fill `out` (cards, charts) for a department and return the skipped list."""
	skipped = []
	ctx = _Ctx(company, as_of, currency, out, skipped)
	order = [k for keys, _step in STEPS[department] for k in keys]
	for keys, step in STEPS[department]:
		try:
			step(ctx)
		except _Skip as e:
			skipped.extend({"key": k, "reason": str(e)} for k in keys)
		except (ToolError, frappe.PermissionError) as e:
			skipped.extend({"key": k, "reason": str(e) or _("Not permitted")} for k in keys)
	out["cards"].sort(key=lambda c: order.index(c["key"]))
	out["charts"].sort(key=lambda c: order.index(c["key"]))
	return sorted(skipped, key=lambda s: order.index(s["key"]) if s["key"] in order else len(order))
