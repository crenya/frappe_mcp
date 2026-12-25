"""Answer accuracy check: the release gate for "every number is right".

The assistant never adds figures up itself; every number it states comes from a tool. This module asks
the tools the questions a user would ask (through `call_tool`, the dispatcher the MCP endpoint uses, as
the current user) and works out the answer a second way, with plain SQL over the base tables and none
of the tools' helpers. A case passes when both agree: amounts within 0.01, counts exactly.

Run it with `bench --site X execute frappe_mcp.accuracy.run`, or as a System Manager through
`frappe_mcp.accuracy.report`. It only reads. No language model is involved.
"""

import calendar
from datetime import date

import frappe
from frappe import _
from frappe.utils import add_days, add_months, flt, get_first_day, getdate, today

from frappe_mcp.tools import call_tool

AMOUNT_TOLERANCE = 0.01
BANK_TYPES = ("Bank", "Cash")
AGEING = ("not_due", "1_30", "31_60", "61_90", "over_90")
AGEING_NAMES = (
	"Not yet due",
	"1-30 days overdue",
	"31-60 days overdue",
	"61-90 days overdue",
	"Over 90 days",
)
OPEN_PO_SKIP = ("Closed", "Completed", "On Hold", "Delivered")


# ------------------------------------------------------------------ comparison


def same(got, expected, exact=False):
	"""Whether two results agree: amounts within the tolerance, counts and text exactly, lists and
	dicts item by item."""
	if isinstance(expected, dict):
		return (
			isinstance(got, dict)
			and set(got) == set(expected)
			and all(same(got[k], expected[k], exact) for k in expected)
		)
	if isinstance(expected, list | tuple):
		return (
			isinstance(got, list | tuple)
			and len(got) == len(expected)
			and all(same(g, e, exact) for g, e in zip(got, expected, strict=True))
		)
	if isinstance(expected, bool) or expected is None or isinstance(expected, str):
		return got == expected
	if isinstance(got, bool) or not isinstance(got, int | float):
		return False
	if exact:
		return got == expected
	return abs(flt(got) - flt(expected)) <= AMOUNT_TOLERANCE


def _plain(value):
	"""JSON-friendly copy of a result (Decimals and dates become numbers and text)."""
	if isinstance(value, dict):
		return {str(k): _plain(v) for k, v in value.items()}
	if isinstance(value, list | tuple | set):
		return [_plain(v) for v in value]
	if isinstance(value, date):
		return str(value)
	if isinstance(value, int | float | str | bool) or value is None:
		return value
	return flt(value)


class Noted:
	"""A tool answer with a remark to show beside it (e.g. that only part of the rows came back)."""

	def __init__(self, value, note):
		self.value, self.note = value, note


class Case:
	"""One question: `ask` returns what the tool says, `truth` what the books say. `compare` replaces
	the default comparison where several answers are equally right (customers tied at a top-5 cut-off)."""

	def __init__(self, id, area, question, tool, ask, truth, exact=False, compare=None):
		self.id, self.area, self.question, self.tool = id, area, question, tool
		self.ask, self.truth, self.exact, self.compare = ask, truth, exact, compare

	def run(self):
		row = {"id": self.id, "area": self.area, "question": self.question, "tool": self.tool}
		try:
			got = self.ask()
			note = None
			if isinstance(got, Noted):
				got, note = got.value, got.note
			got, expected = _plain(got), _plain(self.truth())
			ok = self.compare(got, expected) if self.compare else same(got, expected, self.exact)
			row.update(got=got, expected=expected, ok=ok, note=note)
		except Exception as e:
			row.update(got=None, expected=None, ok=False, note=f"{type(e).__name__}: {e}")
		return row


# ------------------------------------------------------------------ independent route (SQL)


def _value(sql, **params):
	rows = frappe.db.sql(sql, params)
	return rows[0][0] if rows else None


def _amount(sql, **params):
	return flt(_value(sql, **params))


def _sales(company, start, end, extra=""):
	"""Net sales (base net total of submitted invoices, credit notes subtract) between two dates."""
	return _amount(
		f"""select sum(base_net_total) from `tabSales Invoice`
		where docstatus = 1 and company = %(company)s and posting_date between %(start)s and %(end)s {extra}""",
		company=company,
		start=start,
		end=end,
	)


def _sales_count(company, start, end, returns=0):
	return int(
		_value(
			"""select count(*) from `tabSales Invoice`
			where docstatus = 1 and company = %(company)s and is_return = %(returns)s
			and posting_date between %(start)s and %(end)s""",
			company=company,
			start=start,
			end=end,
			returns=returns,
		)
		or 0
	)


def _month_totals(company, start, end):
	rows = frappe.db.sql(
		"""select concat(year(posting_date), '-', lpad(month(posting_date), 2, '0')), sum(base_net_total)
		from `tabSales Invoice`
		where docstatus = 1 and company = %(company)s and posting_date between %(start)s and %(end)s
		group by 1""",
		{"company": company, "start": start, "end": end},
	)
	return {k: flt(v) for k, v in rows}


def _outstanding_rows(doctype, company, currency=None, as_of=None):
	"""(party, party_name, currency, outstanding, days past due on as_of is added by the caller)."""
	party = "customer" if doctype == "Sales Invoice" else "supplier"
	return frappe.db.sql(
		f"""select {party}, outstanding_amount, currency, coalesce(due_date, posting_date)
		from `tab{doctype}`
		where docstatus = 1 and outstanding_amount > 0 and company = %(company)s
		and (%(currency)s is null or currency = %(currency)s)
		and (%(as_of)s is null or posting_date <= %(as_of)s)""",
		{"company": company, "currency": currency, "as_of": as_of},
	)


def _receivable_figures(company, currency, as_of):
	"""{outstanding, overdue, per ageing bucket, by_customer} by plain arithmetic over the invoices."""
	out = {"outstanding": 0.0, "overdue": 0.0, **dict.fromkeys(AGEING, 0.0)}
	by_customer = {}
	for customer, amount, _cur, due in _outstanding_rows("Sales Invoice", company, currency, as_of):
		amount = flt(amount)
		days = (as_of - getdate(due)).days
		bucket = (
			"not_due"
			if days <= 0
			else "1_30"
			if days <= 30
			else "31_60"
			if days <= 60
			else "61_90"
			if days <= 90
			else "over_90"
		)
		out[bucket] += amount
		out["outstanding"] += amount
		if days > 0:
			out["overdue"] += amount
		by_customer[customer] = by_customer.get(customer, 0.0) + amount
	return out, by_customer


def _cash_accounts(company):
	return [
		r[0]
		for r in frappe.db.sql(
			"""select name from `tabAccount` where company = %(company)s and is_group = 0
			and account_type in %(types)s""",
			{"company": company, "types": BANK_TYPES},
		)
	]


def _ledger_balance(company, accounts, on):
	if not accounts:
		return 0.0
	return _amount(
		"""select sum(debit) - sum(credit) from `tabGL Entry`
		where is_cancelled = 0 and company = %(company)s and account in %(accounts)s
		and posting_date <= %(on)s""",
		company=company,
		accounts=accounts,
		on=on,
	)


def _below_reorder(company):
	return int(
		_value(
			"""select count(*) from `tabBin` b
			join `tabItem Reorder` r on r.parent = b.item_code and r.warehouse = b.warehouse
			join `tabItem` i on i.name = b.item_code
			join `tabWarehouse` w on w.name = b.warehouse
			where r.parentfield = 'reorder_levels' and r.warehouse_reorder_level > 0
			and i.disabled = 0 and i.is_stock_item = 1
			and w.company = %(company)s and w.is_group = 0
			and b.projected_qty < r.warehouse_reorder_level""",
			company=company,
		)
		or 0
	)


def _lines_to_reorder(company):
	"""Bins below their reorder level, or below zero with or without one."""
	return int(
		_value(
			"""select count(distinct b.name) from `tabBin` b
			join `tabItem` i on i.name = b.item_code
			join `tabWarehouse` w on w.name = b.warehouse
			left join `tabItem Reorder` r on r.parent = b.item_code and r.warehouse = b.warehouse
				and r.parentfield = 'reorder_levels' and r.warehouse_reorder_level > 0
			where i.disabled = 0 and i.is_stock_item = 1
			and w.company = %(company)s and w.is_group = 0
			and (b.projected_qty < 0 or b.projected_qty < r.warehouse_reorder_level)""",
			company=company,
		)
		or 0
	)


def _stock_value_by_warehouse(company):
	rows = frappe.db.sql(
		"""select s.warehouse, sum(s.stock_value_difference) from `tabStock Ledger Entry` s
		join `tabWarehouse` w on w.name = s.warehouse
		where s.is_cancelled = 0 and w.company = %(company)s and w.is_group = 0
		group by s.warehouse""",
		{"company": company},
	)
	return {w: flt(v) for w, v in rows}


def _payables(company, start=None, end=None):
	return _amount(
		"""select sum(outstanding_amount) from `tabPurchase Invoice`
		where docstatus = 1 and outstanding_amount > 0 and company = %(company)s
		and (%(start)s is null or due_date between %(start)s and %(end)s)""",
		company=company,
		start=start,
		end=end,
	)


def _late_orders(company, as_of):
	return int(
		_value(
			"""select count(*) from `tabPurchase Order`
			where docstatus = 1 and company = %(company)s and per_received < 100
			and status not in %(skip)s and schedule_date < %(as_of)s""",
			company=company,
			skip=OPEN_PO_SKIP,
			as_of=as_of,
		)
		or 0
	)


def _top_by(rows, n=5):
	"""The n largest of {name: amount}, largest first."""
	best = sorted(rows.items(), key=lambda kv: (-kv[1], str(kv[0])))[:n]
	return {k: round(v, 2) for k, v in best}


def _top_matcher(totals, n=5):
	"""Comparison for a top-n answer: the amounts are the n largest, and each listed name carries its
	own true total (names tied at the cut-off may come in either order)."""

	def compare(got, expected):
		everyone = totals()
		if not isinstance(got, dict):
			return False
		largest = sorted((v for v in everyone.values()), reverse=True)[:n]
		return sorted(got.values(), reverse=True) == [round(v, 2) for v in largest] and all(
			abs(v - everyone.get(k, 0)) <= AMOUNT_TOLERANCE for k, v in got.items()
		)

	return compare


# ------------------------------------------------------------------ asking the tools


def _tool(name, args):
	return call_tool(name, args)


def _agg(doctype, field, filters, group_by=None, period=None, order_by=None, limit=None, function="sum"):
	args = {"doctype": doctype, "metrics": [{"function": function, "field": field}], "filters": filters}
	if group_by:
		args["group_by"] = group_by
	if period:
		args["period"] = period
	if order_by:
		args["order_by"] = order_by
	if limit:
		args["limit"] = limit
	return _tool("aggregate", args)


def _agg_total(doctype, field, filters):
	rows = _agg(doctype, field, filters)["rows"]
	return flt(rows[0][f"sum_{field}"]) if rows else 0.0


def _span(start, end):
	return ["posting_date", "between", [str(start), str(end)]]


def _sales_filters(company, start, end):
	return [["docstatus", "=", 1], ["company", "=", company], _span(start, end)]


def _month_name(d):
	return f"{calendar.month_name[d.month]} {d.year}"


def _month_end(d):
	return date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])


# ------------------------------------------------------------------ the cases


class _Run:
	"""Everything the cases share: the company, dates, and tool results read once."""

	def __init__(self, company, as_of):
		self.company, self.as_of = company, as_of
		self.currency = frappe.get_cached_value("Company", company, "default_currency")
		self.month_start = get_first_day(as_of)
		self.last_start = get_first_day(add_months(as_of, -1))
		self.last_end = add_days(self.month_start, -1)
		self.past_start = get_first_day(add_months(as_of, -2))
		self.past_end = _month_end(self.past_start)
		self.first_of_year = get_first_day(add_months(as_of, -11))
		self._memo = {}

	def once(self, key, fn):
		if key not in self._memo:
			self._memo[key] = fn()
		return self._memo[key]

	def receivables(self):
		return self.once(
			"receivables",
			lambda: _tool(
				"receivables_summary", {"company": self.company, "as_of": str(self.as_of), "limit": 1}
			),
		)

	def receivable_totals(self):
		return self.receivables()["totals_by_currency"].get(self.currency) or {}

	def sales_by_month(self):
		return self.once(
			"sales_by_month",
			lambda: _agg(
				"Sales Invoice",
				"base_net_total",
				_sales_filters(self.company, self.first_of_year, _month_end(self.as_of)),
				group_by="posting_date",
				period="month",
				limit=24,
			),
		)

	def dashboard(self):
		def read():
			from frappe_mcp import dashboard_tools

			frappe.cache.delete_value(dashboard_tools._cache_key(self.company, self.as_of))
			return _tool("business_dashboard", {"company": self.company, "as_of": str(self.as_of)})

		return self.once("dashboard", read)

	def card(self, key):
		return {c["key"]: c for c in self.dashboard()["cards"]}.get(key)

	def department(self, name):
		"""A department dashboard, or None when the site does not offer it."""

		def read():
			from frappe_mcp import dashboard_tools
			from frappe_mcp.guards import ToolError

			frappe.cache.delete_value(dashboard_tools._cache_key(self.company, self.as_of, name))
			try:
				return _tool(
					"business_dashboard",
					{"company": self.company, "as_of": str(self.as_of), "department": name},
				)
			except ToolError:
				return None

		return self.once(f"department.{name}", read)

	def department_card(self, name, key):
		out = self.department(name)
		return None if out is None else {c["key"]: c for c in out["cards"]}.get(key)

	def department_chart(self, name, key):
		out = self.department(name)
		return None if out is None else {c["key"]: c for c in out["charts"]}.get(key)

	def cash_flow(self):
		return self.once(
			"cash_flow",
			lambda: _tool("cash_flow", {"company": self.company, "months": 6, "as_of": str(self.as_of)}),
		)

	def chart(self, key):
		return {c["key"]: c for c in self.dashboard()["charts"]}.get(key)


def _sales_cases(r):
	c, cases = r.company, []

	def net(id, question, start, end):
		cases.append(
			Case(
				id,
				"sales",
				question,
				"aggregate",
				lambda s=start, e=end: _agg_total("Sales Invoice", "base_net_total", _sales_filters(c, s, e)),
				lambda s=start, e=end: _sales(c, s, e),
			)
		)

	net("sales.net.this_month", "What are our net sales this month?", r.month_start, r.as_of)
	net("sales.net.last_month", "What were our net sales last month?", r.last_start, r.last_end)
	net(
		"sales.net.fixed_month",
		f"What were our net sales in {_month_name(r.past_start)}?",
		r.past_start,
		r.past_end,
	)

	for back in range(11, -1, -1):
		start = get_first_day(add_months(r.as_of, -back))
		key = f"{start.year}-{start.month:02d}"

		def ask(key=key):
			rows = {x["period"]: flt(x["sum_base_net_total"]) for x in r.sales_by_month()["rows"]}
			return rows.get(key, 0.0)

		def truth(start=start, key=key):
			return _month_totals(c, start, _month_end(start)).get(key, 0.0)

		cases.append(
			Case(
				f"sales.by_month.{key}",
				"sales",
				f"What were our net sales in {_month_name(start)}? (sales by month)",
				"aggregate",
				ask,
				truth,
			)
		)

	def top_ask():
		rows = _agg(
			"Sales Invoice",
			"base_net_total",
			_sales_filters(c, r.first_of_year, r.as_of),
			group_by="customer",
			order_by="sum_base_net_total desc",
			limit=5,
		)["rows"]
		return {x["customer"]: round(flt(x["sum_base_net_total"]), 2) for x in rows}

	def everyone():
		rows = frappe.db.sql(
			"""select customer, sum(base_net_total) from `tabSales Invoice`
			where docstatus = 1 and company = %(company)s and posting_date between %(start)s and %(end)s
			group by customer""",
			{"company": c, "start": r.first_of_year, "end": r.as_of},
		)
		return {k: flt(v) for k, v in rows}

	cases.append(
		Case(
			"sales.top_customers",
			"sales",
			"Who are our top 5 customers by sales over the last 12 months?",
			"aggregate",
			top_ask,
			lambda: _top_by(everyone()),
			compare=_top_matcher(everyone),
		)
	)

	for id, question, start, end in (
		(
			"sales.count.this_month",
			"How many sales invoices did we raise this month?",
			r.month_start,
			r.as_of,
		),
		(
			"sales.count.last_month",
			"How many sales invoices did we raise last month?",
			r.last_start,
			r.last_end,
		),
	):
		cases.append(
			Case(
				id,
				"sales",
				question,
				"count_documents",
				lambda s=start, e=end: _tool(
					"count_documents",
					{
						"doctype": "Sales Invoice",
						"filters": [*_sales_filters(c, s, e), ["is_return", "=", 0]],
					},
				)["count"],
				lambda s=start, e=end: _sales_count(c, s, e),
				exact=True,
			)
		)

	def credit_ask():
		rows = _agg(
			"Sales Invoice",
			"base_net_total",
			_sales_filters(c, r.month_start, r.as_of),
			group_by="is_return",
		)["rows"]
		by = {int(x["is_return"]): flt(x["sum_base_net_total"]) for x in rows}
		return {"invoices": by.get(0, 0.0), "credit_notes": by.get(1, 0.0), "net": sum(by.values())}

	def credit_truth():
		gross = _sales(c, r.month_start, r.as_of, "and is_return = 0")
		returns = _sales(c, r.month_start, r.as_of, "and is_return = 1")
		return {"invoices": gross, "credit_notes": returns, "net": gross + returns}

	cases.append(
		Case(
			"sales.credit_notes_netted",
			"sales",
			f"What did we invoice and credit in {_month_name(r.month_start)}, and what is the net?",
			"aggregate",
			credit_ask,
			credit_truth,
		)
	)
	return cases


def _receivable_cases(r):
	c, cur, cases = r.company, r.currency, []

	def figures():
		return _receivable_figures(c, cur, r.as_of)[0]

	cases.append(
		Case(
			"receivables.total",
			"receivables",
			"How much do customers owe us in total?",
			"receivables_summary",
			lambda: flt(r.receivable_totals().get("outstanding")),
			lambda: figures()["outstanding"],
		)
	)
	cases.append(
		Case(
			"receivables.overdue",
			"receivables",
			"How much of that is overdue?",
			"receivables_summary",
			lambda: flt(r.receivable_totals().get("overdue")),
			lambda: figures()["overdue"],
		)
	)
	for key, name in zip(AGEING, AGEING_NAMES, strict=True):
		cases.append(
			Case(
				f"receivables.ageing.{key}",
				"receivables",
				f"How much is outstanding in the '{name}' bucket?",
				"receivables_summary",
				lambda key=key: flt(r.receivable_totals().get(key)),
				lambda key=key: figures()[key],
			)
		)

	def top_ask():
		rows = _agg(
			"Sales Invoice",
			"outstanding_amount",
			[
				["docstatus", "=", 1],
				["outstanding_amount", ">", 0],
				["company", "=", c],
				["currency", "=", cur],
				["posting_date", "<=", str(r.as_of)],
			],
			group_by="customer",
			order_by="sum_outstanding_amount desc",
			limit=5,
		)["rows"]
		return {x["customer"]: round(flt(x["sum_outstanding_amount"]), 2) for x in rows}

	def everyone():
		return _receivable_figures(c, cur, r.as_of)[1]

	cases.append(
		Case(
			"receivables.top_customers",
			"receivables",
			"Which 5 customers owe us the most?",
			"aggregate",
			top_ask,
			lambda: _top_by(everyone()),
			compare=_top_matcher(everyone),
		)
	)
	cases.append(
		Case(
			"receivables.explain_outstanding",
			"receivables",
			"Why is this invoice still outstanding?",
			"explain_outstanding",
			lambda: _outstanding_ask(c),
			lambda: _outstanding_truth(c),
		)
	)
	cases.append(
		Case(
			"receivables.ar_vs_gl",
			"receivables",
			"Why does Accounts Receivable not match Debtors in the General Ledger?",
			"explain_ar_vs_gl",
			lambda: _ar_gl_ask(c, r.as_of),
			lambda: _ar_gl_truth(c, r.as_of),
		)
	)
	return cases


def _payable_cases(r):
	c = r.company
	base = [["docstatus", "=", 1], ["outstanding_amount", ">", 0], ["company", "=", c]]
	return [
		Case(
			"payables.total",
			"payables",
			"How much do we owe suppliers in total?",
			"aggregate",
			lambda: _agg_total("Purchase Invoice", "outstanding_amount", base),
			lambda: _payables(c),
		),
		Case(
			"payables.due_7d",
			"payables",
			"How much do we have to pay suppliers in the next 7 days?",
			"aggregate",
			lambda: _agg_total(
				"Purchase Invoice",
				"outstanding_amount",
				[*base, ["due_date", "between", [str(r.as_of), str(add_days(r.as_of, 7))]]],
			),
			lambda: _payables(c, r.as_of, add_days(r.as_of, 7)),
		),
	]


def _cash_cases(r):
	c = r.company

	def ask(on):
		accounts = _cash_accounts(c)
		if not accounts:
			return 0.0
		rows = _tool(
			"aggregate",
			{
				"doctype": "GL Entry",
				"metrics": [{"function": "sum", "field": "debit"}, {"function": "sum", "field": "credit"}],
				"filters": [
					["company", "=", c],
					["is_cancelled", "=", 0],
					["account", "in", accounts],
					["posting_date", "<=", str(on)],
				],
			},
		)["rows"]
		return flt(rows[0]["sum_debit"]) - flt(rows[0]["sum_credit"]) if rows else 0.0

	return [
		Case(
			"cash.balance.today",
			"cash",
			"How much cash and bank balance do we have today?",
			"aggregate",
			lambda: ask(r.as_of),
			lambda: _ledger_balance(c, _cash_accounts(c), r.as_of),
		),
		Case(
			"cash.balance.30d_ago",
			"cash",
			"What was our cash and bank balance 30 days ago?",
			"aggregate",
			lambda: ask(add_days(r.as_of, -30)),
			lambda: _ledger_balance(c, _cash_accounts(c), add_days(r.as_of, -30)),
		),
	]


def _stock_below(r):
	result = _tool("stock_reorder", {"company": r.company, "as_of": str(r.as_of), "limit": 1000})
	n = sum(1 for x in result["rows"] if x["reason"] == "below_reorder_level")
	if result["line_count"] > len(result["rows"]):
		return Noted(n, f"only {len(result['rows'])} of {result['line_count']} lines shown")
	return n


def _stock_cases(r):
	c = r.company
	return [
		Case(
			"stock.below_reorder",
			"stock",
			"How many items are below their reorder level?",
			"stock_reorder",
			lambda: _stock_below(r),
			lambda: _below_reorder(c),
			exact=True,
		),
		Case(
			"stock.value_by_warehouse",
			"stock",
			"What is our stock worth in each warehouse?",
			"aggregate",
			lambda: _stock_value_ask(r),
			lambda: {w: round(v, 2) for w, v in _stock_value_by_warehouse(c).items() if abs(v) > 0.005},
		),
		Case(
			"stock.explain_rate",
			"stock",
			"Why does the last stock movement carry this rate?",
			"explain_stock_rate",
			lambda: _rate_ask(c),
			lambda: _rate_truth(c),
		),
		Case(
			"stock.vs_gl",
			"stock",
			"Why does Stock Balance not match Stock in Hand in the accounts?",
			"explain_stock_vs_gl",
			lambda: _stock_gl_ask(c, r.as_of),
			lambda: _stock_gl_truth(c, r.as_of),
		),
	]


def _last_outgoing(company):
	"""The company's latest stock movement out of a warehouse, straight from the ledger table."""
	rows = frappe.db.sql(
		"""select name, voucher_type, voucher_no, item_code, warehouse, actual_qty, stock_value_difference,
			posting_datetime, creation
		from `tabStock Ledger Entry`
		where company = %(company)s and is_cancelled = 0 and actual_qty < 0
		order by posting_datetime desc, creation desc limit 1""",
		{"company": company},
		as_dict=True,
	)
	return rows[0] if rows else None


def _rate_truth(company):
	sle = _last_outgoing(company)
	if not sle:
		return None
	before = _value(
		"""select qty_after_transaction from `tabStock Ledger Entry`
		where item_code = %(item)s and warehouse = %(wh)s and is_cancelled = 0
			and (posting_datetime < %(at)s or (posting_datetime = %(at)s and creation < %(created)s))
		order by posting_datetime desc, creation desc limit 1""",
		item=sle.item_code,
		wh=sle.warehouse,
		at=sle.posting_datetime,
		created=sle.creation,
	)
	return {
		"rate": round(abs(flt(sle.stock_value_difference) / flt(sle.actual_qty)), 4),
		"qty_before": flt(before),
	}


def _rate_ask(company):
	sle = _last_outgoing(company)
	if not sle:
		return None
	result = _tool(
		"explain_stock_rate",
		{
			"voucher_type": sle.voucher_type,
			"voucher_no": sle.voucher_no,
			"item_code": sle.item_code,
			"warehouse": sle.warehouse,
		},
	)
	line = next(x for x in result["lines"] if x["direction"] == "out")
	return {"rate": round(line["rate_used"], 4), "qty_before": flt(line["before"]["qty"])}


def _outstanding_invoice(company):
	rows = frappe.db.sql(
		"""select name from `tabSales Invoice`
		where company = %(company)s and docstatus = 1 and outstanding_amount != 0
		order by posting_date desc, creation desc limit 1""",
		{"company": company},
	)
	return rows[0][0] if rows else None


def _outstanding_truth(company):
	name = _outstanding_invoice(company)
	if not name:
		return None
	return round(
		flt(
			_value(
				"""select sum(amount_in_account_currency) from `tabPayment Ledger Entry`
				where against_voucher_type = 'Sales Invoice' and against_voucher_no = %(name)s and delinked = 0""",
				name=name,
			)
		),
		2,
	)


def _outstanding_ask(company):
	name = _outstanding_invoice(company)
	if not name:
		return None
	return _tool("explain_outstanding", {"voucher_type": "Sales Invoice", "voucher_no": name})["outstanding"]


def _ar_gl_truth(company, as_of):
	"""Per receivable account: GL balance minus the payment ledger, straight from the tables."""
	accounts = frappe.get_all(
		"Account", filters={"company": company, "account_type": "Receivable", "is_group": 0}, pluck="name"
	)
	out = {}
	for account in accounts:
		books = _amount(
			"""select sum(debit) - sum(credit) from `tabGL Entry`
			where company = %(c)s and account = %(a)s and is_cancelled = 0 and posting_date <= %(d)s""",
			c=company,
			a=account,
			d=as_of,
		)
		ledger = _amount(
			"""select sum(amount) from `tabPayment Ledger Entry`
			where company = %(c)s and account = %(a)s and delinked = 0 and posting_date <= %(d)s""",
			c=company,
			a=account,
			d=as_of,
		)
		out[account] = round(books - ledger, 2)
	return out


def _ar_gl_ask(company, as_of):
	result = _tool("explain_ar_vs_gl", {"company": company, "as_of": str(as_of), "days": 30})
	return {a["account"]: a["difference"] for a in result["accounts"]}


def _stock_gl_truth(company, as_of):
	"""Stock ledger value and stock account balance per account, straight from the tables."""
	from erpnext.stock import get_warehouse_account_map

	by = {}
	for name, w in get_warehouse_account_map(company).items():
		if not w.is_group and w.account:
			by.setdefault(w.account, []).append(name)
	out = {}
	for account, warehouses in by.items():
		stock = flt(
			_value(
				"""select sum(stock_value_difference) from `tabStock Ledger Entry`
				where company = %(c)s and is_cancelled = 0 and posting_date <= %(d)s and warehouse in %(w)s""",
				c=company,
				d=as_of,
				w=tuple(warehouses),
			)
		)
		books = flt(
			_value(
				"""select sum(debit) - sum(credit) from `tabGL Entry`
				where company = %(c)s and is_cancelled = 0 and posting_date <= %(d)s and account = %(a)s""",
				c=company,
				d=as_of,
				a=account,
			)
		)
		out[account] = round(books - stock, 2)
	return out


def _stock_gl_ask(company, as_of):
	result = _tool("explain_stock_vs_gl", {"company": company, "as_of": str(as_of), "days": 30})
	return {a["account"]: a["difference"] for a in result["accounts"] if not a.get("no_warehouse")}


def _stock_value_ask(r):
	warehouses = frappe.get_all("Warehouse", filters={"company": r.company, "is_group": 0}, pluck="name")
	if not warehouses:
		return {}
	rows = _agg(
		"Bin",
		"stock_value",
		[["warehouse", "in", warehouses]],
		group_by="warehouse",
		limit=1000,
	)["rows"]
	return {
		x["warehouse"]: round(flt(x["sum_stock_value"]), 2)
		for x in rows
		if abs(flt(x["sum_stock_value"])) > 0.005
	}


def _buying_cases(r):
	c = r.company
	return [
		Case(
			"buying.purchases_this_month",
			"buying",
			"How much did we buy this month?",
			"aggregate",
			lambda: _agg_total(
				"Purchase Invoice", "base_net_total", _sales_filters(c, r.month_start, r.as_of)
			),
			lambda: _amount(
				"""select sum(base_net_total) from `tabPurchase Invoice`
				where docstatus = 1 and company = %(company)s and posting_date between %(start)s and %(end)s""",
				company=c,
				start=r.month_start,
				end=r.as_of,
			),
		),
		Case(
			"buying.late_purchase_orders",
			"buying",
			"How many purchase orders are late?",
			"overdue_purchase_orders",
			lambda: _tool("overdue_purchase_orders", {"company": c, "as_of": str(r.as_of)})["order_count"],
			lambda: _late_orders(c, r.as_of),
			exact=True,
		),
	]


def _basis_problems(filters, basis):
	"""What is wrong with a basis: filters it does not mention, a link that is not an app URL."""
	problems = []
	words = " | ".join(basis.get("filters") or []).lower()
	for field, _op, value in filters:
		label = frappe.get_meta("Sales Invoice").get_label(field).lower()
		if field == "docstatus":
			if "submitted" not in words:
				problems.append("docstatus")
			continue
		values = value if isinstance(value, list) else [value]
		if label not in words or not all(str(v).lower() in words for v in values):
			problems.append(field)
	if not str(basis.get("open") or "").startswith("/app/"):
		problems.append(f"open={basis.get('open')}")
	return problems


def _basis_cases(r):
	filters = _sales_filters(r.company, r.month_start, r.as_of)

	def ask(tool, args):
		return lambda: _basis_problems(filters, _tool(tool, {"doctype": "Sales Invoice", **args})["basis"])

	return [
		Case(
			"basis.search",
			"basis",
			"Show me this month's sales invoices (does the answer say what it covered?)",
			"search_documents",
			ask("search_documents", {"filters": filters, "fields": ["name"], "limit": 5}),
			lambda: [],
		),
		Case(
			"basis.count",
			"basis",
			"How many invoices this month (does the answer say what it covered?)",
			"count_documents",
			ask("count_documents", {"filters": filters}),
			lambda: [],
		),
		Case(
			"basis.aggregate",
			"basis",
			"Total sales this month (does the answer say what it covered?)",
			"aggregate",
			ask(
				"aggregate", {"filters": filters, "metrics": [{"function": "sum", "field": "base_net_total"}]}
			),
			lambda: [],
		),
	]


def _dashboard_cases(r):
	c, cur, cases = r.company, r.currency, []

	def card_case(key, question, ask, truth):
		def read():
			card = r.card(key)
			return None if card is None else ask(card)

		cases.append(Case(f"dashboard.card.{key}", "dashboard", question, "business_dashboard", read, truth))

	week_ago = add_days(r.as_of, -7)
	last_days = calendar.monthrange(r.last_start.year, r.last_start.month)[1]
	same_days_end = add_days(r.last_start, min(r.as_of.day, last_days) - 1)

	card_case(
		"sales_today",
		"What are today's sales, against the same weekday last week?",
		lambda k: {"value": k["value"], "previous": k["previous"]},
		lambda: {"value": _sales(c, r.as_of, r.as_of), "previous": _sales(c, week_ago, week_ago)},
	)
	card_case(
		"sales_mtd",
		"What are this month's sales, against the same days last month?",
		lambda k: {"value": k["value"], "previous": k["previous"]},
		lambda: {
			"value": _sales(c, r.month_start, r.as_of),
			"previous": _sales(c, r.last_start, same_days_end),
		},
	)

	def recv_truth():
		f = _receivable_figures(c, cur, r.as_of)[0]
		return {"value": f["outstanding"], "overdue": f["overdue"]}

	card_case(
		"receivables",
		"What do customers owe us, and how much is overdue?",
		lambda k: {"value": k["value"], "overdue": k["overdue"]},
		recv_truth,
	)
	card_case(
		"payables_7d",
		"What do we have to pay suppliers within 7 days, past due bills included?",
		lambda k: k["value"],
		lambda: _amount(
			"""select sum(outstanding_amount) from `tabPurchase Invoice`
			where docstatus = 1 and outstanding_amount > 0 and company = %(company)s and currency = %(cur)s
			and due_date <= %(end)s""",
			company=c,
			cur=cur,
			end=add_days(r.as_of, 7),
		),
	)

	def cash_truth():
		accounts = _cash_accounts(c)
		if not accounts:
			return None
		return {
			"value": _ledger_balance(c, accounts, r.as_of),
			"previous": _ledger_balance(c, accounts, add_days(r.as_of, -30)),
		}

	card_case(
		"cash_bank",
		"What is our cash and bank balance, against 30 days ago?",
		lambda k: {"value": k["value"], "previous": k["previous"]},
		cash_truth,
	)
	card_case(
		"stock_below_reorder",
		"How many stock lines need reordering?",
		lambda k: k["value"],
		lambda: _lines_to_reorder(c),
	)
	cases[-1].exact = True

	def months_truth():
		totals = _month_totals(c, r.first_of_year, _month_end(r.as_of))
		return [
			round(totals.get(f"{d.year}-{d.month:02d}", 0.0), 2)
			for d in (get_first_day(add_months(r.as_of, -b)) for b in range(11, -1, -1))
		]

	def chart_case(key, question, ask, truth):
		def read():
			chart = r.chart(key)
			return None if chart is None else ask(chart)

		cases.append(Case(f"dashboard.chart.{key}", "dashboard", question, "business_dashboard", read, truth))

	chart_case(
		"sales_by_month",
		"What were our sales in each of the last 12 months?",
		lambda ch: ch["series"][0]["values"],
		months_truth,
	)

	def ageing_truth():
		f = _receivable_figures(c, cur, r.as_of)[0]
		return None if f["outstanding"] <= 0 else [round(max(f[k], 0), 2) for k in AGEING]

	chart_case(
		"receivables_ageing",
		"How old is what customers owe us?",
		lambda ch: ch["series"][0]["values"],
		ageing_truth,
	)

	def top_ask(ch):
		return dict(zip(ch["labels"], ch["series"][0]["values"], strict=True))

	def month_everyone():
		rows = frappe.db.sql(
			"""select coalesce(nullif(customer_name, ''), customer), sum(base_net_total)
			from `tabSales Invoice`
			where docstatus = 1 and company = %(company)s and posting_date between %(start)s and %(end)s
			group by customer, customer_name""",
			{"company": c, "start": r.month_start, "end": r.as_of},
		)
		return {k: flt(v) for k, v in rows if flt(v) > 0}

	def top_truth():
		return _top_by(month_everyone()) or None

	chart_case("top_customers_mtd", "Who are our top customers this month?", top_ask, top_truth)
	cases[-1].compare = lambda got, expected: (
		got is None and expected is None
		if expected is None or got is None
		else _top_matcher(month_everyone)(got, expected)
	)
	return cases


# ------------------------------------------------------------------ why did it change


def _span_days(start, end):
	return (end - start).days + 1


def _sql_groups(doctype, company, start, end, date_field, key, child=None, amount="base_net_total"):
	"""{key: amount} of submitted documents between two dates, by plain SQL: the parent's `key`
	column, or a child table's (`child` is its DocType, joined on parent), summing `amount`."""
	table = f"`tab{doctype}`"
	if child:
		sql = f"""select c.`{key}`, sum(c.`{amount}`) from {table} p join `tab{child}` c on c.parent = p.name
			where p.docstatus = 1 and p.company = %(company)s and p.`{date_field}` between %(start)s and %(end)s
			group by c.`{key}`"""
	else:
		sql = f"""select `{key}`, sum(`{amount}`) from {table}
			where docstatus = 1 and company = %(company)s and `{date_field}` between %(start)s and %(end)s
			group by `{key}`"""
	rows = frappe.db.sql(sql, {"company": company, "start": start, "end": end})
	return {(k or ""): flt(v) for k, v in rows}


def _sql_totals(doctype, company, start, end, date_field):
	"""(total, documents that are not returns) of the period; returns subtract from the total."""
	total = _amount(
		f"""select sum(base_net_total) from `tab{doctype}`
		where docstatus = 1 and company = %(company)s and `{date_field}` between %(start)s and %(end)s""",
		company=company,
		start=start,
		end=end,
	)
	count = _value(
		f"""select count(*) from `tab{doctype}`
		where docstatus = 1 and company = %(company)s and is_return = 0
		and `{date_field}` between %(start)s and %(end)s""",
		company=company,
		start=start,
		end=end,
	)
	return total, int(count or 0)


def _compare_case(r, id, question, doctype, by, current, previous=None, child=None, limit=5):
	"""A compare_periods answer against SQL over the base tables: both totals and counts, the change,
	every listed driver's own figures, and that the lists are the biggest movers (names tied at a
	cut-off may come in either order)."""
	c = r.company
	date_field = "posting_date" if doctype.endswith("Invoice") else "transaction_date"
	start, end = current
	if previous is None:
		previous = (add_days(start, -_span_days(start, end)), add_days(start, -1))
	args = {
		"doctype": doctype,
		"by": by,
		"company": c,
		"limit": limit,
		"current": {"from": str(start), "to": str(end)},
		"previous": {"from": str(previous[0]), "to": str(previous[1])},
	}

	def ask():
		return _tool("compare_periods", args)

	def truth():
		now_total, now_count = _sql_totals(doctype, c, start, end, date_field)
		then_total, then_count = _sql_totals(doctype, c, previous[0], previous[1], date_field)
		child_args = {"child": child, "amount": "base_net_amount"} if child else {}
		return {
			"now": [now_total, now_count],
			"then": [then_total, then_count],
			"now_by": _sql_groups(doctype, c, start, end, date_field, by, **child_args),
			"then_by": _sql_groups(doctype, c, previous[0], previous[1], date_field, by, **child_args),
		}

	def compare(got, exp):
		now_by, then_by = exp["now_by"], exp["then_by"]
		lines = {k: got[k] for k in ("drivers_up", "drivers_down", "new", "lost")}
		change = exp["now"][0] - exp["then"][0]
		ok = (
			same(got["current"]["total"], exp["now"][0])
			and same(got["current"]["count"], exp["now"][1], True)
			and same(got["previous"]["total"], exp["then"][0])
			and same(got["previous"]["count"], exp["then"][1], True)
			and (got["current"]["from"], got["current"]["to"]) == (str(start), str(end))
			and (got["previous"]["from"], got["previous"]["to"]) == (str(previous[0]), str(previous[1]))
			and same(got["change"], change)
			and got["by"] == by
			and got["change_pct"]
			== (None if abs(exp["then"][0]) < 0.005 else round(change / abs(exp["then"][0]) * 100, 2))
		)
		explained = 0.0
		for name, items in lines.items():
			for item in items:
				key = item["key"] or ""
				cur, prev = now_by.get(key, 0.0), then_by.get(key, 0.0)
				ok = ok and same([item["current"], item["previous"], item["change"]], [cur, prev, cur - prev])
				ok = ok and (name != "new" or (key in now_by and key not in then_by))
				ok = ok and (name != "lost" or (key in then_by and key not in now_by))
				ok = ok and (name != "drivers_up" or (key in now_by and key in then_by and cur > prev))
				ok = ok and (name != "drivers_down" or (key in now_by and key in then_by and cur < prev))
				share = None if abs(change) < 0.005 else round((cur - prev) / change, 4)
				ok = ok and item["share_of_change"] == share
				explained += cur - prev
		both = {k: now_by[k] - then_by[k] for k in now_by if k in then_by}
		pools = {
			"drivers_up": sorted((v for v in both.values() if v > 0), reverse=True),
			"drivers_down": sorted(v for v in both.values() if v < 0),
			"new": sorted((v for k, v in now_by.items() if k not in then_by), reverse=True),
			"lost": sorted((v for k, v in then_by.items() if k not in now_by), reverse=True),
		}
		for name, items in lines.items():
			amounts = [
				i["change"] if name.startswith("drivers") else (i["current"] or i["previous"]) for i in items
			]
			ok = ok and same(amounts, pools[name][:limit])
		return ok and same(got["other_change"], change - explained)

	def shown(got):
		if not isinstance(got, dict):
			return got
		return {
			"current": got["current"],
			"previous": got["previous"],
			"change": got["change"],
			"drivers_up": [(i["key"], i["change"]) for i in got["drivers_up"]],
			"drivers_down": [(i["key"], i["change"]) for i in got["drivers_down"]],
			"new": [(i["key"], i["current"]) for i in got["new"]],
			"lost": [(i["key"], i["previous"]) for i in got["lost"]],
			"other_change": got["other_change"],
		}

	case = Case(id, "compare", question, "compare_periods", lambda: shown(ask()), truth)
	case.compare = lambda got, exp: compare(ask(), exp)
	return case


def _top_party(party_type, company):
	rows = frappe.db.sql(
		"""select party from `tabGL Entry` where party_type = %(t)s and company = %(c)s and is_cancelled = 0
		group by party order by count(*) desc limit 1""",
		{"t": party_type, "c": company},
	)
	return rows[0][0] if rows else None


def _ledger_figures(party_type, party, company, start, end):
	"""Opening, debits, credits and closing of a party's ledger by plain sums over the GL Entry table."""
	opening = _amount(
		"""select sum(debit - credit) from `tabGL Entry` where party_type = %(t)s and party = %(p)s
		and company = %(c)s and is_cancelled = 0 and posting_date < %(s)s""",
		t=party_type,
		p=party,
		c=company,
		s=start,
	)
	debit, credit = frappe.db.sql(
		"""select coalesce(sum(debit), 0), coalesce(sum(credit), 0) from `tabGL Entry`
		where party_type = %(t)s and party = %(p)s and company = %(c)s and is_cancelled = 0
		and posting_date between %(s)s and %(e)s""",
		{"t": party_type, "p": party, "c": company, "s": start, "e": end},
	)[0]
	return {
		"opening": opening,
		"debit": flt(debit),
		"credit": flt(credit),
		"closing": opening + flt(debit) - flt(credit),
	}


def _with_running(figures):
	return {**figures, "last_row_balance": figures["closing"], "running_balance_steps_ok": True}


def _statement_case(r, party_type):
	"""The statement's opening, debits, credits and closing equal the ledger's for the party."""
	from frappe_mcp import report_pdf

	party = _top_party(party_type, r.company)
	start = report_pdf._year_start(r.as_of, r.company)

	def ask():
		spec = report_pdf.resolve(
			kind="statement",
			party_type=party_type,
			party=party,
			company=r.company,
			from_date=str(start),
			to_date=str(r.as_of),
		)
		data = report_pdf.build_data(spec)
		figures = data["figures"]
		# the running balance: each entry row is the row before it plus its debit minus its credit
		balance, steps_ok, last = figures["opening"], True, figures["opening"]
		for row in data["rows"]:
			if row["kind"] != "row":
				continue
			debit, credit, shown = (row["cells"][i]["raw"] for i in (3, 4, 5))
			balance += flt(debit) - flt(credit)
			steps_ok = steps_ok and abs(balance - flt(shown)) <= AMOUNT_TOLERANCE
			last = flt(shown)
		return {
			**{k: figures[k] for k in ("opening", "debit", "credit", "closing")},
			"last_row_balance": last,
			"running_balance_steps_ok": steps_ok,
		}

	return Case(
		f"statement.{party_type.lower()}",
		"report files",
		f"Does the {party_type.lower()} statement ({party}) match the General Ledger?",
		"report_pdf",
		ask,
		lambda: _with_running(_ledger_figures(party_type, party, r.company, start, r.as_of)),
	)


def _has_open(doctype, company, as_of):
	return bool(
		frappe.db.exists(
			doctype,
			{
				"company": company,
				"docstatus": 1,
				"outstanding_amount": [">", 0],
				"posting_date": ["<=", as_of],
			},
		)
	)


def _outstanding_case(r, kind):
	"""Receivables / payables totals equal the Accounts Receivable / Payable report's."""
	from frappe_mcp import report_pdf

	customers = kind == "receivables"

	def report_total():
		spec = frappe._dict(
			company=r.company,
			to_date=r.as_of,
			party_type="Customer" if customers else "Supplier",
			party=None,
		)
		rows = report_pdf._ageing_rows(spec)
		return {
			"outstanding": sum(flt(x.get("outstanding")) for x in rows),
			**report_pdf._buckets(rows),
		}

	def ask():
		spec = report_pdf.resolve(kind=kind, company=r.company, to_date=str(r.as_of))
		f = report_pdf.build_data(spec)["figures"]
		return {k: f[k] for k in ("outstanding", "not_due", "1_30", "31_60", "61_90", "over_90")}

	return Case(
		f"{kind}.file_totals",
		"report files",
		f"Do the {kind} file's totals match the ageing report?",
		"report_pdf",
		ask,
		report_total,
	)


def _report_file_cases(r):
	from frappe_mcp import report_pdf

	if not frappe.db.exists("Report", "General Ledger"):
		return []
	cases = []
	for party_type in ("Customer", "Supplier"):
		if _top_party(party_type, r.company):
			cases.append(_statement_case(r, party_type))
	# a company with nothing open has no file to check (the tool says "nothing outstanding")
	open_sales = _has_open("Sales Invoice", r.company, r.as_of)
	if open_sales:
		cases.append(_outstanding_case(r, "receivables"))
	if _has_open("Purchase Invoice", r.company, r.as_of):
		cases.append(_outstanding_case(r, "payables"))

	def invoices_ask():
		spec = report_pdf.resolve(kind="receivables", company=r.company, to_date=str(r.as_of))
		return report_pdf.build_data(spec)["figures"]["invoices"]

	if not open_sales:
		return cases
	cases.append(
		Case(
			"receivables.file_vs_summary",
			"report files",
			"Do the open invoices in the receivables file match receivables_summary?",
			"receivables_summary",
			invoices_ask,
			lambda: flt(r.receivable_totals().get("outstanding")),
		)
	)
	return cases


def _compare_cases(r):
	"""Months are taken from the latest day the company has documents on or before as_of, so a site
	whose last invoice is weeks old is still compared over periods that hold data."""

	def months(doctype):
		date_field = "posting_date" if doctype.endswith("Invoice") else "transaction_date"
		latest = _value(
			f"""select max(`{date_field}`) from `tab{doctype}`
			where docstatus = 1 and company = %(company)s and `{date_field}` <= %(as_of)s""",
			company=r.company,
			as_of=r.as_of,
		)
		anchor = getdate(latest) if latest else r.as_of
		first = get_first_day(anchor)
		before_end = add_days(first, -1)
		before_start = get_first_day(before_end)
		prior_end = add_days(before_start, -1)
		return (first, anchor), (before_start, before_end), (get_first_day(prior_end), prior_end)

	this_month, last_month, past_month = months("Sales Invoice")
	buy_month = months("Purchase Invoice")[0]
	return [
		_compare_case(
			r,
			"compare.sales.by_customer",
			"Why did sales change this month compared with the same number of days before, by customer?",
			"Sales Invoice",
			"customer",
			this_month,
		),
		_compare_case(
			r,
			"compare.sales.last_month_by_customer",
			"Why did sales change last month compared with the month before, by customer?",
			"Sales Invoice",
			"customer",
			last_month,
			past_month,
		),
		_compare_case(
			r,
			"compare.sales.by_item_group",
			"Why did sales change last month compared with the month before, by item group?",
			"Sales Invoice",
			"item_group",
			last_month,
			past_month,
			child="Sales Invoice Item",
		),
		_compare_case(
			r,
			"compare.sales.by_territory",
			"Why did sales change this month compared with the same number of days before, by territory?",
			"Sales Invoice",
			"territory",
			this_month,
		),
		_compare_case(
			r,
			"compare.purchases.by_supplier",
			"Why did purchases change this month compared with the same number of days before, by supplier?",
			"Purchase Invoice",
			"supplier",
			buy_month,
		),
	]


def _cash_flow_cases(r):
	c, cases = r.company, []

	def month(i):
		return r.cash_flow()["months"][i]

	def sums(first, last):
		accounts = _cash_accounts(c)
		if not accounts:
			return None
		row = frappe.db.sql(
			"""select sum(debit), sum(credit) from `tabGL Entry`
			where is_cancelled = 0 and company = %(company)s and account in %(accounts)s
			and posting_date between %(first)s and %(last)s""",
			{"company": c, "accounts": accounts, "first": first, "last": last},
		)[0]
		return flt(row[0]), flt(row[1])

	for i in range(6):
		label = f"cash_flow.month.{i + 1}"

		def ask(i=i):
			m = month(i)
			return {
				"opening": m["opening"],
				"in": m["in"],
				"out": m["out"],
				"net": m["net"],
				"closing": m["closing"],
			}

		def truth(i=i):
			m = month(i)
			accounts = _cash_accounts(c)
			if not accounts:
				return None
			debit, credit = sums(m["from"], m["to"])
			return {
				"opening": _ledger_balance(c, accounts, add_days(getdate(m["from"]), -1)),
				"in": debit,
				"out": credit,
				"net": debit - credit,
				"closing": _ledger_balance(c, accounts, m["to"]),
			}

		cases.append(
			Case(
				label,
				"cash_flow",
				f"What came into and went out of the bank and cash accounts in {month(i)['label']}, and what was the balance at the end?",
				"cash_flow",
				ask,
				truth,
			)
		)

	cases.append(
		Case(
			"cash_flow.in_minus_out_is_net",
			"cash_flow",
			"Is money in less money out equal to the net change in every month?",
			"cash_flow",
			lambda: [round(m["in"] - m["out"], 2) for m in r.cash_flow()["months"]],
			lambda: [m["net"] for m in r.cash_flow()["months"]],
		)
	)
	cases.append(
		Case(
			"cash_flow.chart_adds_up",
			"cash_flow",
			"Does the waterfall chart go from the opening balance to the closing balance?",
			"cash_flow",
			lambda: round(
				r.cash_flow()["chart"]["start"] + sum(r.cash_flow()["chart"]["series"][0]["values"]), 2
			),
			lambda: r.cash_flow()["chart"]["end"],
		)
	)
	return cases


def _department_cases(r):
	c, cases = r.company, []
	week_ago = add_days(r.as_of, -7)
	last_days = calendar.monthrange(r.last_start.year, r.last_start.month)[1]
	same_end = add_days(r.last_start, min(r.as_of.day, last_days) - 1)

	def case(dept, key, question, ask, truth, exact=False):
		def read():
			card = r.department_card(dept, key)
			return None if card is None else ask(card)

		def expected():
			return None if r.department_card(dept, key) is None else truth()

		cases.append(
			Case(f"{dept}.card.{key}", "department", question, "business_dashboard", read, expected, exact)
		)

	def total(table, field, where, **params):
		return _amount(
			f"select sum({field}) from `tab{table}` where docstatus = 1 and company = %(company)s {where}",
			company=c,
			**params,
		)

	def count(table, where, docstatus="docstatus = 1 and", **params):
		return int(
			_value(
				f"select count(*) from `tab{table}` where {docstatus} company = %(company)s {where}",
				company=c,
				**params,
			)
			or 0
		)

	mtd = "and {d} between %(start)s and %(end)s"

	def pair(table, field, date):
		def truth():
			where = mtd.format(d=date)
			return {
				"value": total(table, field, where, start=r.month_start, end=r.as_of),
				"previous": total(table, field, where, start=r.last_start, end=same_end),
			}

		return truth

	case(
		"sales",
		"orders_mtd",
		"What are this month's orders, against the same days last month?",
		lambda k: {"value": k["value"], "previous": k["previous"]},
		pair("Sales Order", "base_net_total", "transaction_date"),
	)
	case(
		"sales",
		"quotations_open",
		"What is the value of open quotations?",
		lambda k: {"value": k["value"], "count": k["count"]},
		lambda: {
			"value": total(
				"Quotation", "base_net_total", "and status in ('Open', 'Replied', 'Partially Ordered')"
			),
			"count": count("Quotation", "and status in ('Open', 'Replied', 'Partially Ordered')"),
		},
	)
	case(
		"sales",
		"orders_to_deliver",
		"How many sales orders are still to deliver?",
		lambda k: {"value": k["value"], "amount": k["amount"]},
		lambda: {
			"value": count(
				"Sales Order", "and status in ('To Deliver and Bill', 'To Deliver') and per_delivered < 100"
			),
			"amount": total(
				"Sales Order",
				"base_net_total",
				"and status in ('To Deliver and Bill', 'To Deliver') and per_delivered < 100",
			),
		},
		exact=False,
	)

	def avg_truth():
		def avg(start, end):
			n = count(
				"Sales Invoice",
				"and is_return = 0 and posting_date between %(start)s and %(end)s",
				start=start,
				end=end,
			)
			t = total(
				"Sales Invoice",
				"base_net_total",
				"and is_return = 0 and posting_date between %(start)s and %(end)s",
				start=start,
				end=end,
			)
			return t / n if n else 0

		return {"value": avg(r.month_start, r.as_of), "previous": avg(r.last_start, same_end)}

	case(
		"sales",
		"avg_invoice_mtd",
		"What is the average invoice this month, against the same days last month?",
		lambda k: {"value": k["value"], "previous": k["previous"]},
		avg_truth,
	)

	case(
		"buying",
		"purchases_mtd",
		"What are this month's purchases, against the same days last month?",
		lambda k: {"value": k["value"], "previous": k["previous"]},
		pair("Purchase Invoice", "base_net_total", "posting_date"),
	)
	case(
		"buying",
		"open_pos",
		"What is the value of open purchase orders?",
		lambda k: {"value": k["value"], "count": k["count"]},
		lambda: {
			"value": total(
				"Purchase Order",
				"base_net_total",
				"and status in ('To Receive and Bill', 'To Receive', 'To Bill')",
			),
			"count": count(
				"Purchase Order", "and status in ('To Receive and Bill', 'To Receive', 'To Bill')"
			),
		},
	)
	case(
		"buying",
		"pos_late",
		"How many purchase orders are late?",
		lambda k: k["value"],
		lambda: count(
			"Purchase Order",
			"and status in ('To Receive and Bill', 'To Receive') and schedule_date < %(today)s and per_received < 100",
			today=r.as_of,
		),
	)

	def sle(where, **params):
		return _amount(
			f"""select sum(stock_value_difference) from `tabStock Ledger Entry`
			where is_cancelled = 0 and company = %(company)s {where}""",
			company=c,
			**params,
		)

	def bins():
		return _amount(
			"""select sum(b.stock_value) from `tabBin` b join `tabWarehouse` w on w.name = b.warehouse
			where w.company = %(company)s""",
			company=c,
		)

	case(
		"stock",
		"stock_value",
		"What is the stock worth, against 30 days ago?",
		lambda k: {"value": k["value"], "previous": k["previous"]},
		lambda: {
			"value": sle("and posting_date <= %(on)s", on=r.as_of),
			"previous": sle("and posting_date <= %(on)s", on=add_days(r.as_of, -30)),
		},
	)
	case(
		"stock",
		"stock_value",
		"Does the stock value agree with the Bin balances the Stock Balance report is built on?",
		lambda k: k["value"],
		# a Bin holds the balance after every posting, also those dated after today; the card is as of today
		lambda: round(bins() - sle("and posting_date > %(on)s", on=r.as_of), 2),
	)
	cases[-1].id = "stock.card.stock_value_vs_bins"
	case(
		"stock",
		"stock_received_mtd",
		"How much stock value came in this month?",
		lambda k: {"value": k["value"], "previous": k["previous"]},
		lambda: {
			"value": sle(
				"and stock_value_difference > 0 and posting_date between %(start)s and %(end)s",
				start=r.month_start,
				end=r.as_of,
			),
			"previous": sle(
				"and stock_value_difference > 0 and posting_date between %(start)s and %(end)s",
				start=r.last_start,
				end=same_end,
			),
		},
	)
	case(
		"stock",
		"stock_issued_mtd",
		"How much stock value went out this month?",
		lambda k: {"value": k["value"], "previous": k["previous"]},
		lambda: {
			"value": -sle(
				"and stock_value_difference < 0 and posting_date between %(start)s and %(end)s",
				start=r.month_start,
				end=r.as_of,
			),
			"previous": -sle(
				"and stock_value_difference < 0 and posting_date between %(start)s and %(end)s",
				start=r.last_start,
				end=same_end,
			),
		},
	)

	def slow():
		row = frappe.db.sql(
			"""select count(*), coalesce(sum(t.val), 0) from (
				select item_code, sum(actual_qty) qty, sum(stock_value_difference) val
				from `tabStock Ledger Entry` where is_cancelled = 0 and company = %(company)s and posting_date <= %(on)s
				group by item_code having sum(actual_qty) > 0) t
			where not exists (
				select 1 from `tabStock Ledger Entry` o where o.item_code = t.item_code and o.is_cancelled = 0
				and o.company = %(company)s and o.actual_qty < 0 and o.posting_date between %(since)s and %(on)s)""",
			{"company": c, "on": r.as_of, "since": add_days(r.as_of, -90)},
		)[0]
		return {"value": int(row[0]), "amount": flt(row[1])}

	case(
		"stock",
		"slow_movers",
		"How many items in stock have had no issue in 90 days?",
		lambda k: {"value": k["value"], "amount": k["amount"]},
		slow,
	)

	case(
		"hr",
		"active_employees",
		"How many employees are active?",
		lambda k: k["value"],
		lambda: count("Employee", "and status = 'Active'", docstatus="1 = 1 and"),
	)
	case(
		"hr",
		"present_today",
		"How many are present today?",
		lambda k: k["value"],
		lambda: count(
			"Attendance",
			"and attendance_date = %(on)s and status in ('Present', 'Work From Home')",
			on=r.as_of,
		),
	)
	case(
		"hr",
		"joiners_mtd",
		"How many joined this month?",
		lambda k: {"value": k["value"], "previous": k["previous"]},
		lambda: {
			"value": count(
				"Employee",
				"and date_of_joining between %(start)s and %(end)s",
				docstatus="1 = 1 and",
				start=r.month_start,
				end=r.as_of,
			),
			"previous": count(
				"Employee",
				"and date_of_joining between %(start)s and %(end)s",
				docstatus="1 = 1 and",
				start=r.last_start,
				end=same_end,
			),
		},
	)

	def open_opps():
		rows = frappe.db.sql(
			"""select sum(opportunity_amount * coalesce(nullif(conversion_rate, 0), 1)),
			sum(opportunity_amount * coalesce(nullif(conversion_rate, 0), 1) * probability / 100), count(*)
			from `tabOpportunity` where company = %(company)s and status in ('Open', 'Quotation', 'Replied')""",
			{"company": c},
		)[0]
		return {"value": flt(rows[0]), "weighted": flt(rows[1]), "count": int(rows[2])}

	case(
		"crm",
		"open_opportunities",
		"What are the open opportunities worth, and weighted by probability?",
		lambda k: {"value": k["value"], "weighted": k["weighted"], "count": k["count"]},
		open_opps,
	)
	case(
		"crm",
		"new_leads_mtd",
		"How many new leads this month?",
		lambda k: {"value": k["value"], "previous": k["previous"]},
		lambda: {
			"value": count(
				"Lead",
				"and date(creation) between %(start)s and %(end)s",
				docstatus="1 = 1 and",
				start=r.month_start,
				end=r.as_of,
			),
			"previous": count(
				"Lead",
				"and date(creation) between %(start)s and %(end)s",
				docstatus="1 = 1 and",
				start=r.last_start,
				end=same_end,
			),
		},
	)

	case(
		"support",
		"open_tickets",
		"How many tickets are open?",
		lambda k: k["value"],
		lambda: count("Issue", "and status not in ('Resolved', 'Closed')", docstatus="1 = 1 and"),
	)
	case(
		"support",
		"past_sla",
		"How many open tickets are past their SLA?",
		lambda k: k["value"],
		lambda: count(
			"Issue",
			"and status not in ('Resolved', 'Closed') and agreement_status = 'Failed'",
			docstatus="1 = 1 and",
		),
	)
	case(
		"support",
		"opened_7d",
		"How many tickets were opened in the last 7 days, against the 7 before?",
		lambda k: {"value": k["value"], "previous": k["previous"]},
		lambda: {
			"value": count(
				"Issue",
				"and opening_date between %(start)s and %(end)s",
				docstatus="1 = 1 and",
				start=add_days(r.as_of, -6),
				end=r.as_of,
			),
			"previous": count(
				"Issue",
				"and opening_date between %(start)s and %(end)s",
				docstatus="1 = 1 and",
				start=add_days(r.as_of, -13),
				end=week_ago,
			),
		},
	)

	def chart_case(dept, key, question, ask, truth):
		def read():
			chart = r.department_chart(dept, key)
			return None if chart is None else ask(chart)

		def expected():
			return None if r.department_chart(dept, key) is None else truth()

		cases.append(
			Case(f"{dept}.chart.{key}", "department", question, "business_dashboard", read, expected)
		)

	def orders_months():
		rows = frappe.db.sql(
			"""select concat(year(transaction_date), '-', lpad(month(transaction_date), 2, '0')), sum(base_net_total)
			from `tabSales Order` where docstatus = 1 and company = %(company)s and transaction_date between %(start)s and %(end)s
			group by 1""",
			{"company": c, "start": r.first_of_year, "end": r.as_of},
		)
		totals = {k: flt(v) for k, v in rows}
		return [
			round(totals.get(f"{d.year}-{d.month:02d}", 0.0), 2)
			for d in (get_first_day(add_months(r.as_of, -b)) for b in range(11, -1, -1))
		]

	chart_case(
		"sales",
		"orders_by_month",
		"What were the orders in each of the last 12 months?",
		lambda ch: ch["series"][0]["values"],
		orders_months,
	)

	def warehouses():
		rows = frappe.db.sql(
			"""select warehouse, sum(stock_value_difference) v from `tabStock Ledger Entry`
			where is_cancelled = 0 and company = %(company)s and posting_date <= %(on)s group by warehouse having v > 0
			order by v desc limit 8""",
			{"company": c, "on": r.as_of},
		)
		return [round(flt(v), 2) for _w, v in rows]

	chart_case(
		"stock",
		"stock_by_warehouse",
		"Which warehouses hold the stock, by value?",
		lambda ch: ch["series"][0]["values"],
		warehouses,
	)
	chart_case(
		"hr",
		"headcount_by_department",
		"How many active employees are in each department?",
		lambda ch: sum(ch["series"][0]["values"]),
		lambda: count("Employee", "and status = 'Active'", docstatus="1 = 1 and"),
	)
	return cases


# ------------------------------------------------------------------ entry points


def _default_company():
	company = frappe.defaults.get_user_default("Company") or frappe.db.get_single_value(
		"Global Defaults", "default_company"
	)
	if not company:
		names = frappe.get_all("Company", pluck="name", limit=2)
		company = names[0] if len(names) == 1 else None
	if not company:
		frappe.throw(_("Pass company: the site has no default company"))
	return company


def _taxed_invoice(company):
	rows = frappe.db.sql(
		"""select p.name from `tabSales Invoice` p
		where p.company = %(company)s and p.docstatus = 1
			and exists (select 1 from `tabSales Taxes and Charges` t where t.parent = p.name)
		order by p.posting_date desc, p.creation desc limit 1""",
		{"company": company},
	)
	return rows[0][0] if rows else None


def _tax_truth(company):
	name = _taxed_invoice(company)
	if not name:
		return None
	rows = frappe.db.sql(
		"""select idx, tax_amount_after_discount_amount from `tabSales Taxes and Charges`
		where parenttype = 'Sales Invoice' and parent = %(name)s""",
		{"name": name},
	)
	return {str(idx): round(flt(amount), 2) for idx, amount in rows}


def _tax_ask(company):
	name = _taxed_invoice(company)
	if not name:
		return None
	result = _tool("explain_tax", {"voucher_type": "Sales Invoice", "voucher_no": name})
	return {str(t["row"]): round(flt(t["tax_amount_after_discount"]), 2) for t in result["tax_rows"]}


def _leave_case_key(company, as_of):
	"""An employee and leave type with an allocation covering the date, from the ledger table."""
	if not frappe.db.exists("DocType", "Leave Ledger Entry"):
		return None
	rows = frappe.db.sql(
		"""select employee, leave_type, from_date, `to_date` from `tabLeave Allocation`
		where company = %(company)s and docstatus = 1 and from_date <= %(d)s and `to_date` >= %(d)s
		order by modified desc limit 1""",
		{"company": company, "d": as_of},
		as_dict=True,
	)
	return rows[0] if rows else None


def _leave_truth(company, as_of):
	key = _leave_case_key(company, as_of)
	if not key:
		return None
	return round(
		flt(
			_value(
				"""select sum(leaves) from `tabLeave Ledger Entry`
				where employee = %(e)s and leave_type = %(t)s and docstatus = 1
					and from_date between %(f)s and %(to)s""",
				e=key.employee,
				t=key.leave_type,
				f=key.from_date,
				to=key.to_date,
			)
		),
		2,
	)


def _leave_ask(company, as_of):
	key = _leave_case_key(company, as_of)
	if not key:
		return None
	result = _tool(
		"explain_leave_balance", {"employee": key.employee, "leave_type": key.leave_type, "date": str(as_of)}
	)
	return round(flt(result["leave_types"][0]["balance"]), 2)


def _gp_invoice(company):
	"""The latest Update Stock invoice whose items are all stock items, so its cost is in the stock ledger."""
	rows = frappe.db.sql(
		"""select si.name from `tabSales Invoice` si
		where si.company = %(company)s and si.docstatus = 1 and si.is_return = 0 and si.update_stock = 1
			and not exists (select 1 from `tabSales Invoice Item` i join `tabItem` it on it.name = i.item_code
				where i.parent = si.name and (it.is_stock_item = 0 or ifnull(i.dn_detail, '') != ''))
			and not exists (select 1 from `tabPacked Item` p where p.parent = si.name)
		order by si.posting_date desc, si.creation desc limit 1""",
		{"company": company},
	)
	return rows[0][0] if rows else None


def _gp_truth(company):
	name = _gp_invoice(company)
	if not name:
		return None
	selling = _amount("select base_net_total from `tabSales Invoice` where name = %(n)s", n=name)
	cost = -_amount(
		"""select sum(stock_value_difference) from `tabStock Ledger Entry`
		where voucher_type = 'Sales Invoice' and voucher_no = %(n)s and is_cancelled = 0""",
		n=name,
	)
	return round(selling - cost, 2)


def _gp_ask(company):
	name = _gp_invoice(company)
	if not name:
		return None
	return round(flt(_tool("explain_gross_profit", {"sales_invoice": name})["gross_profit"]), 2)


def _bs_truth(company, as_of):
	"""Assets - (liabilities + equity + income - expense) = debits - credits on accounts with a root type."""
	if not frappe.db.exists("GL Entry", {"company": company}):
		return None
	return round(
		_amount(
			"""select sum(g.debit) - sum(g.credit) from `tabGL Entry` g join `tabAccount` a on a.name = g.account
			where g.company = %(c)s and g.is_cancelled = 0 and g.posting_date <= %(d)s and ifnull(a.root_type, '') != ''""",
			c=company,
			d=as_of,
		),
		2,
	)


def _bs_ask(company, as_of):
	if not frappe.db.exists("GL Entry", {"company": company}):
		return None
	return round(
		flt(_tool("explain_balance_sheet", {"company": company, "as_of": str(as_of)})["difference"]), 2
	)


def _why_cases(r):
	c = r.company
	return [
		Case(
			"sales.explain_tax",
			"sales",
			"Why is the tax on this invoice this amount?",
			"explain_tax",
			lambda: _tax_ask(c),
			lambda: _tax_truth(c),
		),
		Case(
			"sales.explain_gross_profit",
			"sales",
			"Why does this invoice show this gross profit?",
			"explain_gross_profit",
			lambda: _gp_ask(c),
			lambda: _gp_truth(c),
		),
		Case(
			"accounts.balance_sheet_difference",
			"accounts",
			"Why does the Balance Sheet not balance?",
			"explain_balance_sheet",
			lambda: _bs_ask(c, r.as_of),
			lambda: _bs_truth(c, r.as_of),
		),
		Case(
			"hr.explain_leave_balance",
			"hr",
			"Why is this employee's leave balance this number?",
			"explain_leave_balance",
			lambda: _leave_ask(c, r.as_of),
			lambda: _leave_truth(c, r.as_of),
		),
	]


def build_cases(company, as_of):
	r = _Run(company, as_of)
	return [
		*_sales_cases(r),
		*_receivable_cases(r),
		*_payable_cases(r),
		*_cash_cases(r),
		*_stock_cases(r),
		*_buying_cases(r),
		*_basis_cases(r),
		*_dashboard_cases(r),
		*_compare_cases(r),
		*_cash_flow_cases(r),
		*_department_cases(r),
		*_report_file_cases(r),
		*_why_cases(r),
	]


def run(company=None, as_of=None, verbose=False):
	"""Ask the tools the standard questions and check each answer against the books.

	Returns {site, company, as_of, passed, failed, cases: [{id, area, question, tool, got, expected, ok,
	note}]}. With verbose, each case is printed as it is checked."""
	company = company or _default_company()
	as_of = getdate(as_of or today())
	rows = []
	for case in build_cases(company, as_of):
		row = case.run()
		rows.append(row)
		if verbose:
			print(
				f"{'ok  ' if row['ok'] else 'FAIL'} {row['id']}: got {row['got']} expected {row['expected']}"
			)
	passed = sum(1 for row in rows if row["ok"])
	return {
		"site": frappe.local.site,
		"company": company,
		"as_of": str(as_of),
		"passed": passed,
		"failed": len(rows) - passed,
		"cases": rows,
	}


@frappe.whitelist(methods=["GET", "POST"])
def report(company=None, as_of=None):
	"""The accuracy check as a report, for System Managers."""
	frappe.only_for("System Manager")
	return run(company=company, as_of=as_of)
