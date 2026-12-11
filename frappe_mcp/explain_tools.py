"""Why an accounting number is what it is, traced in the site's own ledgers with the real figures.

explain_outstanding: "I received the payment, why is the invoice still outstanding?" The outstanding of
an invoice is the sum of its Payment Ledger Entry rows (the invoice +, each payment, journal entry and
credit note allocated to it -). A payment that was never linked to the invoice sits on its own row
against itself, so the invoice stays open: this tool lists those, draft payments, rounding residue and a
stored outstanding that no longer matches the ledger.

explain_stock_vs_gl: "why does Stock Balance not match Stock in Hand in the accounts?" With perpetual
inventory every stock movement posts its value to the warehouse's stock account. This tool compares the
stock ledger value with the account balance per stock account, then finds the vouchers whose stock and
accounting sides differ (manual journal entries on the stock account, entries with no accounting), and
stock reposts that are queued or failed.

Everything is read as the session user through frappe.get_list.
"""

import frappe
from frappe import _
from frappe.utils import add_days, flt, getdate, today

from frappe_mcp.dashboard_tools import _company_for
from frappe_mcp.guards import ToolError, check_doctype
from frappe_mcp.utils import jsonable, schema, sql_function
from frappe_mcp.valuation_tools import _n
from frappe_mcp.write_tools import READ_ANNOTATIONS

INVOICES = {
	"Sales Invoice": {"party_type": "Customer", "party": "customer", "account": "debit_to"},
	"Purchase Invoice": {"party_type": "Supplier", "party": "supplier", "account": "credit_to"},
}
MAX_ROWS = 200
# most recent days whose totals differ that are compared voucher by voucher
MAX_BAD_DAYS = 366
MAX_SHOWN = 10
# below this an outstanding is a rounding leftover, not a missing payment
RESIDUE = 1.0
# a stock account and the stock ledger closer than this agree
TOLERANCE = 0.5
OPEN_REPOSTS = ("Queued", "In Progress", "Failed")


def _url(path, **query):
	from urllib.parse import urlencode

	query = {k: v for k, v in query.items() if v not in (None, "")}
	return f"{path}?{urlencode(query)}" if query else path


# ------------------------------------------------------------------ outstanding


def _ledger_rows(voucher_type, voucher_no):
	return frappe.get_list(
		"Payment Ledger Entry",
		filters={"against_voucher_type": voucher_type, "against_voucher_no": voucher_no, "delinked": 0},
		fields=[
			"posting_date",
			"voucher_type",
			"voucher_no",
			"amount_in_account_currency",
			"account_currency",
		],
		order_by="posting_date asc, creation asc",
		limit_page_length=MAX_ROWS,
	)


def _unallocated(party_type, party, account, company):
	"""Credits of the party on this account that are not allocated to any invoice: a payment, journal entry or
	credit note whose ledger rows point at themselves and add up below zero."""
	rows = frappe.get_list(
		"Payment Ledger Entry",
		filters={
			"party_type": party_type,
			"party": party,
			"account": account,
			"company": company,
			"delinked": 0,
		},
		fields=[
			"against_voucher_type",
			"against_voucher_no",
			sql_function("sum", "amount_in_account_currency", "balance"),
			sql_function("min", "posting_date", "since"),
		],
		group_by="against_voucher_type, against_voucher_no",
		limit_page_length=0,  # one party's rows; a cap could hide its unlinked payments
	)
	credits = [r for r in rows if flt(r.balance) < -0.005]
	credits.sort(key=lambda r: flt(r.balance))
	return [
		{
			"voucher_type": r.against_voucher_type,
			"voucher_no": r.against_voucher_no,
			"unallocated": round(-flt(r.balance), 2),
			"since": str(r.since),
		}
		for r in credits
	]


def _draft_payments(voucher_no):
	try:
		return frappe.get_list(
			"Payment Entry",
			filters=[["Payment Entry Reference", "reference_name", "=", voucher_no], ["docstatus", "=", 0]],
			fields=["name", "paid_amount", "posting_date"],
			limit_page_length=MAX_SHOWN,
		)
	except frappe.PermissionError:
		frappe.clear_last_message()
		return []


def explain_outstanding(*, voucher_type, voucher_no):
	if voucher_type not in INVOICES:
		raise ToolError(_("voucher_type must be Sales Invoice or Purchase Invoice"))
	check_doctype(voucher_type)
	check_doctype("Payment Ledger Entry")
	if not frappe.db.exists(voucher_type, voucher_no):
		raise ToolError(_("{0} {1} not found").format(voucher_type, voucher_no))
	if not frappe.has_permission(voucher_type, "read", voucher_no):
		raise ToolError(_("No permission to read {0} {1}").format(voucher_type, voucher_no))
	spec = INVOICES[voucher_type]
	inv = frappe.db.get_value(
		voucher_type,
		voucher_no,
		[
			"docstatus",
			"company",
			"posting_date",
			"due_date",
			"status",
			"currency",
			"party_account_currency",
			"grand_total",
			"rounded_total",
			"disable_rounded_total",
			"outstanding_amount",
			"is_return",
			spec["party"],
			spec["account"],
		],
		as_dict=True,
	)
	party, account = inv.get(spec["party"]), inv.get(spec["account"])
	currency = inv.party_account_currency or inv.currency
	company_currency = frappe.get_cached_value("Company", inv.company, "default_currency")
	links = {
		"payment_reconciliation": _url(
			"/app/payment-reconciliation",
			company=inv.company,
			party_type=spec["party_type"],
			party=party,
			receivable_payable_account=account,
		),
		"payment_ledger": _url(
			"/app/query-report/Payment Ledger",
			company=inv.company,
			party_type=spec["party_type"],
			party=party,
		),
	}
	if inv.docstatus != 1:
		raise ToolError(
			_("{0} {1} is {2}: only a submitted invoice has an outstanding amount").format(
				voucher_type, voucher_no, _("a draft") if inv.docstatus == 0 else _("cancelled")
			)
		)

	rows = _ledger_rows(voucher_type, voucher_no)
	movements, total = [], 0.0
	for r in rows:
		amount = flt(r.amount_in_account_currency)
		total += amount
		movements.append(
			{
				"date": str(r.posting_date),
				"voucher_type": r.voucher_type,
				"voucher_no": r.voucher_no,
				"amount": round(amount, 2),
				"outstanding_after": round(total, 2),
			}
		)
	total = round(total, 2)
	stored = round(flt(inv.outstanding_amount), 2)

	steps = []
	billed = next((m for m in movements if m["voucher_no"] == voucher_no), None)
	steps.append(
		_("{0} {1} dated {2} for {3}: {4} {5}.").format(
			voucher_type,
			voucher_no,
			inv.posting_date,
			party,
			currency,
			_n(billed["amount"] if billed else inv.rounded_total or inv.grand_total),
		)
	)
	for m in movements:
		if m["voucher_no"] == voucher_no:
			continue
		steps.append(
			_("{0} {1} on {2}: {3}, outstanding {4}.").format(
				m["voucher_type"],
				m["voucher_no"],
				m["date"],
				("+" if m["amount"] > 0 else "-") + _n(abs(m["amount"])),
				_n(m["outstanding_after"]),
			)
		)
	if len(movements) <= 1:
		steps.append(_("No payment, journal entry or credit note is linked to this invoice."))
	steps.append(_("Outstanding by the payment ledger: {0} {1}.").format(currency, _n(total)))

	causes = []
	if abs(total - stored) > 0.005:
		causes.append(
			{
				"cause": "stored_outstanding_out_of_date",
				"detail": _(
					"The invoice shows {0} outstanding but its payment ledger adds up to {1}. The stored figure is "
					"out of date: a Repost Payment Ledger (or Repost Accounting Ledger) for this invoice brings it "
					"back in line."
				).format(_n(stored), _n(total)),
			}
		)
	if total > 0.005:
		credits = _unallocated(spec["party_type"], party, account, inv.company)
		if credits:
			sum_credits = round(sum(c["unallocated"] for c in credits), 2)
			causes.append(
				{
					"cause": "payment_not_linked",
					"detail": _(
						"{0} has {1} {2} paid or credited that is not linked to any invoice: {3}. A payment saved "
						"without this invoice in its references does not reduce it. Link them in Payment "
						"Reconciliation."
					).format(
						party,
						currency,
						_n(sum_credits),
						"; ".join(
							f"{c['voucher_type']} {c['voucher_no']} {_n(c['unallocated'])} ({c['since']})"
							for c in credits[:MAX_SHOWN]
						),
					),
					"vouchers": credits[:MAX_SHOWN],
					"link": links["payment_reconciliation"],
				}
			)
		drafts = _draft_payments(voucher_no)
		if drafts:
			causes.append(
				{
					"cause": "payment_in_draft",
					"detail": _("A payment for this invoice is still a draft (not submitted): {0}.").format(
						", ".join(f"{d.name} {_n(d.paid_amount)}" for d in drafts)
					),
					"vouchers": [d.name for d in drafts],
				}
			)
		if total < RESIDUE:
			causes.append(
				{
					"cause": "rounding_residue",
					"detail": _(
						"Only {0} is left: a rounding difference between the invoice and the payment. Write it off "
						"(a Journal Entry, or the payment's deductions with the write-off account)."
					).format(_n(total)),
				}
			)
		if currency != company_currency or inv.currency != company_currency:
			causes.append(
				{
					"cause": "foreign_currency",
					"detail": _(
						"The invoice is in {0}; amounts are compared in the party account's currency ({1}). A "
						"payment at a different exchange rate leaves a difference that goes to exchange gain or loss."
					).format(inv.currency, currency),
				}
			)
	elif total < -0.005:
		causes.append(
			{
				"cause": "overpaid",
				"detail": _(
					"More than the invoice was allocated to it: {0} is a credit on this invoice."
				).format(_n(-total)),
			}
		)
	if not causes and total > 0.005:
		causes.append(
			{
				"cause": "not_paid",
				"detail": _(
					"No payment or credit for this party is waiting to be linked: the amount is unpaid."
				),
			}
		)

	return jsonable(
		{
			"voucher_type": voucher_type,
			"voucher_no": voucher_no,
			"party_type": spec["party_type"],
			"party": party,
			"account": account,
			"currency": currency,
			"outstanding": total,
			"stored_outstanding": stored,
			"status": inv.status,
			"movements": movements,
			"steps": steps,
			"causes": causes,
			"check_in_erpnext": links,
			"rule": _(
				"An invoice's outstanding is the invoice amount minus what is linked to it in the payment ledger: "
				"payments, journal entries and credit notes that reference this invoice. Money received but not "
				"linked to it stays as an unallocated credit of the party."
			),
		}
	)


# ------------------------------------------------------------------ stock vs accounts


def _stock_accounts(company, warehouse):
	"""{stock account: [warehouses]} as ERPNext posts them: a warehouse without its own account uses its parent
	warehouse's, then the company's default inventory account. Only warehouses the user may read."""
	from erpnext.stock import get_warehouse_account_map

	filters = {"company": company, "is_group": 0}
	if warehouse:
		filters["name"] = warehouse
	readable = frappe.get_list("Warehouse", filters=filters, pluck="name", limit_page_length=0)
	mapped = get_warehouse_account_map(company)
	out = {}
	for name in readable:
		account = (mapped.get(name) or {}).get("account")
		if account:
			out.setdefault(account, []).append(name)
	return out


def _stock_value(company, warehouses, as_of):
	rows = frappe.get_list(
		"Stock Ledger Entry",
		filters={
			"company": company,
			"is_cancelled": 0,
			"warehouse": ["in", warehouses],
			"posting_date": ["<=", as_of],
		},
		fields=[sql_function("sum", "stock_value_difference", "value")],
	)
	return flt(rows[0].value) if rows else 0.0


def _gl_balance(company, account, as_of):
	rows = frappe.get_list(
		"GL Entry",
		filters={"company": company, "is_cancelled": 0, "account": account, "posting_date": ["<=", as_of]},
		fields=[sql_function("sum", "debit", "debit"), sql_function("sum", "credit", "credit")],
	)
	return flt(rows[0].debit) - flt(rows[0].credit) if rows else 0.0


def _voucher_differences(company, account, warehouses, start, end):
	"""Vouchers in [start, end] whose stock value and accounting on the stock account differ, biggest first.

	A voucher's stock and GL rows share one posting date, so the days whose totals differ are found first and
	only those days are compared voucher by voucher: on a large ledger nothing is cut off."""
	stock_filters = {"company": company, "is_cancelled": 0, "warehouse": ["in", warehouses]}
	gl_filters = {"company": company, "is_cancelled": 0, "account": account}

	def by_day(doctype, filters, fields):
		return frappe.get_list(
			doctype,
			filters={**filters, "posting_date": ["between", [start, end]]},
			fields=["posting_date", *fields],
			group_by="posting_date",
			limit_page_length=0,
		)

	days = {}
	if warehouses:
		for r in by_day(
			"Stock Ledger Entry", stock_filters, [sql_function("sum", "stock_value_difference", "value")]
		):
			days[r.posting_date] = days.get(r.posting_date, 0.0) - flt(r.value)
	for r in by_day(
		"GL Entry",
		gl_filters,
		[sql_function("sum", "debit", "debit"), sql_function("sum", "credit", "credit")],
	):
		days[r.posting_date] = days.get(r.posting_date, 0.0) + flt(r.debit) - flt(r.credit)
	bad = sorted((d for d, gap in days.items() if abs(gap) > TOLERANCE), reverse=True)
	truncated = len(bad) > MAX_BAD_DAYS
	bad = bad[:MAX_BAD_DAYS]

	stock, gl = [], []
	for i in range(0, len(bad), 50):
		chunk = {"posting_date": ["in", bad[i : i + 50]]}
		if warehouses:
			stock += frappe.get_list(
				"Stock Ledger Entry",
				filters={**stock_filters, **chunk},
				fields=["voucher_type", "voucher_no", sql_function("sum", "stock_value_difference", "value")],
				group_by="voucher_type, voucher_no",
				limit_page_length=0,
			)
		gl += frappe.get_list(
			"GL Entry",
			filters={**gl_filters, **chunk},
			fields=[
				"voucher_type",
				"voucher_no",
				sql_function("sum", "debit", "debit"),
				sql_function("sum", "credit", "credit"),
			],
			group_by="voucher_type, voucher_no",
			limit_page_length=0,
		)
	by = {}
	for r in stock:
		by.setdefault((r.voucher_type, r.voucher_no), [0.0, 0.0, False, False])
		by[(r.voucher_type, r.voucher_no)][0] += flt(r.value)
		by[(r.voucher_type, r.voucher_no)][2] = True
	for r in gl:
		by.setdefault((r.voucher_type, r.voucher_no), [0.0, 0.0, False, False])
		by[(r.voucher_type, r.voucher_no)][1] += flt(r.debit) - flt(r.credit)
		by[(r.voucher_type, r.voucher_no)][3] = True
	out = []
	for (vt, vn), (s, g, has_stock, has_gl) in by.items():
		if abs(s - g) <= TOLERANCE:
			continue
		if not has_stock:
			why = _(
				"posted to the stock account without moving any stock (for example a manual Journal Entry)"
			)
		elif not has_gl:
			why = _("moved stock but posted nothing to the stock account")
		else:
			why = _("the stock value and the accounting differ")
		out.append(
			{
				"voucher_type": vt,
				"voucher_no": vn,
				"stock_value": round(s, 2),
				"accounts": round(g, 2),
				"difference": round(g - s, 2),
				"why": why,
			}
		)
	out.sort(key=lambda r: -abs(r["difference"]))
	return out, truncated


def _open_reposts(company):
	try:
		return frappe.get_list(
			"Repost Item Valuation",
			filters={"company": company, "docstatus": 1, "status": ["in", OPEN_REPOSTS]},
			fields=["name", "status", "posting_date", "voucher_type", "voucher_no", "item_code", "warehouse"],
			order_by="posting_date asc",
			limit_page_length=50,
		)
	except frappe.PermissionError:
		frappe.clear_last_message()
		return None


def _orphan_stock_accounts(company, mapped, as_of, start):
	"""Stock-type accounts with a balance that no warehouse posts to, with the vouchers behind them."""
	try:
		names = frappe.get_list(
			"Account",
			filters={"company": company, "account_type": "Stock", "is_group": 0},
			pluck="name",
			limit_page_length=0,
		)
	except frappe.PermissionError:
		frappe.clear_last_message()
		return []
	out = []
	for account in names:
		if account in mapped:
			continue
		balance = round(_gl_balance(company, account, as_of), 2)
		if abs(balance) <= TOLERANCE:
			continue
		vouchers, _cut = _voucher_differences(company, account, [], start, as_of)
		out.append(
			{
				"account": account,
				"warehouses": [],
				"warehouse_count": 0,
				"stock_value": 0.0,
				"account_balance": balance,
				"difference": balance,
				"vouchers": vouchers[:MAX_SHOWN],
				"voucher_count": len(vouchers),
				"no_warehouse": True,
				"link": _url(
					"/app/query-report/General Ledger",
					company=company,
					account=account,
					from_date=str(start),
					to_date=str(as_of),
				),
			}
		)
	return out


def explain_stock_vs_gl(*, company=None, warehouse=None, as_of=None, days=90):
	for doctype in ("Stock Ledger Entry", "GL Entry", "Warehouse"):
		check_doctype(doctype)
	company = _company_for(company)
	as_of = getdate(as_of or today())
	days = max(1, min(int(days or 90), 730))
	start = add_days(as_of, -days + 1)
	currency = frappe.get_cached_value("Company", company, "default_currency")
	links = {
		"comparison_report": _url(
			"/app/query-report/Stock and Account Value Comparison", company=company, as_on_date=str(as_of)
		),
		"stock_balance": _url(
			"/app/query-report/Stock Balance", company=company, from_date=str(start), to_date=str(as_of)
		),
	}
	if not frappe.get_cached_value("Company", company, "enable_perpetual_inventory"):
		return jsonable(
			{
				"company": company,
				"perpetual_inventory": False,
				"steps": [
					_(
						"Perpetual inventory is off for {0}: stock movements post nothing to the accounts, so the "
						"stock account only changes through journal entries and will not match Stock Balance."
					).format(company)
				],
				"accounts": [],
				"check_in_erpnext": links,
			}
		)
	accounts = _stock_accounts(company, warehouse)
	if not accounts:
		raise ToolError(_("No warehouse of {0} has a stock account set").format(company))
	result, steps, reposts = [], [], _open_reposts(company)
	for account, warehouses in accounts.items():
		stock = round(_stock_value(company, warehouses, as_of), 2)
		books = round(_gl_balance(company, account, as_of), 2)
		diff = round(books - stock, 2)
		row = {
			"account": account,
			"warehouses": warehouses[:MAX_SHOWN],
			"warehouse_count": len(warehouses),
			"stock_value": stock,
			"account_balance": books,
			"difference": diff,
			"link": _url(
				"/app/query-report/General Ledger",
				company=company,
				account=account,
				from_date=str(start),
				to_date=str(as_of),
			),
		}
		steps.append(
			_("{0}: stock ledger value {1} {2}, account balance {1} {3}, difference {4}.").format(
				account, currency, _n(stock), _n(books), _n(diff)
			)
		)
		if abs(diff) > TOLERANCE:
			vouchers, cut = _voucher_differences(company, account, warehouses, start, as_of)
			explained = round(sum(v["difference"] for v in vouchers), 2)
			row["vouchers"] = vouchers[:MAX_SHOWN]
			row["voucher_count"] = len(vouchers)
			row["explained_in_window"] = explained
			if vouchers:
				steps.append(
					_("In the last {0} days, {1} voucher(s) explain {2} of it, the biggest: {3}.").format(
						days,
						len(vouchers),
						_n(explained),
						"; ".join(
							f"{v['voucher_type']} {v['voucher_no']} {_n(v['difference'])} ({v['why']})"
							for v in vouchers[:3]
						),
					)
				)
			rest = round(diff - explained, 2)
			if abs(rest) > TOLERANCE:
				steps.append(
					_(
						"{0} of the difference is older than {1} days: ask again with more days, or open the Stock "
						"and Account Value Comparison report."
					).format(_n(rest), days)
				)
			if cut:
				row["note"] = _("Too many vouchers in this period; only part was compared. Use fewer days.")
		result.append(row)

	if not warehouse:
		for row in _orphan_stock_accounts(company, set(accounts), as_of, start):
			result.append(row)
			steps.append(
				_(
					"{0} is a stock account with a balance of {1} {2}, but no warehouse posts to it: that amount sits "
					"in Stock in Hand in the accounts with no stock behind it (usually journal entries), the "
					"biggest: {3}."
				).format(
					row["account"],
					currency,
					_n(row["account_balance"]),
					"; ".join(
						f"{v['voucher_type']} {v['voucher_no']} {_n(v['difference'])}"
						for v in row["vouchers"][:3]
					)
					or _("none in the last {0} days").format(days),
				)
			)
	if reposts:
		failed = [r for r in reposts if r.status == "Failed"]
		steps.append(
			_(
				"{0} stock repost(s) are not finished ({1} failed), the oldest from {2}: until they finish, stock "
				"values and the accounts can disagree."
			).format(len(reposts), len(failed), reposts[0].posting_date)
		)
	if not any(abs(r["difference"]) > TOLERANCE for r in result):
		steps.append(_("Stock and accounts agree on {0}.").format(as_of))

	return jsonable(
		{
			"company": company,
			"as_of": str(as_of),
			"days_checked": days,
			"currency": currency,
			"perpetual_inventory": True,
			"accounts": result,
			"open_reposts": [dict(r) for r in reposts] if reposts else [],
			"steps": steps,
			"check_in_erpnext": links,
			"rule": _(
				"With perpetual inventory every stock movement posts its value to the warehouse's stock account, so "
				"the stock ledger value and the account balance should match. They drift apart through journal "
				"entries made by hand on the stock account, movements with no accounting, back-dated entries whose "
				"repost has not finished or failed, and stock reports run for a different date."
			),
		}
	)


EXPLAIN_TOOLS = {
	"explain_outstanding": {
		"func": explain_outstanding,
		"requires": ["Payment Ledger Entry"],
		"annotations": READ_ANNOTATIONS,
		"title": "Explain Outstanding",
		"description": (
			'Why a Sales or Purchase Invoice still shows an outstanding amount ("I received the payment, why is it '
			'still unpaid / overdue?", "why is the balance 0.01?", "why does it show paid?"), traced in the '
			"payment ledger: the invoice amount, every payment, journal entry and credit note linked to it with the "
			"running outstanding, then the causes found: a payment of the same party not linked to the invoice "
			"(fix in Payment Reconciliation), a payment still in draft, a rounding leftover, a foreign currency "
			"difference, a stored outstanding that is out of date, or simply unpaid. Answer with the steps as a short "
			"calculation in the user's language, the cause, and the check_in_erpnext link."
		),
		"inputSchema": schema(
			{
				"voucher_type": {"type": "string", "enum": list(INVOICES)},
				"voucher_no": {"type": "string", "description": "The invoice ID, e.g. ACC-SINV-2026-00042"},
			},
			required=["voucher_type", "voucher_no"],
		),
	},
	"explain_stock_vs_gl": {
		"func": explain_stock_vs_gl,
		"requires": ["Stock Ledger Entry", "GL Entry"],
		"annotations": READ_ANNOTATIONS,
		"title": "Explain Stock vs Accounts",
		"description": (
			"Why the stock value (Stock Balance report) does not match Stock in Hand / the stock account in the "
			"accounts (Balance Sheet, Trial Balance, General Ledger). Per stock account: the stock ledger value, the "
			"account balance and the difference on a date, then the vouchers of the last `days` that cause it (a "
			"journal entry made by hand on the stock account, a movement with no accounting, stock and accounting "
			"that differ), the part older than that, and stock reposts that are queued or failed; or that perpetual "
			"inventory is off. Answer with the figures, the vouchers to fix and the check_in_erpnext links."
		),
		"inputSchema": schema(
			{
				"company": {"type": "string", "description": "Default the user's company"},
				"warehouse": {"type": "string", "description": "Only this warehouse's stock account"},
				"as_of": {"type": "string", "description": "YYYY-MM-DD, default today"},
				"days": {
					"type": "integer",
					"minimum": 1,
					"maximum": 730,
					"description": "How far back to look for the vouchers that cause it, default 90",
				},
			}
		),
	},
}
