"""Bank reconciliation the way ERPNext's Bank Clearance does it.

A Payment Entry's or Journal Entry's clearance_date is read-only on the form: ERPNext sets it only
through Bank Clearance (Accounting > Bank Clearance). This tool lists the bank account's vouchers
the way that screen does, matches them to the lines of a bank statement, and sets clearance dates
through the same Bank Clearance code (its permission and cheque-date checks included). It works on
the bank's ledger account (e.g. "1201 - Axis Bank - CF"), so the Bank Account record, which holds
account numbers and stays blocked by default, is not needed.
"""

import difflib

import frappe
from frappe import _
from frappe.utils import add_days, date_diff, flt, getdate, today

from frappe_mcp.dashboard_tools import _company_for
from frappe_mcp.guards import ToolError, check_doctype, check_write_access
from frappe_mcp.settings import get_settings
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import WRITE_ANNOTATIONS

MATCH_DAYS = 5
MAX_LINES = 500


def _bank_account(account, company=None):
	"""A ledger account of type Bank or Cash that the user may read."""
	check_doctype("Account")
	if not account:
		raise ToolError(_("Pass account: the bank's ledger account, e.g. '1201 - Axis Bank - CF'"))
	if not frappe.db.exists("Account", account):
		match = frappe.get_list(
			"Account",
			filters={
				"account_type": ["in", ["Bank", "Cash"]],
				"is_group": 0,
				"name": ["like", f"%{account}%"],
			},
			pluck="name",
			limit_page_length=5,
		)
		if len(match) != 1:
			hint = _(" Did you mean: {0}?").format(", ".join(match)) if match else ""
			raise ToolError(_("Account {0} not found.").format(account) + hint)
		account = match[0]
	row = frappe.db.get_value("Account", account, ["account_type", "is_group", "company"], as_dict=True)
	if row.is_group or row.account_type not in ("Bank", "Cash"):
		raise ToolError(_("{0} is not a bank or cash ledger account").format(account))
	if not frappe.has_permission("Account", "read", doc=account):
		raise ToolError(_("No permission to read Account {0}").format(account))
	if company and company != row.company:
		raise ToolError(_("{0} belongs to {1}, not {2}").format(account, row.company, company))
	return account, row.company


def _entries(account, from_date, to_date, include_reconciled=False):
	"""The vouchers Bank Clearance lists for this account, with signed amounts (+ money in, - out)."""
	rows = []
	for method in frappe.get_hooks("get_payment_entries_for_bank_clearance"):
		rows += (
			frappe.get_attr(method)(from_date, to_date, account, None, int(bool(include_reconciled)), 0) or []
		)
	out = []
	for d in rows:
		if not frappe.has_permission(d.get("payment_document"), "read", doc=d.get("payment_entry")):
			continue
		out.append(
			{
				"payment_document": d.get("payment_document"),
				"payment_entry": d.get("payment_entry"),
				"posting_date": getdate(d.get("posting_date")),
				"amount": flt(flt(d.get("debit")) - flt(d.get("credit")), 2),
				"reference": d.get("cheque_number"),
				"reference_date": d.get("cheque_date"),
				"against_account": d.get("against_account"),
				"clearance_date": d.get("clearance_date") or None,
			}
		)
	out.sort(key=lambda r: (r["posting_date"], r["payment_entry"]))
	return out


def _book_balance(account, on):
	"""The ledger balance of the account on a date (debit minus credit), all vouchers."""
	gle = frappe.qb.DocType("GL Entry")
	from frappe.query_builder.functions import Sum

	value = (
		frappe.qb.from_(gle)
		.select(Sum(gle.debit) - Sum(gle.credit))
		.where((gle.account == account) & (gle.is_cancelled == 0) & (gle.posting_date <= on))
	).run()
	return flt(value[0][0] if value and value[0][0] is not None else 0, 2)


def _statement_lines(lines):
	"""Normalise statement lines to {date, amount (+ in / - out), reference}."""
	if not isinstance(lines, list) or not lines:
		raise ToolError(_("Pass statement_lines: the bank statement's lines"))
	if len(lines) > MAX_LINES:
		raise ToolError(_("At most {0} statement lines at a time").format(MAX_LINES))
	out = []
	for i, line in enumerate(lines, 1):
		if not isinstance(line, dict) or not line.get("date") or line.get("amount") in (None, ""):
			raise ToolError(_("Statement line {0} needs date and amount").format(i))
		amount = abs(flt(line["amount"], 2))
		side = str(line.get("type") or "").strip().lower()
		if side in ("credit", "cr", "deposit", "in"):
			signed = amount
		elif side in ("debit", "dr", "withdrawal", "out"):
			signed = -amount
		elif flt(line["amount"]) < 0:
			signed = -amount
		else:
			raise ToolError(
				_("Statement line {0}: say type credit (money in) or debit (money out)").format(i)
			)
		out.append(
			{
				"line": i,
				"date": getdate(line["date"]),
				"amount": signed,
				"reference": line.get("reference") or "",
			}
		)
	return out


def _similar(a, b):
	a, b = (a or "").lower(), (b or "").lower()
	if not a or not b:
		return 0.0
	return difflib.SequenceMatcher(None, a, b).ratio()


def _match(lines, entries):
	"""Pair each statement line with one voucher of the same signed amount within MATCH_DAYS days;
	closest date, then the most similar reference, wins. Returns (matched, unmatched lines, unmatched entries)."""
	free = list(entries)
	matched, unmatched_lines = [], []
	for line in lines:
		candidates = [
			e
			for e in free
			if abs(e["amount"] - line["amount"]) < 0.005
			and abs(date_diff(e["posting_date"], line["date"])) <= MATCH_DAYS
		]
		if not candidates:
			unmatched_lines.append(line)
			continue
		best = min(
			candidates,
			key=lambda e: (
				abs(date_diff(e["posting_date"], line["date"])),
				-_similar(e["reference"], line["reference"]),
			),
		)
		free.remove(best)
		matched.append(
			{
				"line": line["line"],
				"statement_date": line["date"],
				"amount": line["amount"],
				"statement_reference": line["reference"],
				"payment_document": best["payment_document"],
				"payment_entry": best["payment_entry"],
				"posting_date": best["posting_date"],
				"reference": best["reference"],
				"clearance_date": line["date"],
				"reference_differs": bool(
					line["reference"]
					and best["reference"]
					and _similar(line["reference"], best["reference"]) < 0.9
				),
			}
		)
	return matched, unmatched_lines, free


def _clear(account, rows):
	"""Set clearance dates through ERPNext's Bank Clearance (its checks: write permission on each voucher
	type, clearance not before the cheque date)."""
	check_write_access()
	if get_settings().write_mode == "Drafts Only":
		raise ToolError(
			_("MCP Settings allow drafts only, so clearance dates are not set through the assistant")
		)
	check_doctype("Bank Clearance", "write")
	if not frappe.has_permission("Bank Clearance", "write"):
		raise ToolError(_("No permission to use Bank Clearance"))
	if not isinstance(rows, list) or not rows:
		raise ToolError(_("Pass entries: [{payment_document, payment_entry, clearance_date}]"))
	doc = frappe.new_doc("Bank Clearance")
	doc.account = account
	# Bank Clearance refreshes its list after saving dates, which needs a period
	dates = [getdate(r["clearance_date"]) for r in rows if isinstance(r, dict) and r.get("clearance_date")]
	doc.from_date = add_days(min(dates), -366) if dates else add_days(today(), -366)
	doc.to_date = max([*dates, getdate(today())])
	# a row without a date un-clears it; Bank Clearance only writes empty dates in this mode
	doc.include_reconciled_entries = int(
		any(isinstance(r, dict) and not r.get("clearance_date") for r in rows)
	)
	for r in rows:
		if not isinstance(r, dict) or r.get("payment_document") not in (
			"Payment Entry",
			"Journal Entry",
			"Sales Invoice",
		):
			raise ToolError(
				_("Each entry needs payment_document (Payment Entry or Journal Entry) and payment_entry")
			)
		name = r.get("payment_entry")
		if not name or not frappe.db.exists(r["payment_document"], name):
			raise ToolError(_("{0} {1} not found").format(r.get("payment_document"), name))
		ref = frappe.db.get_value(
			r["payment_document"],
			name,
			["docstatus"]
			+ (["reference_date"] if r["payment_document"] == "Payment Entry" else ["cheque_date"]),
			as_dict=True,
		)
		if ref.docstatus != 1:
			raise ToolError(_("{0} {1} is not submitted").format(r["payment_document"], name))
		doc.append(
			"payment_entries",
			{
				"payment_document": r["payment_document"],
				"payment_entry": name,
				"cheque_date": ref.get("reference_date") or ref.get("cheque_date"),
				"clearance_date": getdate(r["clearance_date"]) if r.get("clearance_date") else None,
			},
		)
	wanted = [(d.payment_document, d.payment_entry) for d in doc.payment_entries]
	doc.update_clearance_date()  # refreshes doc.payment_entries to the still-uncleared ones afterwards
	frappe.clear_messages()
	return [
		{
			"payment_document": dt,
			"payment_entry": name,
			"clearance_date": frappe.db.get_value(dt, name, "clearance_date"),
		}
		for dt, name in wanted
	]


def bank_reconciliation(
	*,
	action,
	account=None,
	company=None,
	from_date=None,
	to_date=None,
	include_reconciled=False,
	statement_lines=None,
	statement_opening=None,
	statement_closing=None,
	entries=None,
):
	account, company = _bank_account(account, _company_for(company) if company else None)
	to_date = getdate(to_date or today())
	from_date = getdate(from_date or add_days(to_date, -30))

	if action == "entries":
		rows = _entries(account, from_date, to_date, include_reconciled)
		uncleared = [r for r in rows if not r["clearance_date"]]
		return jsonable(
			{
				"account": account,
				"company": company,
				"from_date": from_date,
				"to_date": to_date,
				"book_balance_on_to_date": _book_balance(account, to_date),
				"uncleared_count": len(uncleared),
				"uncleared_in": flt(sum(r["amount"] for r in uncleared if r["amount"] > 0), 2),
				"uncleared_out": flt(-sum(r["amount"] for r in uncleared if r["amount"] < 0), 2),
				"entries": rows,
			}
		)

	if action == "match":
		lines = _statement_lines(statement_lines)
		start = min([from_date, *[line["date"] for line in lines]])
		end = max([to_date, *[line["date"] for line in lines]])
		book = _entries(account, add_days(start, -MATCH_DAYS), add_days(end, MATCH_DAYS), False)
		matched, missing, extra = _match(lines, book)
		result = {
			"account": account,
			"company": company,
			"matched": matched,
			"statement_lines_not_in_books": missing,
			"book_entries_not_on_statement": [e for e in extra if start <= e["posting_date"] <= end],
			"book_balance_on_last_line": _book_balance(account, end),
		}
		if statement_closing not in (None, ""):
			result["statement_closing"] = flt(statement_closing, 2)
			result["difference_books_minus_statement"] = flt(
				result["book_balance_on_last_line"] - flt(statement_closing), 2
			)
		if statement_opening not in (None, ""):
			result["statement_opening"] = flt(statement_opening, 2)
			result["book_balance_before_first_line"] = _book_balance(account, add_days(start, -1))
		result["next"] = _(
			"Show the matches; for lines not in the books propose entries (ask before posting); then call "
			"action clear with the matched entries and their clearance_date once the user agrees."
		)
		return jsonable(result)

	if action == "clear":
		return jsonable({"account": account, "cleared": _clear(account, entries)})

	raise ToolError(_("action must be entries, match or clear"))


BANK_TOOLS = {
	"bank_reconciliation": {
		"func": bank_reconciliation,
		"requires": ["Bank Clearance"],
		"annotations": WRITE_ANNOTATIONS,
		"title": "Bank Reconciliation",
		"description": (
			"Reconcile a bank account with its statement through ERPNext's Bank Clearance (the only way "
			"clearance dates are set: the field is read-only on Payment and Journal Entries). Works on the "
			"bank's ledger account, e.g. '1201 - Axis Bank - CF'. action entries lists the account's "
			"vouchers with signed amounts (+ money in, - out) and whether each is cleared, plus the book "
			"balance; match pairs bank statement lines with uncleared vouchers by amount and date (within 5 "
			"days, reference as tie-break) and lists statement lines missing from the books and book entries "
			"missing from the statement; clear sets clearance dates (a write: needs Allow Write, never in "
			"Drafts Only mode)."
		),
		"inputSchema": schema(
			{
				"action": {"type": "string", "enum": ["entries", "match", "clear"]},
				"account": {
					"type": "string",
					"description": "Bank or cash ledger account (name or part of it)",
				},
				"company": {"type": "string"},
				"from_date": {"type": "string", "description": "YYYY-MM-DD; default 30 days before to_date"},
				"to_date": {"type": "string", "description": "YYYY-MM-DD; default today"},
				"include_reconciled": {
					"type": "boolean",
					"description": "entries: also list cleared vouchers",
				},
				"statement_lines": {
					"type": "array",
					"description": "match: the statement's lines as read from it",
					"items": {
						"type": "object",
						"properties": {
							"date": {"type": "string", "description": "YYYY-MM-DD"},
							"amount": {"type": "number", "description": "positive amount"},
							"type": {
								"type": "string",
								"description": "credit (money in) or debit (money out)",
							},
							"reference": {
								"type": "string",
								"description": "the statement's particulars or cheque number",
							},
						},
						"required": ["date", "amount"],
					},
				},
				"statement_opening": {"type": "number"},
				"statement_closing": {"type": "number"},
				"entries": {
					"type": "array",
					"description": "clear: [{payment_document, payment_entry, clearance_date}]",
					"items": {
						"type": "object",
						"properties": {
							"payment_document": {
								"type": "string",
								"enum": ["Payment Entry", "Journal Entry", "Sales Invoice"],
							},
							"payment_entry": {"type": "string"},
							"clearance_date": {
								"type": "string",
								"description": "YYYY-MM-DD; empty to un-clear",
							},
						},
						"required": ["payment_document", "payment_entry"],
					},
				},
			},
			["action"],
		),
	},
}
