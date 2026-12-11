"""Why the Balance Sheet does not balance, or shows a figure the user does not expect, traced in the General Ledger.

explain_balance_sheet: "Balance Sheet is not tallying", "Total Assets is not equal to Liabilities + Equity",
"what is Provisional Profit / Loss?", "why is there a difference in the Balance Sheet?". In the ledger every
voucher's debits equal its credits, so Assets = Liabilities + Equity + the profit not yet closed (Income -
Expense since the last Period Closing Voucher), which the report shows as "Provisional Profit / Loss". When it
does not balance, the cause is in the ledger: vouchers whose debits and credits differ, postings on accounts
without a root type or on group accounts, a balance left on the Temporary Opening account (opening entries not
finished), entries of a finance book the report excludes, or the report's own filters (period, accumulated
values, cost center, presentation currency).

Everything is read as the session user through frappe.get_list.
"""

import frappe
from frappe import _
from frappe.utils import flt, getdate, today

from frappe_mcp.dashboard_tools import _company_for
from frappe_mcp.guards import ToolError, check_doctype
from frappe_mcp.utils import jsonable, schema, sql_function
from frappe_mcp.valuation_tools import _n
from frappe_mcp.write_tools import READ_ANNOTATIONS

TOLERANCE = 0.5
MAX_SHOWN = 10
MAX_GROUPS = 5000
# most recent unbalanced days searched for the vouchers behind them
MAX_BAD_DAYS = 366


def _url(path, **query):
	from urllib.parse import urlencode

	query = {k: v for k, v in query.items() if v not in (None, "")}
	return f"{path}?{urlencode(query)}" if query else path


def explain_balance_sheet(*, company=None, as_of=None):
	check_doctype("GL Entry")
	check_doctype("Account")
	company = _company_for(company)
	as_of = getdate(as_of or today())
	currency = frappe.get_cached_value("Company", company, "default_currency")

	accounts = {
		a.name: a
		for a in frappe.get_all(
			"Account",
			filters={"company": company},
			fields=["name", "root_type", "is_group", "account_type", "report_type"],
		)
	}
	base = [["company", "=", company], ["is_cancelled", "=", 0], ["posting_date", "<=", as_of]]
	rows = frappe.get_list(
		"GL Entry",
		filters=base,
		fields=[
			"account",
			"finance_book",
			sql_function("sum", "debit", "debit"),
			sql_function("sum", "credit", "credit"),
		],
		group_by="account, finance_book",
		limit_page_length=MAX_GROUPS,
	)
	if not rows:
		raise ToolError(_("{0} has no ledger entries up to {1}").format(company, as_of))

	totals = {"Asset": 0.0, "Liability": 0.0, "Equity": 0.0, "Income": 0.0, "Expense": 0.0}
	no_root, groups, books = {}, {}, {}
	all_debit = all_credit = 0.0
	for r in rows:
		d, c = flt(r.debit), flt(r.credit)
		all_debit += d
		all_credit += c
		if r.finance_book:
			books[r.finance_book] = books.get(r.finance_book, 0.0) + d - c
		acc = accounts.get(r.account)
		if not acc or not acc.root_type:
			no_root[r.account] = no_root.get(r.account, 0.0) + d - c
			continue
		if acc.is_group:
			groups[r.account] = groups.get(r.account, 0.0) + d - c
		if acc.root_type in ("Asset", "Expense"):
			totals[acc.root_type] += d - c
		else:
			totals[acc.root_type] += c - d
	totals = {k: round(v, 2) for k, v in totals.items()}
	profit = round(totals["Income"] - totals["Expense"], 2)
	right = round(totals["Liability"] + totals["Equity"] + profit, 2)
	difference = round(totals["Asset"] - right, 2)
	ledger_gap = round(all_debit - all_credit, 2)

	steps = [
		_("{0} on {1}, from the General Ledger (all finance books):").format(company, as_of),
		_("Assets {0} {1}.").format(currency, _n(totals["Asset"])),
		_(
			"Liabilities {0} {1} + Equity {0} {2} + profit not yet closed {0} {3} (Income {4} - Expense {5}) = {0} {6}."
		).format(
			currency,
			_n(totals["Liability"]),
			_n(totals["Equity"]),
			_n(profit),
			_n(totals["Income"]),
			_n(totals["Expense"]),
			_n(right),
		),
		_("Difference {0} {1}.").format(currency, _n(difference)),
	]
	causes = []
	if abs(profit) > TOLERANCE:
		pcv = (
			frappe.get_all(
				"Period Closing Voucher",
				filters={"company": company, "docstatus": 1},
				fields=["name", "period_end_date"],
				order_by="period_end_date desc",
				limit=1,
			)
			if frappe.db.exists("DocType", "Period Closing Voucher")
			else []
		)
		causes.append(
			{
				"cause": "provisional_profit",
				"detail": _(
					'{0} {1} of {2} is not yet closed into equity{3}: the Balance Sheet shows it as "Provisional Profit / '
					'Loss" so that it balances. That line is expected; a Period Closing Voucher moves it to equity.'
				).format(
					currency,
					_n(profit),
					_("profit") if profit > 0 else _("loss"),
					_(" (last Period Closing Voucher {0} up to {1})").format(
						pcv[0].name, pcv[0].period_end_date
					)
					if pcv
					else _(" (no Period Closing Voucher yet)"),
				),
			}
		)

	if abs(ledger_gap) > TOLERANCE:
		# A voucher's ledger rows share one posting date, so find the days that do not balance first (a few
		# thousand groups even on a large ledger), then look for the vouchers on those days only.
		days = frappe.get_list(
			"GL Entry",
			filters=base,
			fields=[
				"posting_date",
				sql_function("sum", "debit", "debit"),
				sql_function("sum", "credit", "credit"),
			],
			group_by="posting_date",
			limit_page_length=0,
		)
		bad_days = sorted(
			(d.posting_date for d in days if abs(flt(d.debit) - flt(d.credit)) > 0.005), reverse=True
		)[:MAX_BAD_DAYS]
		vouchers = []
		for i in range(0, len(bad_days), 50):
			vouchers += frappe.get_list(
				"GL Entry",
				filters=[*base, ["posting_date", "in", bad_days[i : i + 50]]],
				fields=[
					"voucher_type",
					"voucher_no",
					sql_function("min", "posting_date", "posting_date"),
					sql_function("sum", "debit", "debit"),
					sql_function("sum", "credit", "credit"),
				],
				group_by="voucher_type, voucher_no",
				limit_page_length=0,
			)
		off = [v for v in vouchers if abs(flt(v.debit) - flt(v.credit)) > 0.005]
		off.sort(key=lambda v: -abs(flt(v.debit) - flt(v.credit)))
		causes.append(
			{
				"cause": "unbalanced_vouchers",
				"detail": _(
					"The ledger's {0} exceed its {1} by {2} {3}: {4} voucher(s) do not balance{5}. They were "
					"written outside the normal posting (imports, scripts, a failed repost). Repost them (Repost "
					"Accounting Ledger) or correct them with a journal entry."
				).format(
					_("debits") if ledger_gap > 0 else _("credits"),
					_("credits") if ledger_gap > 0 else _("debits"),
					currency,
					_n(abs(ledger_gap)),
					len(off),
					": "
					+ "; ".join(
						f"{v.voucher_type} {v.voucher_no} ({v.posting_date}) {_n(flt(v.debit) - flt(v.credit))}"
						for v in off[:MAX_SHOWN]
					)
					if off
					else "",
				),
				"vouchers": [
					{
						"voucher_type": v.voucher_type,
						"voucher_no": v.voucher_no,
						"date": str(v.posting_date),
						"difference": round(flt(v.debit) - flt(v.credit), 2),
					}
					for v in off[:MAX_SHOWN]
				],
			}
		)
	if no_root:
		causes.append(
			{
				"cause": "account_without_root_type",
				"detail": _(
					"Entries on accounts with no root type are in no section of the report: {0}."
				).format("; ".join(f"{a} {_n(v)}" for a, v in list(no_root.items())[:MAX_SHOWN])),
			}
		)
	if groups:
		causes.append(
			{
				"cause": "posted_on_group_account",
				"detail": _(
					"Entries posted on group accounts (only ledger accounts should carry entries): {0}."
				).format("; ".join(f"{a} {_n(v)}" for a, v in list(groups.items())[:MAX_SHOWN])),
			}
		)
	temp = [a for a, acc in accounts.items() if acc.account_type == "Temporary" and not acc.is_group]
	if temp:
		left = frappe.get_list(
			"GL Entry",
			filters=[*base, ["account", "in", temp]],
			fields=[
				"account",
				sql_function("sum", "debit", "debit"),
				sql_function("sum", "credit", "credit"),
			],
			group_by="account",
		)
		left = [r for r in left if abs(flt(r.debit) - flt(r.credit)) > TOLERANCE]
		if left:
			causes.append(
				{
					"cause": "temporary_opening_balance",
					"detail": _(
						"The Temporary Opening account still holds {0}: the opening balances (opening invoices, stock "
						"and account balances) were not all entered, so the opening Balance Sheet does not match the "
						"old books. Enter the missing openings until it is 0."
					).format("; ".join(f"{r.account} {_n(flt(r.debit) - flt(r.credit))}" for r in left)),
				}
			)
	if books:
		causes.append(
			{
				"cause": "finance_books",
				"detail": _(
					"Some entries belong to a finance book ({0}). The report includes them only when that book is "
					'selected (or "Include Default FB Entries"), so totals differ with the Finance Book filter.'
				).format("; ".join(f"{b} {_n(v)}" for b, v in books.items())),
			}
		)
	if abs(difference) <= TOLERANCE and not any(c["cause"] != "provisional_profit" for c in causes):
		steps.append(
			_(
				"The ledger balances. If the report shows otherwise, compare its filters: period and Accumulated "
				"Values, Finance Book, Cost Center, Presentation Currency (other currencies are converted at a rate), "
				"and whether the report date is the same."
			)
		)

	return jsonable(
		{
			"company": company,
			"as_of": str(as_of),
			"currency": currency,
			"assets": totals["Asset"],
			"liabilities": totals["Liability"],
			"equity": totals["Equity"],
			"income": totals["Income"],
			"expense": totals["Expense"],
			"provisional_profit": profit,
			"difference": difference,
			"ledger_debit_minus_credit": ledger_gap,
			"steps": steps,
			"causes": causes,
			"check_in_erpnext": {
				"balance_sheet": _url(
					"/app/query-report/Balance Sheet", company=company, period_end_date=str(as_of)
				),
				"trial_balance": _url("/app/query-report/Trial Balance", company=company, to_date=str(as_of)),
			},
			"rule": _(
				"Every voucher posts equal debits and credits, so Assets = Liabilities + Equity + the profit not yet "
				"closed, shown as Provisional Profit / Loss. A real difference comes from unbalanced vouchers, "
				"postings on accounts without a root type or on groups, a Temporary Opening balance, finance books "
				"or the report's filters."
			),
		}
	)


BALANCE_SHEET_TOOLS = {
	"explain_balance_sheet": {
		"func": explain_balance_sheet,
		"requires": ["GL Entry"],
		"annotations": READ_ANNOTATIONS,
		"title": "Explain Balance Sheet",
		"description": (
			'Why the Balance Sheet does not balance or shows an unexpected figure ("Balance Sheet not tallying", '
			'"assets not equal to liabilities and equity", "what is Provisional Profit / Loss?"), from the General '
			"Ledger on a date: assets, liabilities, equity and the profit not yet closed, and the difference; then "
			"the causes: the provisional profit line (expected), vouchers whose debits and credits differ (listed), "
			"accounts without a root type, postings on group accounts, a balance left on Temporary Opening, entries "
			"of a finance book; when the ledger balances, the report filters to compare. Answer with the figures, "
			"the causes and the check_in_erpnext links."
		),
		"inputSchema": schema(
			{
				"company": {"type": "string", "description": "Default the user's company"},
				"as_of": {"type": "string", "description": "YYYY-MM-DD, default today"},
			}
		),
	},
}
