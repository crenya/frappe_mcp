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


def _outstanding_rows(doctype, company, currency=None):
	"""(party, party_name, currency, outstanding, days past due on as_of is added by the caller)."""
	party = "customer" if doctype == "Sales Invoice" else "supplier"
	return frappe.db.sql(
		f"""select {party}, outstanding_amount, currency, coalesce(due_date, posting_date)
		from `tab{doctype}`
		where docstatus = 1 and outstanding_amount > 0 and company = %(company)s
		and (%(currency)s is null or currency = %(currency)s)""",
		{"company": company, "currency": currency},
	)


def _receivable_figures(company, currency, as_of):
	"""{outstanding, overdue, per ageing bucket, by_customer} by plain arithmetic over the invoices."""
	out = {"outstanding": 0.0, "overdue": 0.0, **dict.fromkeys(AGEING, 0.0)}
	by_customer = {}
	for customer, amount, _cur, due in _outstanding_rows("Sales Invoice", company, currency):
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
	]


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
		"What do we have to pay suppliers in the next 7 days?",
		lambda k: k["value"],
		lambda: _amount(
			"""select sum(outstanding_amount) from `tabPurchase Invoice`
			where docstatus = 1 and outstanding_amount > 0 and company = %(company)s and currency = %(cur)s
			and due_date between %(start)s and %(end)s""",
			company=c,
			cur=cur,
			start=r.as_of,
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
		"How many items are below their reorder level?",
		lambda k: k["value"],
		lambda: _below_reorder(c),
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
