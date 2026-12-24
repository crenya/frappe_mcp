"""Bank reconciliation the way ERPNext's Bank Clearance does it.

A Payment Entry's or Journal Entry's clearance_date is read-only on the form: ERPNext sets it only
through Bank Clearance (Accounting > Bank Clearance). This tool lists the bank account's vouchers
the way that screen does, matches them to the lines of a bank statement, and sets clearance dates
through the same Bank Clearance code (its permission and cheque-date checks included). It works on
the bank's ledger account (e.g. "1201 - Axis Bank - CF"), so the Bank Account record, which holds
account numbers and stays blocked by default, is not needed.
"""

import collections
import difflib
import json
from urllib.parse import quote, urlencode

import frappe
from frappe import _
from frappe.utils import add_days, date_diff, flt, formatdate, getdate, now_datetime, today

from frappe_mcp import safety
from frappe_mcp.basis import answer_basis
from frappe_mcp.dashboard_tools import _company_for
from frappe_mcp.guards import ToolError, check_doctype, check_document_references, check_write_access
from frappe_mcp.settings import get_settings
from frappe_mcp.settlement import plan_lines
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import WRITE_ANNOTATIONS, _check_doctype, _run

MATCH_DAYS = 5
MAX_LINES = 500


def _bank_account(account, company=None):
	"""A ledger account of type Bank or Cash that the user may read; without one, the company's only bank
	account, else its default one."""
	check_doctype("Account")
	if not account:
		company = company or _company_for(None)
		banks = frappe.get_list(
			"Account",
			filters={"account_type": "Bank", "is_group": 0, "disabled": 0, "company": company},
			pluck="name",
			limit_page_length=20,
		)
		default = frappe.get_cached_value("Company", company, "default_bank_account")
		account = banks[0] if len(banks) == 1 else default if default in banks else None
		if not account:
			raise ToolError(
				_("Pass account: which of these bank accounts of {0} is the statement of? {1}").format(
					company, ", ".join(banks)
				)
				if banks
				else _(
					"{0} has no ledger account of type Bank. Pass account: the ledger account to use"
				).format(company)
			)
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


def _ledger_basis(account, company, from_date, to_date):
	"""What the figures were read from, for the line under the answer: the account's General Ledger."""
	period = f"{formatdate(from_date)} to {formatdate(to_date)}"
	query = {
		"company": company,
		"account": json.dumps([account]),
		"from_date": str(from_date),
		"to_date": str(to_date),
	}
	return {
		"doctype": "GL Entry",
		"filters": [f"Account: {account}", formatdate(to_date) if from_date == to_date else period],
		"submitted_only": True,
		"as_of": now_datetime().strftime("%Y-%m-%d %H:%M"),
		"open": "/app/query-report/General%20Ledger?" + urlencode(query, quote_via=quote),
		"fixed": True,
	}


def _statement_lines(lines, keep_description=False):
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
		row = {
			"line": i,
			"date": getdate(line["date"]),
			"amount": signed,
			"reference": line.get("reference") or "",
		}
		if keep_description:
			row["description"] = str(line.get("description") or "")
		out.append(row)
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
				"basis": _ledger_basis(account, company, from_date, to_date),
			}
		)

	if action == "match":
		lines = _statement_lines(statement_lines)
		start = min([from_date, *[line["date"] for line in lines]])
		end = max([to_date, *[line["date"] for line in lines]])
		book = _entries(account, add_days(start, -MATCH_DAYS), add_days(end, MATCH_DAYS), False)
		matched, missing, extra = _match(lines, book)
		plan = plan_lines(missing, account, company, {m["payment_entry"] for m in matched})
		result = {
			"account": account,
			"company": company,
			"matched": matched,
			"statement_lines_not_in_books": plan["lines"],
			"parties": plan["parties"],
			"steps": plan["steps"],
			"expense_accounts": plan["expense_accounts"],
			"book_entries_not_on_statement": [e for e in extra if start <= e["posting_date"] <= end],
			"book_balance_on_last_line": _book_balance(account, end),
			"basis": _ledger_basis(account, company, start, end),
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
			"Each line not in the books carries its step, explained in steps, and mostly what will be booked "
			"(will_book, ledger): nothing more needs to be looked up. Show one table (line, who, what will be "
			"booked), with the open questions together, each with your suggestion. When the user agrees, or has "
			"already told you to book them, call book_bank_lines once with all the statement lines and what the "
			"user said about them; it makes the documents, links them and sets the clearance dates."
		)
		if get_settings().write_mode == "Drafts Only":
			result["drafts_only"] = _(
				"This site lets the assistant make drafts only: book_bank_lines makes the drafts, and the user submits "
				"them in ERPNext, the new bills first. A new bill's payment is made after that."
			)
		return jsonable(result)

	if action == "clear":
		return jsonable({"account": account, "cleared": _clear(account, entries)})

	raise ToolError(_("action must be entries, match or clear"))


# ------------------------------------------------------------------ statement import


def _linked_bank_account(account, company):
	"""The Bank Account record (the link value Bank Transaction needs) of a ledger account. Bank Account
	holds account numbers and stays blocked for the assistant, so it is read here only for its name,
	never returned, and exactly one company account must point at the ledger account."""
	if not frappe.db.exists("DocType", "Bank Account"):
		raise ToolError(_("Bank Account is not installed on this site"))
	found = frappe.get_all(
		"Bank Account",
		filters={"account": account, "is_company_account": 1, "company": company},
		pluck="name",
		limit_page_length=2,
	)
	if not found:
		raise ToolError(
			_(
				"Create a Bank Account for {0} in Accounting > Bank Account (tick Is Company Account and "
				"set Account to {0}), then import the statement"
			).format(account)
		)
	if len(found) > 1:
		raise ToolError(
			_(
				"More than one company Bank Account points at {0}. Keep one (Accounting > Bank Account) "
				"so the statement lands in the right place"
			).format(account)
		)
	return found[0]


def _existing_counts(bank_account, lines):
	"""How many live Bank Transactions of this bank account already have each (date, side, amount, reference)
	and (date, side, amount, description) of the lines."""
	rows = frappe.get_all(
		"Bank Transaction",
		filters={
			"bank_account": bank_account,
			"docstatus": ["<", 2],
			"date": ["between", [min(x["date"] for x in lines), max(x["date"] for x in lines)]],
		},
		fields=["name", "date", "deposit", "withdrawal", "reference_number", "description"],
		limit_page_length=0,
	)
	by_ref, by_desc = collections.defaultdict(list), collections.defaultdict(list)
	for r in rows:
		side, amount = ("in", flt(r.deposit, 2)) if flt(r.deposit) > 0 else ("out", flt(r.withdrawal, 2))
		if r.reference_number:
			by_ref[(getdate(r.date), side, amount, r.reference_number.strip().lower())].append(r.name)
		if r.description:
			by_desc[(getdate(r.date), side, amount, r.description.strip().lower())].append(r.name)
	return by_ref, by_desc


def _duplicate_of(line, by_ref, by_desc):
	"""The name of an existing transaction this line repeats (each existing one covers one line only)."""
	side = "in" if line["amount"] > 0 else "out"
	ref = line["reference"].strip().lower()
	text = line["description"].strip().lower()
	key = (line["date"], side, abs(line["amount"]), ref or text)
	pool = by_ref if ref else by_desc
	if not (ref or text) or not pool.get(key):
		return None
	return pool[key].pop(0)


def _exact_voucher(bt):
	"""The one voucher ERPNext's Bank Reconciliation Tool offers for this transaction whose amount equals the
	unallocated amount exactly, dated within MATCH_DAYS days; (voucher or None, why not)."""
	from erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool import (
		get_linked_payments,
	)

	amount = flt(bt.deposit) or flt(bt.withdrawal)
	candidates = get_linked_payments(
		bt.name,
		document_types=["payment_entry", "journal_entry", "exact_match"],
		from_date=str(add_days(bt.date, -MATCH_DAYS)),
		to_date=str(add_days(bt.date, MATCH_DAYS)),
	)
	exact = [c for c in candidates if abs(flt(c.get("paid_amount")) - amount) < 0.005]
	if not exact:
		return None, _("no voucher of exactly this amount within {0} days").format(MATCH_DAYS)
	exact.sort(key=lambda c: (-flt(c.get("rank")), abs(date_diff(c.get("posting_date"), bt.date))))
	best = exact[0]
	if len(exact) > 1 and (
		flt(exact[1].get("rank")) == flt(best.get("rank"))
		and abs(date_diff(exact[1].get("posting_date"), bt.date))
		== abs(date_diff(best.get("posting_date"), bt.date))
	):
		return None, _("{0} vouchers fit equally well; choose in the Bank Reconciliation Tool").format(
			len(exact)
		)
	if not frappe.has_permission(best["doctype"], "write", doc=best["name"]):
		return None, _("no permission to change {0} {1}").format(best["doctype"], best["name"])
	return best, None


def _reconcile(bt_name, voucher):
	"""Reconcile through ERPNext's own reconcile_vouchers (allocation and clearance date included)."""
	from erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool import (
		reconcile_vouchers,
	)

	frappe.db.savepoint("mcp_bank_match")
	try:
		doc = reconcile_vouchers(
			bt_name, json.dumps([{"payment_doctype": voucher["doctype"], "payment_name": voucher["name"]}])
		)
	except Exception as e:
		frappe.db.rollback(save_point="mcp_bank_match")
		frappe.clear_messages()
		return None, str(e)
	frappe.clear_messages()
	return doc, None


def _created_row(line, doc):
	return {
		"line": line["line"],
		"bank_transaction": doc.name,
		"date": line["date"],
		"amount": line["amount"],
		"reference": line["reference"],
		"docstatus": int(doc.docstatus),
	}


def bank_statement_import(
	*, account=None, statement_lines=None, currency=None, company=None, auto_match=False
):
	"""Create Bank Transactions from statement lines, so ERPNext's Bank Reconciliation Tool can reconcile them."""
	account, company = _bank_account(account, _company_for(company) if company else None)
	lines = _statement_lines(statement_lines, keep_description=True)
	account_currency = frappe.get_cached_value("Account", account, "account_currency")
	if currency and currency != account_currency:
		raise ToolError(_("{0} is kept in {1}, not {2}").format(account, account_currency, currency))
	currency = account_currency
	auto_match = bool(auto_match)

	def work():
		meta = _check_doctype("Bank Transaction", "create")
		bank_account = _linked_bank_account(account, company)
		drafts = get_settings().write_mode == "Drafts Only"
		can_submit = not drafts and frappe.has_permission("Bank Transaction", "submit")
		by_ref, by_desc = _existing_counts(bank_account, lines)
		created, skipped = [], []
		for line in lines:
			existing = _duplicate_of(line, by_ref, by_desc)
			amount = abs(line["amount"])
			if existing:
				skipped.append(
					{
						"line": line["line"],
						"date": line["date"],
						"amount": line["amount"],
						"reference": line["reference"],
						"existing_bank_transaction": existing,
					}
				)
				continue
			doc = frappe.new_doc("Bank Transaction")
			doc.update(
				{
					"date": line["date"],
					"bank_account": bank_account,
					"company": company,
					"currency": currency,
					"deposit": amount if line["amount"] > 0 else 0,
					"withdrawal": amount if line["amount"] < 0 else 0,
					"description": line["description"],
					"reference_number": line["reference"],
				}
			)
			try:
				check_document_references(meta, doc)
				doc.insert()
				if can_submit:
					doc.submit()
			except Exception as e:
				raise ToolError(_("Statement line {0}: {1}").format(line["line"], e)) from e
			safety.tag(doc)
			created.append((line, doc))

		matched, unmatched = [], []
		match_note = None
		if auto_match and created:
			if not can_submit:
				match_note = _(
					"Not reconciled: the transactions are drafts, and a draft cannot be reconciled. Submit them "
					"in ERPNext, then reconcile in the Bank Reconciliation Tool"
				)
			elif not frappe.has_permission("Bank Transaction", "write"):
				match_note = _("Not reconciled: no permission to change Bank Transactions")
		for line, doc in created:
			row = {
				"line": line["line"],
				"bank_transaction": doc.name,
				"date": line["date"],
				"amount": line["amount"],
				"reference": line["reference"],
				"status": doc.status or ("Draft" if doc.docstatus == 0 else None),
			}
			if not (auto_match and can_submit) or match_note:
				unmatched.append(row)
				continue
			voucher, why = _exact_voucher(doc)
			if voucher:
				done, why = _reconcile(doc.name, voucher)
				if done:
					matched.append(
						{
							**row,
							"payment_document": voucher["doctype"],
							"payment_entry": voucher["name"],
							"status": frappe.db.get_value("Bank Transaction", doc.name, "status"),
						}
					)
					continue
			unmatched.append({**row, "reason": why})

		filters = [["company", "=", company], ["docstatus", "<", 2]]
		basis = answer_basis(meta, filters, shown=len(created), total=len(lines))
		basis["filters"].append(_("for the company Bank Account of {0}").format(account))
		basis["note"] = _(
			"Duplicates are lines whose date, amount, side and reference (or description when there is no "
			"reference) match an existing Bank Transaction of this bank account"
		)
		result = {
			"account": account,
			"company": company,
			"currency": currency,
			"lines": len(lines),
			"created": [_created_row(line, doc) for line, doc in created],
			"skipped_duplicates": skipped,
			"submitted": bool(created) and can_submit,
			"basis": basis,
		}
		if drafts:
			result["mode"] = _(
				"MCP Settings allow drafts only: the Bank Transactions are saved as drafts. Submit them in "
				"ERPNext (Accounting > Bank Transaction) before reconciling"
			)
		elif created and not can_submit:
			result["mode"] = _("No permission to submit Bank Transactions: saved as drafts")
		if auto_match:
			result["matched"] = matched
			result["unmatched"] = unmatched
			if match_note:
				result["match_note"] = match_note
		result["next"] = _(
			"Reconcile in Accounting > Bank Reconciliation Tool, or call bank_reconciliation match to pair "
			"the lines with vouchers; for lines not in the books propose entries and ask before posting."
		)
		return None, None, jsonable(result)

	args = {"doctype": "Bank Transaction", "account": account, "lines": len(lines), "auto_match": auto_match}
	return _run(
		"bank_statement_import",
		args,
		work,
		logged_args=args,
		summarize=lambda r: (
			"Bank Transaction",
			None,
			{"created": len(r["created"]), "skipped": len(r["skipped_duplicates"])},
		),
	)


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
			"days, reference as tie-break) and lists book entries missing from the statement and statement lines "
			"missing from the books, each with the party found in its narration, their open invoices, how it was "
			"booked before and the next step (pay this invoice, bill missing, already booked, ask); clear sets clearance dates (a write: needs Allow Write, never in "
			"Drafts Only mode)."
		),
		"inputSchema": schema(
			{
				"action": {"type": "string", "enum": ["entries", "match", "clear"]},
				"account": {
					"type": "string",
					"description": "Bank or cash ledger account (name or part of it); left out, the company's only or default bank account",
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
	"bank_statement_import": {
		"func": bank_statement_import,
		"requires": ["Bank Transaction"],
		"annotations": WRITE_ANNOTATIONS,
		"title": "Bank Statement Import",
		"description": (
			"Import a bank statement's lines as Bank Transactions (credit = deposit, debit = withdrawal) "
			"so ERPNext's Bank Reconciliation Tool can reconcile them. account is the bank's ledger "
			"account, e.g. '1201 - Axis Bank - CF'; a company Bank Account for it must exist (Accounting > "
			"Bank Account), and its account numbers are never shown. Lines already imported (same date, "
			"amount, side and reference or description) are skipped and listed; at most 500 lines. The "
			"transactions are submitted, or saved as drafts in Drafts Only mode. A write: needs Allow "
			"Write. With auto_match true, each new transaction is reconciled to a voucher of exactly the "
			"same amount within 5 days through ERPNext's own reconciliation code; the rest are listed as "
			"unmatched. Returns created, skipped_duplicates, matched, unmatched and a basis."
		),
		"inputSchema": schema(
			{
				"account": {
					"type": "string",
					"description": "Bank ledger account (name or part of it)",
				},
				"statement_lines": {
					"type": "array",
					"maxItems": MAX_LINES,
					"description": "The statement's lines as read from it",
					"items": {
						"type": "object",
						"properties": {
							"date": {"type": "string", "description": "YYYY-MM-DD"},
							"amount": {"type": "number", "description": "positive amount"},
							"type": {
								"type": "string",
								"enum": ["credit", "debit"],
								"description": "credit (money in) or debit (money out)",
							},
							"reference": {
								"type": "string",
								"description": "cheque number or UTR / reference",
							},
							"description": {"type": "string", "description": "the statement's particulars"},
						},
						"required": ["date", "amount", "type"],
					},
				},
				"currency": {"type": "string", "description": "Optional; must be the account's currency"},
				"company": {"type": "string"},
				"auto_match": {
					"type": "boolean",
					"description": "Also reconcile exact-amount matches with existing vouchers",
				},
			},
			["account", "statement_lines"],
		),
	},
}
