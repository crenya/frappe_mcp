"""Which bill does this money settle? What an accountant checks before booking a bank line or a payment.

Money paid to a supplier settles a Purchase Invoice and money from a customer settles a Sales Invoice; a
Payment Entry with no invoice behind it only leaves an advance and an expense or income never booked.

- plan_lines: for each statement line missing from the books, who it is (from the narration), their open
  invoices, whether it is already booked, how the same narration was booked before, and the next step.
- settlement_note: after a payment or an invoice is saved, the other side that is waiting for it.

Everything is read as the session user through frappe.get_list.
"""

import re

import frappe
from frappe import _
from frappe.utils import add_days, cint, date_diff, flt, getdate

INVOICES = {
	"Supplier": ("Purchase Invoice", "supplier"),
	"Customer": ("Sales Invoice", "customer"),
}
MAX_PARTIES = 20_000
MAX_INVOICES = 10
SHOWN_INVOICES = 5
BOOKED_DAYS = 45
DRAFT_DAYS = 5
HISTORY_DAYS = 400
HISTORY_ROWS = 3000
MIN_NAME = 5
# legal forms and bank words say nothing about who the party is
NOISE = {
	"PRIVATE", "PVT", "LIMITED", "LTD", "LLP", "LLC", "INC", "CO", "COMPANY", "CORP", "WLL", "EST", "THE", "AND", "M", "S", "MS",
}  # fmt: skip
CHANNELS = {
	"NEFT", "RTGS", "IMPS", "UPI", "INB", "MOB", "POS", "ATM", "ACH", "ECS", "NACH", "CHQ", "CHEQUE", "TRANSFER", "TRF",
	"PAYMENT", "PAID", "FROM", "TO", "BY", "BANK", "BRANCH", "INDIA", "REF", "TXN", "IFT", "TPFT", "P2A", "P2M", "CR", "DR",
}  # fmt: skip


# words of a line that is the bank's own charge
CHARGES = {"CHARGE", "CHARGES", "CHRG", "CHRGS", "CHGS", "CHG", "FEE", "FEES", "COMMISSION"}
MAX_ACCOUNTS = 60


def _words(text):
	return re.findall(r"[^\W_]+", (text or "").upper())


def _compact(text):
	"""A name with spaces, punctuation and legal forms removed: 'S K Electronics Pvt. Ltd.' -> SKELECTRONICS."""
	words = _words(text)
	while len(words) > 1 and words[-1] in NOISE:
		words.pop()
	return "".join(words)


def _parties():
	"""[(party_type, name, display name, compact name)] the user may read, not disabled."""
	out = []
	for doctype, title, active in (
		("Supplier", "supplier_name", {"disabled": 0}),
		("Customer", "customer_name", {"disabled": 0}),
		("Employee", "employee_name", {"status": "Active"}),
	):
		if not frappe.db.exists("DocType", doctype) or not frappe.has_permission(doctype, "read"):
			continue
		for row in frappe.get_list(
			doctype, filters=active, fields=["name", title], limit_page_length=MAX_PARTIES
		):
			compact = _compact(row.get(title) or row.name)
			if len(compact) >= MIN_NAME:
				out.append((doctype, row.name, row.get(title) or row.name, compact))
	return out


def _find_party(narration, money_in, parties, own):
	"""(best, others): the party whose name the narration holds. Banks cut long names short, so a piece
	of the narration that begins a party's name counts too."""
	whole = "".join(_words(narration))
	pieces = [
		p
		for p in ("".join(_words(piece)) for piece in re.split(r"[/|:;*,\-]+", narration or ""))
		if len(p) >= 8 and not any(c.isdigit() for c in p)
	]
	likely = ("Customer",) if money_in else ("Supplier", "Employee")
	found = []
	for doctype, name, title, compact in parties:
		if compact == own:
			continue
		if compact in whole:
			length = len(compact)
		else:
			length = max((len(p) for p in pieces if compact.startswith(p)), default=0)
		if length:
			# the counterparty before its bank ("S K ELECTRONICS / KERALA GRAMEENA BANK")
			found.append((not compact.endswith("BANK"), doctype in likely, length, doctype, name, title))
	if not found:
		return None, []
	found.sort(key=lambda f: f[:3], reverse=True)
	best = [f for f in found if f[:3] == found[0][:3]]
	rows = [{"party_type": f[3], "party": f[4], "party_name": f[5]} for f in found[:5]]
	return (rows[0], rows[1:]) if len(best) == 1 else (None, rows)


def _open_invoices(party_type, party, company):
	doctype, field = INVOICES[party_type]
	if not frappe.has_permission(doctype, "read"):
		return []
	rows = frappe.get_list(
		doctype,
		filters={
			field: party,
			"company": company,
			"docstatus": ["<", 2],
			"is_return": 0,
		},
		or_filters=[["outstanding_amount", ">", 0.005], ["docstatus", "=", 0]],
		fields=["name", "posting_date", "docstatus", "outstanding_amount", "grand_total", "currency"]
		+ (["bill_no"] if doctype == "Purchase Invoice" else []),
		order_by="posting_date asc",
		limit_page_length=200,
	)
	return [
		{
			"doctype": doctype,
			"name": r.name,
			"posting_date": r.posting_date,
			"outstanding": flt(r.outstanding_amount if r.docstatus else r.grand_total, 2),
			"currency": r.currency,
			"draft": r.docstatus == 0,
			**({"bill_no": r.bill_no} if r.get("bill_no") else {}),
		}
		for r in rows
	]


def _last_bill(party, company):
	"""The supplier's latest bill, to book the next one the same way."""
	last = frappe.get_list(
		"Purchase Invoice",
		filters={"supplier": party, "company": company, "docstatus": 1, "is_return": 0},
		fields=["name", "posting_date", "grand_total", "taxes_and_charges", "total_taxes_and_charges"],
		order_by="posting_date desc, creation desc",
		limit_page_length=1,
	)
	if not last:
		return None
	items = frappe.get_all(
		"Purchase Invoice Item",
		filters={"parent": last[0].name, "parenttype": "Purchase Invoice"},
		fields=["item_code", "item_name", "rate", "expense_account"],
		order_by="idx asc",
		limit_page_length=5,
	)
	return {**last[0], "items": items}


def _still_this_line(vouchers, line, taken):
	"""Without the vouchers another line has, or that were cleared with another bank line; nearest date first."""
	left = [
		v
		for v in vouchers
		if v.name not in taken and (not v.clearance_date or getdate(v.clearance_date) == line["date"])
	]
	return sorted(left, key=lambda v: abs(date_diff(v.posting_date, line["date"])))


def _booked(line, party, company, taken=()):
	"""Payments of the same party and amount near the date: the line may already be in the books."""
	if not frappe.has_permission("Payment Entry", "read"):
		return []
	rows = frappe.get_list(
		"Payment Entry",
		filters=[
			["party_type", "=", party["party_type"]],
			["party", "=", party["party"]],
			["company", "=", company],
			["docstatus", "<", 2],
			# v15 reads "between" as dates, also on an amount
			["paid_amount", ">", abs(line["amount"]) - 0.005],
			["paid_amount", "<", abs(line["amount"]) + 0.005],
			["posting_date", ">=", add_days(line["date"], -BOOKED_DAYS)],
			["posting_date", "<=", add_days(line["date"], BOOKED_DAYS)],
		],
		fields=["name", "posting_date", "docstatus", "unallocated_amount", "reference_no", "clearance_date"],
		order_by="posting_date asc",
		limit_page_length=20,
	)
	return _still_this_line([v.update({"doctype": "Payment Entry"}) for v in rows], line, taken)


def _on_account(line, account, party, taken=()):
	"""Drafts, or vouchers cleared on the line's own date, that move this amount on the bank account. The
	uncleared submitted ones are paired with the statement before this. With a party, only its journals."""
	amount, out = abs(line["amount"]), []
	near = [
		["posting_date", ">=", add_days(line["date"], -DRAFT_DAYS)],
		["posting_date", "<=", add_days(line["date"], DRAFT_DAYS)],
		["docstatus", "<", 2],
	]
	if frappe.has_permission("Journal Entry", "read"):
		side = "debit_in_account_currency" if line["amount"] > 0 else "credit_in_account_currency"
		rows = frappe.get_all(
			"Journal Entry Account",
			filters=[
				["parenttype", "=", "Journal Entry"],
				["account", "=", account],
				["docstatus", "<", 2],
				[side, ">", amount - 0.005],
				[side, "<", amount + 0.005],
			],
			pluck="parent",
			limit_page_length=0,
		)
		if rows and party:
			rows = frappe.get_all(
				"Journal Entry Account",
				filters={"parent": ["in", rows], "party_type": party["party_type"], "party": party["party"]},
				pluck="parent",
				limit_page_length=0,
			)
		if rows:
			out += [
				v.update({"doctype": "Journal Entry", "reference_no": v.cheque_no})
				for v in frappe.get_list(
					"Journal Entry",
					filters=[["name", "in", list(set(rows))], *near],
					fields=["name", "posting_date", "docstatus", "cheque_no", "clearance_date"],
					limit_page_length=20,
				)
			]
	if not party and frappe.has_permission("Payment Entry", "read"):
		field, paid = ("paid_to", "received_amount") if line["amount"] > 0 else ("paid_from", "paid_amount")
		out += [
			v.update({"doctype": "Payment Entry"})
			for v in frappe.get_list(
				"Payment Entry",
				filters=[
					[field, "=", account],
					[paid, ">", amount - 0.005],
					[paid, "<", amount + 0.005],
					*near,
				],
				fields=["name", "posting_date", "docstatus", "reference_no", "clearance_date"],
				limit_page_length=20,
			)
		]
	return _still_this_line([v for v in out if v.docstatus == 0 or v.clearance_date], line, taken)


def _signature(text):
	"""The words of a narration that repeat from month to month."""
	return {w for w in _words(text) if len(w) > 2 and not any(c.isdigit() for c in w)} - CHANNELS - NOISE


def _history(account, until):
	"""Earlier vouchers of the bank account with the words of their remarks."""
	if not frappe.has_permission("GL Entry", "read"):
		return []
	rows = frappe.get_list(
		"GL Entry",
		filters={
			"account": account,
			"is_cancelled": 0,
			"posting_date": ["between", [add_days(until, -HISTORY_DAYS), until]],
		},
		fields=["voucher_type", "voucher_no", "posting_date", "debit", "credit", "against", "remarks"],
		order_by="posting_date desc",
		limit_page_length=HISTORY_ROWS,
	)
	# v16 can leave a journal's remark out of the ledger row, so it is read from the entry itself
	journals = list({r.voucher_no for r in rows if r.voucher_type == "Journal Entry" and not r.remarks})
	said = {}
	if journals and frappe.has_permission("Journal Entry", "read"):
		for je in frappe.get_list(
			"Journal Entry",
			filters={"name": ["in", journals]},
			fields=["name", "user_remark", "remark", "title"],
			limit_page_length=0,
		):
			said[je.name] = " ".join(t for t in (je.user_remark, je.remark, je.title) if t)
	return [(r, _signature(r.remarks or said.get(r.voucher_no))) for r in rows]


def _before(line, words, history):
	"""The latest voucher in the same direction whose remarks share most of this narration's words."""
	if not words:
		return None
	best, score = None, 0.0
	for row, theirs in history:
		if not theirs or (flt(row.debit) > flt(row.credit)) != (line["amount"] > 0):
			continue
		common = len(words & theirs) / len(words)
		if common > score:
			best, score = row, common
	if score < 0.6:
		return None
	return {
		"voucher_type": best.voucher_type,
		"voucher_no": best.voucher_no,
		"posting_date": best.posting_date,
		"against": best.against,
		"amount": flt(flt(best.debit) - flt(best.credit), 2),
	}


STEPS = {
	"already_booked": "voucher already books this payment: do not book it again (a draft only needs submitting).",
	"already_paid_needs_invoice": (
		"voucher books this payment but settles no invoice. Do not book it again: find the invoice, or make it "
		"like the party's last_bill, and allocate the voucher to it."
	),
	"pay_invoice": "It settles the invoice named: a Payment Entry against it.",
	"submit_then_pay": "The invoice named is a draft of this amount: it is submitted, then paid.",
	"choose_invoices": (
		"No open invoice is exactly this amount (see the party's open_invoices). Suggest the oldest first, as a "
		"payment on account, or a missing invoice, and let the user confirm."
	),
	"bill_missing": (
		"The bill is missing from the books: the party's open bills, if any (open_invoices), come to less than was "
		"paid. Say so, and ask only for the bill number and what was bought. The Purchase Invoice comes first, "
		"then the payment against it. A payment alone only if the user says it is an advance."
	),
	"bank_charge": "The bank's own charge: a Journal Entry to the ledger named. Do not ask, only say which.",
	"invoice_missing": (
		"The customer's open Sales Invoices, if any (open_invoices), come to less than was received: ask whether one "
		"is missing or this is an advance."
	),
	"refund_or_other": "Money went the unusual way for this party: a refund or a return? Ask.",
	"employee": "Paid to an employee: look for the open salary, advance or expense claim, else ask.",
	"same_as_before": "Booked before as the voucher named: propose the same accounts.",
	"ask": "The books do not say who or what this is: ask, and do not guess an account.",
}


def _voucher(v):
	return {"voucher_type": v.doctype, "voucher": v.name, **({"draft": True} if v.docstatus == 0 else {})}


def _step(line, party, invoices, booked):
	"""{step, invoice or voucher}: what an accountant would do next with this line."""
	amount = abs(line["amount"])
	exact = [i for i in invoices if abs(i["outstanding"] - amount) < 0.005]
	if booked:
		loose = flt(booked[0].unallocated_amount) > 0.005 and booked[0].docstatus == 1
		bill = next((i["name"] for i in exact if not i["draft"]), None) if loose else None
		return {
			"step": "already_paid_needs_invoice" if loose else "already_booked",
			**_voucher(booked[0]),
			**({"invoice": bill} if bill else {}),
		}
	if exact:
		inv = min(exact, key=lambda i: (i["draft"], abs(date_diff(i["posting_date"], line["date"]))))
		return {"step": "submit_then_pay" if inv["draft"] else "pay_invoice", "invoice": inv["name"]}
	if sum(i["outstanding"] for i in invoices) > amount:
		return {"step": "choose_invoices"}
	return {"step": "bill_missing" if party["party_type"] == "Supplier" else "invoice_missing"}


def _expense_accounts(company):
	"""The company's expense ledgers a bill or a charge may go to (not stock or depreciation ones)."""
	if not frappe.has_permission("Account", "read"):
		return []
	rows = frappe.get_list(
		"Account",
		filters={"company": company, "root_type": "Expense", "is_group": 0, "disabled": 0},
		fields=["name", "account_name", "account_type"],
		order_by="name asc",
		limit_page_length=500,
	)
	return [
		r for r in rows if (r.account_type or "") in ("", "Expense Account", "Indirect Expense", "Chargeable")
	]


def _suggest(accounts, *wanted):
	"""The first account whose name holds the words of the first wanted phrase that any account has."""
	for phrase in wanted:
		for row in accounts:
			if all(w in (row.account_name or "").lower() for w in phrase.split()):
				return row.name
	return None


def _bank_ref(text):
	"""The transaction number in a narration: its longest piece with digits, else its words."""
	numbers = [w for w in re.findall(r"[A-Za-z0-9]+", text) if sum(c.isdigit() for c in w) >= 4]
	return (max(numbers, key=len) if numbers else text.strip())[:140]


def _tax_expected(supplier, last_bill):
	"""True when this supplier's bills carry tax: the last one did, or it is a registered dealer."""
	if last_bill:
		return bool(flt(last_bill["total_taxes_and_charges"]))
	meta = frappe.get_meta("Supplier")
	fields = [f for f in ("tax_id", "gstin", "gst_category") if meta.has_field(f)]
	row = frappe.db.get_value("Supplier", supplier, fields, as_dict=True) if fields else None
	if not row:
		return False
	if row.get("gst_category"):
		return row.gst_category not in ("Unregistered", "Registered Composition")
	return bool(row.get("tax_id") or row.get("gstin"))


def _will_book(row, last_bill, accounts):
	"""{will_book: the documents this line needs, ledger: the account of its cost}, or {} when the books do not
	say enough to make them."""
	step = row["step"]
	if step == "pay_invoice":
		return {"will_book": ["Payment Entry"]}
	if step == "submit_then_pay":
		return {"will_book": ["Payment Entry"]}
	if step == "bank_charge":
		ledger = _suggest(accounts, "bank charge", "bank fee", "financ", "administrative", "miscellaneous")
		return {"will_book": ["Journal Entry"], "ledger": ledger} if ledger else {}
	if step == "same_as_before":
		before = row["booked_before_as"]
		if before["voucher_type"] == "Journal Entry" and frappe.db.exists("Account", before["against"]):
			kind = frappe.db.get_value("Account", before["against"], "account_type")
			if kind not in ("Receivable", "Payable"):
				return {"will_book": ["Journal Entry"], "ledger": before["against"]}
		return {}
	paid = step == "already_paid_needs_invoice" and row["party_type"] == "Supplier" and not row.get("invoice")
	if step != "bill_missing" and not paid:
		return {}
	if _tax_expected(row["party"], last_bill):
		return {"tax_note": _("This supplier's bills carry tax: the bill's own tax is needed to book it.")}
	used = {i.expense_account for i in (last_bill or {}).get("items", [])} & {a.name for a in accounts}
	ledger = next(iter(sorted(used)), None) or _suggest(accounts, "miscellaneous", "office", "administrative")
	documents = ["Purchase Invoice"] if paid else ["Purchase Invoice", "Payment Entry"]
	return {"will_book": documents, "ledger": ledger} if ledger else {}


def plan_lines(lines, account, company, taken=()):
	"""What is known about each unmatched statement line and its next step. Changes nothing. A line may carry
	what the user said: party (who it is) and not_booked (the voucher found is another payment). `taken` are
	the vouchers paired with other lines; one voucher or invoice is never given to two lines.

	Returns {lines, parties, steps}: a party's open invoices and last bill are given once, and each step is
	explained once, so that a month's statement fits in one answer to the assistant."""
	if not lines:
		return {"lines": [], "parties": [], "steps": {}, "expense_accounts": []}
	known = _parties()
	own = _compact(company)
	history = _history(account, max(line["date"] for line in lines))
	accounts = _expense_accounts(company)
	invoices, parties, out, taken = {}, {}, [], set(taken)
	for line in lines:
		text = f"{line.get('reference') or ''} {line.get('description') or ''}"
		party, others = _find_party(line.get("party") or text, line["amount"] > 0, known, own)
		row = {k: v for k, v in line.items() if k not in ("party", "not_booked")}
		there = [] if line.get("not_booked") else _on_account(line, account, party, taken)
		before = _before(line, _signature(text), history)
		if party:
			row.update({k: party[k] for k in ("party_type", "party")})
			if party["party_name"] != party["party"]:
				row["party_name"] = party["party_name"]
		if party and party["party_type"] in INVOICES:
			key = (party["party_type"], party["party"])
			if key not in invoices:
				invoices[key] = _open_invoices(*key, company)
			if (party["party_type"] == "Customer") != (line["amount"] > 0):
				row["step"] = "refund_or_other"
			else:
				booked = [] if line.get("not_booked") else _booked(line, party, company, taken)
				row.update(_step(line, party, invoices[key], booked or there))
				if row.get("invoice"):
					invoices[key] = [i for i in invoices[key] if i["name"] != row["invoice"]]
				entry = parties.setdefault(key, {"party_type": key[0], "party": key[1]})
				short = (
					row["step"] in ("choose_invoices", "bill_missing", "invoice_missing") and invoices[key]
				)
				if short and "open_invoices" not in entry:
					entry["open_count"] = len(invoices[key])
					entry["open_total"] = flt(sum(i["outstanding"] for i in invoices[key]), 2)
					entry["open_invoices"] = [
						{k: i[k] for k in ("name", "posting_date", "outstanding", "draft") if i[k]}
						for i in invoices[key][:SHOWN_INVOICES]
					]
				if (
					row["step"] in ("bill_missing", "already_paid_needs_invoice")
					and key[0] == "Supplier"
					and "last_bill" not in entry
				):
					entry["last_bill"] = _last_bill(key[1], company)
		elif there:
			row.update({"step": "already_booked", **_voucher(there[0])})
		elif party:
			row["step"] = "employee"
		elif before:
			row["step"] = "same_as_before"
		elif line["amount"] < 0 and not others and set(_words(text)) & CHARGES:
			row["step"] = "bank_charge"
		else:
			row["step"] = "ask"
		if before and row["step"] in ("same_as_before", "ask", "employee", "refund_or_other"):
			row["booked_before_as"] = before
		if others and not party:
			row["could_be"] = [f"{o['party_type']} {o['party']}" for o in others]
		about = parties.get((row.get("party_type"), row.get("party"))) or {}
		row.update(_will_book(row, about.get("last_bill"), accounts))
		if row.get("voucher"):
			taken.add(row["voucher"])
		out.append(row)
	used = {r["step"] for r in out}
	choose = used & {"bill_missing", "bank_charge", "ask", "already_paid_needs_invoice"}
	return {
		"lines": out,
		"parties": [p for p in parties.values() if len(p) > 2],
		"steps": {k: _(v) for k, v in STEPS.items() if k in used},
		"expense_accounts": [a.name for a in accounts[:MAX_ACCOUNTS]] if choose else [],
	}


def settlement_note(doc):
	"""After a payment or invoice is saved: the other side waiting for it. None when there is nothing to say;
	never raises (the document is already saved)."""
	messages = list(frappe.local.message_log)
	try:
		if doc.doctype == "Payment Entry":
			return _payment_note(doc)
		if doc.doctype in ("Purchase Invoice", "Sales Invoice"):
			return _invoice_note(doc)
	except Exception:
		frappe.log_error(title="frappe_mcp settlement note")
	finally:
		frappe.local.message_log = messages
	return None


def _payment_note(doc):
	if doc.party_type not in INVOICES or flt(doc.unallocated_amount) <= 0.005:
		return None
	if (doc.party_type == "Supplier") != (doc.payment_type == "Pay"):
		return None
	doctype = INVOICES[doc.party_type][0]
	invoices = _open_invoices(doc.party_type, doc.party, doc.company)
	note = {
		"unallocated": flt(doc.unallocated_amount, 2),
		"note": _(
			"This payment settles no invoice for that amount, so it is only an advance. If it pays a bill, link "
			"it to the {0} below, or book the missing {0} first. Leave it as an advance only if the user said so."
		).format(_(doctype)),
	}
	if invoices:
		note["open_invoices"] = [
			{**i, "posting_date": str(i["posting_date"])} for i in invoices[:MAX_INVOICES]
		]
	return note


def _invoice_note(doc):
	"""The same bill booked twice, and payments already waiting for this invoice."""
	note = _same_bill(doc) | (_waiting_payments(doc) or {})
	return note or None


def _same_bill(doc):
	"""ERPNext refuses a supplier's bill number used before only when Accounts Settings say so."""
	if doc.doctype != "Purchase Invoice" or not doc.bill_no or cint(doc.is_return):
		return {}
	same = frappe.get_list(
		"Purchase Invoice",
		filters={
			"supplier": doc.supplier,
			"bill_no": doc.bill_no,
			"docstatus": ["<", 2],
			"is_return": 0,
			"name": ["not in", [doc.name, doc.amended_from or ""]],
		},
		fields=["name", "posting_date", "grand_total", "docstatus"],
		limit_page_length=3,
	)
	if not same:
		return {}
	return {
		"same_bill_no": [{**r, "posting_date": str(r.posting_date)} for r in same],
		"duplicate_note": _(
			"This supplier's bill number is already in the books. Unless the user says these are two bills, this "
			"new one is a duplicate: say so, and delete it if it is still a draft."
		),
	}


def _waiting_payments(doc):
	if cint(doc.is_return) or (doc.docstatus == 1 and flt(doc.outstanding_amount) <= 0.005):
		return None
	from frappe_mcp.explain_tools import _unallocated

	party_type = "Supplier" if doc.doctype == "Purchase Invoice" else "Customer"
	account = doc.credit_to if party_type == "Supplier" else doc.debit_to
	if not frappe.has_permission("Payment Ledger Entry", "read"):
		return None
	waiting = _unallocated(party_type, doc.get(INVOICES[party_type][1]), account, doc.company)
	waiting = [w for w in waiting if w["voucher_no"] != doc.name]
	if not waiting:
		return None
	total = flt(doc.outstanding_amount if doc.docstatus else doc.rounded_total or doc.grand_total)
	waiting.sort(key=lambda w: abs(w["unallocated"] - total))
	return {
		"unallocated_payments": waiting[:MAX_INVOICES],
		"note": _(
			"This party already has payments that settle no invoice (closest amount first). If one of them paid "
			"this invoice, submit the invoice and link them with allocate_payment; do not make a second payment "
			"and do not cancel the first."
		),
	}
