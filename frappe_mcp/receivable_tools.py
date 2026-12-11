"""Why Accounts Receivable / Payable does not match the General Ledger or Trial Balance.

explain_ar_vs_gl: "AR shows 5.9 lakh but Debtors in the Trial Balance is 6.2 lakh", "why is the payable report
different from the ledger?". Both read the same postings: the General Ledger sums GL Entry on the debtors /
creditors account, the Accounts Receivable / Payable reports sum the Payment Ledger (one row per invoice,
payment, journal entry and credit note of a party). They drift apart when a journal entry is posted on the
account without a party (it is in the ledger but belongs to no customer), when a voucher's payment ledger
rows are missing or differ from its GL rows (fixed by Repost Accounting Ledger / Repost Payment Ledger), or
when the reports are run with different filters.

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

PARTY_TYPES = {
	"Customer": {"account_type": "Receivable", "report": "Accounts Receivable"},
	"Supplier": {"account_type": "Payable", "report": "Accounts Payable"},
}
# most recent days whose totals differ that are compared voucher by voucher
MAX_BAD_DAYS = 366
MAX_SHOWN = 10
TOLERANCE = 0.5


def _url(path, **query):
	from urllib.parse import urlencode

	query = {k: v for k, v in query.items() if v not in (None, "")}
	return f"{path}?{urlencode(query)}" if query else path


def _gl(company, account, as_of, party_type, party, sign, extra=None, group_by=None, start=None):
	filters = [
		["company", "=", company],
		["account", "=", account],
		["is_cancelled", "=", 0],
		["posting_date", "<=", as_of],
	]
	if start:
		filters.append(["posting_date", ">=", start])
	if party:
		filters += [["party_type", "=", party_type], ["party", "=", party]]
	filters += extra or []
	fields = [sql_function("sum", "debit", "debit"), sql_function("sum", "credit", "credit")]
	if group_by == "day":
		fields = ["posting_date", *fields]
	elif group_by:
		fields = ["voucher_type", "voucher_no", sql_function("min", "posting_date", "posting_date"), *fields]
	rows = frappe.get_list(
		"GL Entry",
		filters=filters,
		fields=fields,
		group_by=("posting_date" if group_by == "day" else "voucher_type, voucher_no") if group_by else None,
		limit_page_length=0 if group_by else 1,
	)
	for r in rows:
		r.amount = round(sign * (flt(r.debit) - flt(r.credit)), 2) + 0.0  # no -0.0
	return rows if group_by else (rows[0].amount if rows else 0.0)


def _ple(company, account, as_of, party_type, party, group_by=False, start=None, extra=None):
	filters = [
		["company", "=", company],
		["account", "=", account],
		["delinked", "=", 0],
		["posting_date", "<=", as_of],
	]
	if start:
		filters.append(["posting_date", ">=", start])
	if party:
		filters += [["party_type", "=", party_type], ["party", "=", party]]
	filters += extra or []
	fields = [sql_function("sum", "amount", "amount")]
	if group_by == "day":
		fields = ["posting_date", *fields]
	elif group_by:
		fields = ["voucher_type", "voucher_no", *fields]
	rows = frappe.get_list(
		"Payment Ledger Entry",
		filters=filters,
		fields=fields,
		group_by=("posting_date" if group_by == "day" else "voucher_type, voucher_no") if group_by else None,
		limit_page_length=0 if group_by else 1,
	)
	if group_by == "day":
		return {r.posting_date: round(flt(r.amount), 2) for r in rows}
	if group_by:
		return {(r.voucher_type, r.voucher_no): round(flt(r.amount), 2) for r in rows}
	return round(flt(rows[0].amount), 2) if rows else 0.0


def explain_ar_vs_gl(*, company=None, party_type="Customer", party=None, as_of=None, days=90):
	if party_type not in PARTY_TYPES:
		raise ToolError(_("party_type must be Customer or Supplier"))
	check_doctype("GL Entry")
	check_doctype("Payment Ledger Entry")
	company = _company_for(company)
	as_of = getdate(as_of or today())
	days = max(1, min(int(days or 90), 730))
	start = add_days(as_of, -days)
	if party and not frappe.db.exists(party_type, party):
		raise ToolError(_("{0} {1} not found").format(party_type, party))
	spec = PARTY_TYPES[party_type]
	sign = 1 if spec["account_type"] == "Receivable" else -1
	currency = frappe.get_cached_value("Company", company, "default_currency")
	accounts = frappe.get_list(
		"Account",
		filters={"company": company, "account_type": spec["account_type"], "is_group": 0},
		pluck="name",
		limit_page_length=50,
	)
	if not accounts:
		raise ToolError(_("{0} has no {1} account").format(company, spec["account_type"]))

	result, steps = [], []
	for account in accounts:
		books = _gl(company, account, as_of, party_type, party, sign)
		report = _ple(company, account, as_of, party_type, party)
		difference = round(books - report, 2)
		row = {
			"account": account,
			"general_ledger": books,
			"report": report,
			"difference": difference,
			"causes": [],
		}
		result.append(row)
		if abs(books) < 0.005 and abs(report) < 0.005:
			continue
		steps.append(
			_("{0}: General Ledger {1} {2}, {3} {1} {4}, difference {5}.").format(
				account, currency, _n(books), spec["report"], _n(report), _n(difference)
			)
		)
		if abs(difference) <= TOLERANCE:
			continue

		explained = 0.0
		if not party:
			no_party = _gl(
				company,
				account,
				as_of,
				party_type,
				None,
				sign,
				extra=[["party", "is", "not set"]],
				group_by=True,
			)
			no_party = [r for r in no_party if abs(r.amount) > 0.005]
			if no_party:
				total = round(sum(r.amount for r in no_party), 2)
				explained += total
				no_party.sort(key=lambda r: -abs(r.amount))
				row["causes"].append(
					{
						"cause": "posted_without_party",
						"amount": total,
						"detail": _(
							"{0} {1} is posted on {2} without a {3}: it is in the General Ledger but in no {3}'s "
							"balance. {4}. Cancel and amend each with the {3} set (or move it with a journal "
							"entry that names the {3})."
						).format(
							currency,
							_n(total),
							account,
							party_type,
							"; ".join(
								f"{r.voucher_type} {r.voucher_no} ({r.posting_date}) {_n(r.amount)}"
								for r in no_party[:MAX_SHOWN]
							),
						),
						"vouchers": [
							{
								"voucher_type": r.voucher_type,
								"voucher_no": r.voucher_no,
								"date": str(r.posting_date),
								"amount": r.amount,
							}
							for r in no_party[:MAX_SHOWN]
						],
					}
				)

		# Vouchers keep one posting date: compare day totals first, then only the days that differ voucher by
		# voucher, so a busy ledger is compared in full.
		with_party = [] if party else [["party", "is", "set"]]
		gl_days = {
			r.posting_date: r.amount
			for r in _gl(
				company,
				account,
				as_of,
				party_type,
				party,
				sign,
				extra=with_party,
				group_by="day",
				start=start,
			)
		}
		ple_days = _ple(company, account, as_of, party_type, party, group_by="day", start=start)
		bad = sorted(
			(
				d
				for d in set(gl_days) | set(ple_days)
				if abs(gl_days.get(d, 0.0) - ple_days.get(d, 0.0)) > 0.005
			),
			reverse=True,
		)[:MAX_BAD_DAYS]
		gl_rows, ple_rows = [], {}
		for i in range(0, len(bad), 50):
			on_days = [["posting_date", "in", bad[i : i + 50]]]
			gl_rows += _gl(
				company,
				account,
				as_of,
				party_type,
				party,
				sign,
				extra=with_party + on_days,
				group_by=True,
				start=start,
			)
			ple_rows.update(
				_ple(company, account, as_of, party_type, party, group_by=True, start=start, extra=on_days)
			)
		differ = []
		for r in gl_rows:
			key = (r.voucher_type, r.voucher_no)
			gap = round(r.amount - ple_rows.pop(key, 0.0), 2)
			if abs(gap) > 0.005:
				differ.append(
					{
						"voucher_type": r.voucher_type,
						"voucher_no": r.voucher_no,
						"date": str(r.posting_date),
						"general_ledger": r.amount,
						"report": round(r.amount - gap, 2),
						"difference": gap,
					}
				)
		for (voucher_type, voucher_no), amount in ple_rows.items():
			if abs(amount) > 0.005:
				differ.append(
					{
						"voucher_type": voucher_type,
						"voucher_no": voucher_no,
						"date": None,
						"general_ledger": 0.0,
						"report": amount,
						"difference": -amount,
					}
				)
		if differ:
			total = round(sum(d["difference"] for d in differ), 2)
			explained += total
			differ.sort(key=lambda d: -abs(d["difference"]))
			row["causes"].append(
				{
					"cause": "payment_ledger_differs",
					"amount": total,
					"detail": _(
						"In the last {0} days these vouchers post differently to the General Ledger and the payment "
						"ledger that the report reads: {1}. Repost them (Repost Accounting Ledger, or Repost Payment "
						"Ledger) so both sides match."
					).format(
						days,
						"; ".join(
							f"{d['voucher_type']} {d['voucher_no']} {_n(d['difference'])}"
							for d in differ[:MAX_SHOWN]
						),
					),
					"vouchers": differ[:MAX_SHOWN],
					"link": _url("/app/repost-accounting-ledger/new"),
				}
			)
		rest = round(difference - explained, 2)
		if abs(rest) > TOLERANCE:
			row["causes"].append(
				{
					"cause": "older_difference",
					"amount": rest,
					"detail": _(
						"{0} {1} of the difference comes from vouchers older than {2} days: ask again with more days."
					).format(currency, _n(rest), days),
				}
			)
		for c in row["causes"]:
			steps.append(f"{account}: {c['detail']}")

	if not any(abs(r["difference"]) > TOLERANCE for r in result):
		steps.append(
			_(
				"The General Ledger and the {0} report agree on {1}. If the user's figures differ, the reports were run "
				"with different filters: date, company, account, party, cost center, project or currency (a party in "
				"another currency is shown in its own currency in the report), or the report's \"Show future "
				'payments" / ageing settings.'
			).format(spec["report"], as_of)
		)

	return jsonable(
		{
			"company": company,
			"party_type": party_type,
			"party": party,
			"as_of": str(as_of),
			"days_checked": days,
			"currency": currency,
			"accounts": result,
			"steps": steps,
			"check_in_erpnext": {
				"report": _url(
					f"/app/query-report/{spec['report']}",
					company=company,
					report_date=str(as_of),
					party_type=party_type,
					party=party,
				),
				"general_ledger": _url(
					"/app/query-report/General Ledger",
					company=company,
					from_date=str(start),
					to_date=str(as_of),
					account=accounts[0] if len(accounts) == 1 else None,
					party_type=party_type if party else None,
					party=party,
				),
				"trial_balance": _url("/app/query-report/Trial Balance", company=company),
			},
			"rule": _(
				"The General Ledger sums the GL entries on the debtors / creditors account; Accounts Receivable and "
				"Payable sum the payment ledger, which needs a party on every row. They differ by entries posted "
				"without a party, vouchers whose payment ledger is missing or different (repost them), and filters "
				"(date, account, party, cost center, currency) set differently in the two reports."
			),
		}
	)


RECEIVABLE_TOOLS = {
	"explain_ar_vs_gl": {
		"func": explain_ar_vs_gl,
		"requires": ["Payment Ledger Entry"],
		"annotations": READ_ANNOTATIONS,
		"title": "Explain Receivable / Payable vs Ledger",
		"description": (
			"Why Accounts Receivable (or Accounts Payable) does not match the debtors (creditors) balance in the "
			"General Ledger, Trial Balance or Balance Sheet, for the company or one party. Per account: the General "
			"Ledger balance, the report's balance and the difference on a date, then what causes it: journal "
			"entries posted on the account without a customer / supplier (listed, fix by amending with the party), "
			"vouchers of the last `days` whose payment ledger differs from their GL entries (repost them), the part "
			"older than that; or, when they agree, the report filters to compare. Answer with the figures, the "
			"vouchers to fix and the check_in_erpnext links."
		),
		"inputSchema": schema(
			{
				"company": {"type": "string", "description": "Default the user's company"},
				"party_type": {
					"type": "string",
					"enum": list(PARTY_TYPES),
					"description": "Default Customer",
				},
				"party": {"type": "string", "description": "Only this customer / supplier"},
				"as_of": {"type": "string", "description": "YYYY-MM-DD, default today"},
				"days": {
					"type": "integer",
					"minimum": 1,
					"maximum": 730,
					"description": "How far back to compare voucher by voucher, default 90",
				},
			}
		),
	},
}
