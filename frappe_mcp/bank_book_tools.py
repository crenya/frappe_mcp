"""Book the lines of a bank statement in one step, the way an accountant does it.

The planner (settlement.plan_lines) says what each line is; this tool makes the documents: the bill before its
payment, the payment against its invoice, a journal entry for a bank charge. The lines go through the same
guarded functions as single documents (permissions, Drafts Only, the amount limit, MCP tag, audit log), one
line at a time: a line that fails is reported and the others go on. It can be called again with the same lines:
what is already in the books is found and not booked twice, and drafts it left are finished.
"""

import frappe
from frappe import _
from frappe.utils import add_days, flt, getdate

from frappe_mcp import safety
from frappe_mcp.actions import make_document
from frappe_mcp.allocate_tools import allocate_payment
from frappe_mcp.bank_tools import (
	MATCH_DAYS,
	MAX_LINES,
	_bank_account,
	_clear,
	_entries,
	_match,
	_statement_lines,
)
from frappe_mcp.dashboard_tools import _company_for
from frappe_mcp.guards import ToolError, check_write_access, to_tool_error
from frappe_mcp.settlement import INVOICES, _bank_ref, _same_bill, plan_lines
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import WRITE_ANNOTATIONS, create_document, submit_document, update_document

MAX_BOOKED = 100
SAID = (
	"party",
	"bill_no",
	"bill_date",
	"no_bill_number",
	"item_name",
	"ledger",
	"invoice",
	"advance",
	"not_booked",
)


class _Ask(Exception):
	"""The line cannot go on without the user."""


def _ledger(text, company):
	"""The company's ledger account the user named, by its full name or a part of it."""
	if frappe.db.exists("Account", {"name": text, "company": company}):
		return text
	found = frappe.get_list(
		"Account",
		filters={"company": company, "is_group": 0, "disabled": 0, "name": ["like", f"%{text}%"]},
		pluck="name",
		limit_page_length=6,
	)
	if len(found) == 1:
		return found[0]
	if found:
		raise _Ask(_("Which ledger is {0}: {1}?").format(text, ", ".join(found)))
	raise _Ask(_("No ledger account of {0} is called {1}. Which one is it?").format(company, text))


def _cost_center(ledger, company):
	"""The company's default cost center; without one, the one this ledger, or the company, was last booked
	with, else its only one. None leaves it to ERPNext, whose refusal is then reported."""
	default = frappe.get_cached_value("Company", company, "cost_center")
	if default:
		return default
	centers = frappe.get_list(
		"Cost Center",
		filters={"company": company, "is_group": 0, "disabled": 0},
		pluck="name",
		limit_page_length=0,
	)
	if len(centers) < 2:
		return centers[0] if centers else None
	if frappe.has_permission("GL Entry", "read"):
		for account in ({"account": ledger}, {}):
			last = frappe.get_list(
				"GL Entry",
				filters={**account, "company": company, "is_cancelled": 0, "cost_center": ["in", centers]},
				pluck="cost_center",
				order_by="posting_date desc, creation desc",
				limit_page_length=1,
			)
			if last:
				return last[0]
	return None


def _part(doctype, invoice, amount):
	"""The reference rows of a part payment: on an invoice paid by its payment terms, the earliest due first."""
	row = {"reference_doctype": doctype, "reference_name": invoice}
	template = frappe.db.get_value(doctype, invoice, "payment_terms_template")
	if not template or not frappe.db.get_value(
		"Payment Terms Template", template, "allocate_payment_based_on_payment_terms"
	):
		return [{**row, "allocated_amount": amount}]
	rows, left = [], amount
	for term in frappe.get_all(
		"Payment Schedule",
		filters={"parenttype": doctype, "parent": invoice, "outstanding": [">", 0]},
		fields=["payment_term", "outstanding"],
		order_by="due_date asc, idx asc",
	):
		part = flt(min(left, flt(term.outstanding)), 2)
		if part <= 0:
			break
		rows.append({**row, "payment_term": term.payment_term, "allocated_amount": part})
		left = flt(left - part, 2)
	return rows


class _Line:
	"""One statement line on its way into the books."""

	def __init__(self, row, said, account, company, submit):
		self.row, self.said, self.account, self.company = row, said, account, company
		self.submit = submit
		self.amount, self.money_in = abs(row["amount"]), row["amount"] > 0
		self.day = str(row["date"])
		self.ref = _bank_ref(row.get("reference") or "") or self.day
		self.made, self.notes, self.clear = [], [], []

	# ---------------------------------------------------------------- documents

	def _keep(self, doc, bank=False):
		"""Remember a document of this line; submit it when asked."""
		if self.submit and not doc.get("docstatus"):
			entry = self._note(doc["doctype"], doc["name"], 0)
			submit_document(doctype=doc["doctype"], name=doc["name"])
			entry["status"] = "submitted"
		else:
			entry = self._note(doc["doctype"], doc["name"], doc.get("docstatus"))
		if bank and entry["status"] == "submitted":
			self.clear.append({"payment_document": doc["doctype"], "payment_entry": doc["name"]})
		return entry

	def _note(self, doctype, name, docstatus):
		entry = {"doctype": doctype, "name": name, "status": "submitted" if docstatus else "draft"}
		self.made.append(entry)
		return entry

	def pay(self, invoice):
		"""The Payment Entry against an invoice; part of it when the bank line is smaller."""
		doctype = INVOICES["Customer" if self.money_in else "Supplier"][0]
		bill = frappe.db.get_value(
			doctype, invoice, ["docstatus", "outstanding_amount", "company"], as_dict=True
		)
		if not bill or bill.company != self.company:
			raise _Ask(
				_("{0} {1} is not in the books of {2}. Which one is it?").format(
					_(doctype), invoice, self.company
				)
			)
		if bill.docstatus != 1:
			raise _Ask(_("{0} {1} is not submitted, so it cannot be paid yet.").format(_(doctype), invoice))
		if flt(bill.outstanding_amount) <= 0.005:
			raise _Ask(_("{0} {1} is already paid. Which one is this for?").format(_(doctype), invoice))
		values = {
			"posting_date": self.day,
			"paid_to" if self.money_in else "paid_from": self.account,
			"reference_no": self.ref,
			"reference_date": self.day,
		}
		difference = flt(self.amount - flt(bill.outstanding_amount), 2)
		if difference:
			values |= {"paid_amount": self.amount, "received_amount": self.amount}
		if difference < 0:
			values["references"] = _part(doctype, invoice, self.amount)
		out = make_document(
			from_doctype=doctype, from_name=invoice, to_doctype="Payment Entry", values=values, save=True
		)
		self._keep(out["result"], bank=True)
		if difference > 0:
			self.notes.append(
				_("{0} more than {1} was open: the rest is an advance.").format(difference, invoice)
			)

	def advance(self):
		"""A payment with no invoice, because the user said so."""
		if not self.row.get("party_type"):
			raise _Ask(_("Who is this advance for?"))
		from erpnext.accounts.party import get_party_account

		theirs = get_party_account(self.row["party_type"], self.row["party"], self.company)
		doc = create_document(
			doctype="Payment Entry",
			values={
				"payment_type": "Receive" if self.money_in else "Pay",
				"company": self.company,
				"posting_date": self.day,
				"party_type": self.row["party_type"],
				"party": self.row["party"],
				"paid_from": theirs if self.money_in else self.account,
				"paid_to": self.account if self.money_in else theirs,
				"paid_amount": self.amount,
				"received_amount": self.amount,
				"reference_no": self.ref,
				"reference_date": self.day,
			},
		)
		self._keep(doc, bank=True)

	def journal(self, ledger):
		ours, theirs = "debit_in_account_currency", "credit_in_account_currency"
		if not self.money_in:
			ours, theirs = theirs, ours
		center = _cost_center(ledger, self.company)
		against = {"account": ledger, theirs: self.amount}
		if center:
			against["cost_center"] = center
		doc = create_document(
			doctype="Journal Entry",
			values={
				"voucher_type": "Bank Entry",
				"company": self.company,
				"posting_date": self.day,
				"cheque_no": self.ref,
				"cheque_date": self.day,
				"user_remark": (self.row.get("reference") or "").strip(),
				"accounts": [against, {"account": self.account, ours: self.amount}],
			},
		)
		self._keep(doc, bank=True)
		self.notes.append(_("Booked to {0}.").format(ledger))

	def bill(self, draft=None):
		"""The Purchase Invoice of this line, new or the draft found. Its name when it is submitted, else None."""
		said = self.said
		values = {k: said[k] for k in ("bill_no", "bill_date") if said.get(k)}
		if said.get("bill_no"):
			same = _same_bill(
				frappe._dict(
					doctype="Purchase Invoice",
					supplier=self.row["party"],
					bill_no=said["bill_no"],
					name=draft or "",
				)
			).get("same_bill_no")
			if same:
				raise _Ask(
					_(
						"Bill number {0} of this supplier is already in the books as {1} ({2}). Is it the same bill?"
					).format(said["bill_no"], same[0]["name"], same[0]["grand_total"])
				)
		item = {}
		if said.get("item_name"):
			item = {"item_name": said["item_name"], "description": said["item_name"]}
		if said.get("ledger"):
			item["expense_account"] = _ledger(said["ledger"], self.company)
		if draft:
			doc = self._fill(draft, values, item)
		else:
			ledger = item.get("expense_account") or self.row.get("ledger")
			if not ledger:
				raise _Ask(self.row.get("tax_note") or _("Which expense ledger is this bill for?"))
			center = _cost_center(ledger, self.company)
			doc = create_document(
				doctype="Purchase Invoice",
				values={
					"company": self.company,
					"supplier": self.row["party"],
					"posting_date": self.day,
					# the bill equals the bank line to the paisa
					"disable_rounded_total": 1,
					"items": [
						{
							"item_name": _("Purchase"),
							"qty": 1,
							"uom": "Nos",
							"rate": self.amount,
							**item,
							"expense_account": ledger,
							**({"cost_center": center} if center else {}),
						}
					],
					**values,
				},
			)
			self.notes.append(_("Bill booked to {0}, without tax.").format(ledger))
		number = frappe.db.get_value("Purchase Invoice", doc["name"], "bill_no")
		if not number and not said.get("no_bill_number"):
			self._note("Purchase Invoice", doc["name"], 0)
			raise _Ask(
				_(
					"What is the supplier's bill number{0}? The bill {1} stays a draft until then, and is paid after it."
				).format("" if draft or said.get("item_name") else _(" and what was bought"), doc["name"])
			)
		self._keep(doc)
		if not self.submit:
			self.notes.append(_("Its payment is made once the bill is submitted."))
			return None
		return doc["name"]

	def _fill(self, name, values, item):
		"""What the user said, put into the draft bill."""
		doc = frappe.get_doc("Purchase Invoice", name)
		if item and len(doc.items) == 1:
			if doc.items[0].item_code:
				item.pop("item_name", None)
				item.pop("description", None)
			changed = {k: v for k, v in item.items() if doc.items[0].get(k) != v}
			if changed:
				values["items"] = [{"name": doc.items[0].name, **changed}]
		values = {k: v for k, v in values.items() if str(doc.get(k) or "") != str(v)}
		if values:
			update_document(doctype="Purchase Invoice", name=name, values=values, child_tables_mode="append")
		return {"doctype": "Purchase Invoice", "name": name, "docstatus": 0}

	# ---------------------------------------------------------------- the line

	def book(self):
		row, said, step = self.row, self.said, self.row["step"]
		if step == "already_booked":
			return self._found()
		if step == "already_paid_needs_invoice":
			return self._link()
		if said.get("invoice"):
			if (
				frappe.db.get_value("Purchase Invoice", said["invoice"], "docstatus") == 0
				and not self.money_in
			):
				return self._bill_then_pay(said["invoice"])
			return self.pay(said["invoice"])
		if said.get("advance"):
			return self.advance()
		if step == "pay_invoice":
			return self.pay(row["invoice"])
		if step == "submit_then_pay":
			if self.money_in:
				doc = {"doctype": "Sales Invoice", "name": row["invoice"], "docstatus": 0}
				self._keep(doc)
				return self.pay(row["invoice"]) if self.submit else None
			return self._bill_then_pay(row["invoice"])
		if step == "bill_missing":
			return self._bill_then_pay()
		ledger = _ledger(said["ledger"], self.company) if said.get("ledger") else None
		if step in ("bank_charge", "same_as_before"):
			ledger = ledger or row.get("ledger")
		if ledger and step not in ("choose_invoices", "invoice_missing"):
			return self.journal(ledger)
		raise _Ask(self._question(step))

	def _bill_then_pay(self, draft=None):
		name = self.bill(draft)
		if name:
			self.pay(name)

	def _found(self):
		"""A voucher of this amount is there: finish it if it is this line's own draft."""
		row = self.row
		if not row.get("draft"):
			self.notes.append(_("Already in the books as {0}.").format(row["voucher"]))
			return
		field = "reference_no" if row["voucher_type"] == "Payment Entry" else "cheque_no"
		doc = {"doctype": row["voucher_type"], "name": row["voucher"], "docstatus": 0}
		if frappe.db.get_value(row["voucher_type"], row["voucher"], field) != self.ref:
			self._note(row["voucher_type"], row["voucher"], 0)
			raise _Ask(
				_("Draft {0} has the same amount near this date. Is it this payment, or another one?").format(
					row["voucher"]
				)
			)
		self._keep(doc, bank=True)

	def _link(self):
		"""The payment is there with no invoice: find or make the bill, then link the two."""
		row, said = self.row, self.said
		invoice = said.get("invoice") or row.get("invoice")
		if not invoice:
			if self.money_in:
				raise _Ask(
					_("{0} already books this receipt, but no invoice. Which invoice is it for?").format(
						row["voucher"]
					)
				)
			if not (said.get("bill_no") or said.get("no_bill_number") or said.get("item_name")):
				raise _Ask(
					_(
						"{0} already pays this, but the bill is missing. What is its bill number, and what was bought?"
					).format(row["voucher"])
				)
			invoice = self.bill()
			if not invoice:
				return
		if not self.submit:
			self.notes.append(_("{0} is linked to {1} when you post.").format(row["voucher"], invoice))
			return
		allocate_payment(
			action="allocate",
			allocations=[
				{
					"payment_type": "Payment Entry",
					"payment_no": row["voucher"],
					"invoice_type": INVOICES["Customer" if self.money_in else "Supplier"][0],
					"invoice_no": invoice,
				}
			],
		)
		self.notes.append(_("{0} is now linked to {1}.").format(row["voucher"], invoice))

	def _question(self, step):
		who = self.row.get("party_name") or self.row.get("party")
		if step == "choose_invoices":
			return _("Which open invoice of {0} is this for, or is it an advance?").format(who)
		if step == "invoice_missing":
			return _(
				"{0} has no open invoice for this much. Which invoice is missing, or is it an advance?"
			).format(who)
		if step == "refund_or_other":
			return _("Money went the unusual way for {0}. Is it a refund, or for something else?").format(who)
		if step == "employee":
			return _("What was {0} paid for: salary, an advance or an expense claim?").format(who)
		return _("Who is this, and what was it for?")

	def run(self):
		"""{line, result, ...}: never raises for a reason of this line."""
		out = {k: self.row[k] for k in ("line", "date", "amount", "party") if self.row.get(k) is not None}
		try:
			self.book()
			state = {m["status"] for m in self.made}
			out["result"] = "draft" if "draft" in state else "booked" if state or self.submit else "waiting"
			if self.row["step"] == "already_booked" and not self.made:
				out["result"] = "already_booked"
		except _Ask as e:
			out.update({"result": "needs_answer", "question": str(e)})
		except ToolError as e:
			out.update({"result": "failed", "error": str(e)})
		except Exception as e:
			out.update({"result": "failed", "error": str(to_tool_error(e, "book_bank_lines"))})
		if self.made:
			out["documents"] = self.made
		if self.notes:
			out["notes"] = self.notes
		return out


def _set_cleared(account, rows):
	"""Clearance dates of what is on the statement: (how many, why not). The documents stay when it is refused."""
	if not rows:
		return 0, None
	frappe.db.savepoint("mcp_bank_clear")
	try:
		return len(_clear(account, rows)), None
	except Exception as e:
		frappe.db.rollback(save_point="mcp_bank_clear")
		return 0, str(to_tool_error(e, "book_bank_lines"))


def book_bank_lines(*, statement_lines, account=None, company=None, submit=False):
	check_write_access()
	account, company = _bank_account(account, _company_for(company) if company else None)
	lines = _statement_lines(statement_lines)
	if len(lines) > MAX_BOOKED:
		raise ToolError(_("At most {0} statement lines at a time").format(MAX_BOOKED))
	said = {
		line["line"]: {k: raw[k] for k in SAID if raw.get(k) not in (None, "", False)}
		for line, raw in zip(lines, statement_lines, strict=True)
	}
	drafts_only = safety.drafts_only()
	posting = bool(submit) and not drafts_only

	days = [line["date"] for line in lines]
	book = _entries(account, add_days(min(days), -MATCH_DAYS), add_days(max(days), MATCH_DAYS), False)
	paired, missing, _extra = _match(lines, book)
	for line in missing:
		line.update({k: said[line["line"]][k] for k in ("party", "not_booked") if k in said[line["line"]]})
	plan = plan_lines(missing, account, company, {m["payment_entry"] for m in paired})

	done, clear = [], []
	for row in plan["lines"]:
		if said[row["line"]].get("party") and not row.get("party"):
			short = {k: row[k] for k in ("line", "date", "amount")}
			ask = _("No supplier, customer or employee called {0} was found. What is the exact name?")
			done.append(
				{**short, "result": "needs_answer", "question": ask.format(said[row["line"]]["party"])}
			)
			continue
		line = _Line(row, said[row["line"]], account, company, posting)
		done.append(line.run())
		clear += [{**c, "clearance_date": line.day} for c in line.clear]
	for m in paired:
		done.append(
			{
				"line": m["line"],
				"date": m["statement_date"],
				"amount": m["amount"],
				"result": "already_booked",
				"documents": [
					{"doctype": m["payment_document"], "name": m["payment_entry"], "status": "submitted"}
				],
			}
		)
		clear.append({k: m[k] for k in ("payment_document", "payment_entry", "clearance_date")})
	done.sort(key=lambda d: d["line"])

	result = {"account": account, "company": company, "lines": done}
	if posting:
		result["cleared"], problem = _set_cleared(account, clear)
		if problem:
			result["not_cleared"] = problem
	if any(d["result"] == "needs_answer" for d in done):
		result["expense_accounts"] = plan["expense_accounts"]
	if drafts_only:
		result["drafts_only"] = _(
			"This site lets the assistant make drafts only: the user submits these in ERPNext, new bills first. A new "
			"bill's payment is made after that, by booking the same lines again."
		)
	result["next"] = _(
		"Tell the user what was made for each line, with links and the ledger used, and ask the open questions "
		"together in one message. Then call this again with the same lines and the answers filled in: what is "
		"already booked is not booked twice. Do not change these documents one by one."
	)
	return jsonable(result)


BANK_BOOK_TOOLS = {
	"book_bank_lines": {
		"func": book_bank_lines,
		"requires": ["Bank Clearance"],
		"annotations": WRITE_ANNOTATIONS,
		"title": "Book Bank Lines",
		"description": (
			"Book the lines of a bank statement in one call, once the user agrees or has asked for it. For each line "
			"it finds the party and makes what is missing: the supplier's bill first and then its payment, the "
			"payment or receipt against the open invoice of that amount, a journal entry for bank charges or a line "
			"booked the same way before. Lines already in the books are never booked twice, so it can be called "
			"again with the same lines and more answers. submit true posts the documents and sets their clearance "
			"dates, and those of the matched vouchers; otherwise they are left as drafts. Returns per line what was "
			"made or the question that is still open. Needs Allow Write; drafts only in Drafts Only mode."
		),
		"inputSchema": schema(
			{
				"statement_lines": {
					"type": "array",
					"maxItems": MAX_BOOKED,
					"description": "The lines to book, as read from the statement, with what the user said about each",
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
							"reference": {"type": "string", "description": "the full narration"},
							"party": {
								"type": "string",
								"description": "who it is, when the user said so or the narration does not",
							},
							"bill_no": {
								"type": "string",
								"description": "the supplier's bill number as the user or the bill gives it; never the bank's reference",
							},
							"bill_date": {
								"type": "string",
								"description": "YYYY-MM-DD, only when the user or the bill gives it; never the bank line's date",
							},
							"no_bill_number": {
								"type": "boolean",
								"description": "true only when the user says the bill has no number",
							},
							"item_name": {
								"type": "string",
								"description": "what was bought, as the user said",
							},
							"ledger": {
								"type": "string",
								"description": "the ledger account to book it to, when the user named one or agreed to it",
							},
							"invoice": {
								"type": "string",
								"description": "the invoice it settles, when the user chose one",
							},
							"advance": {
								"type": "boolean",
								"description": "true only when the user says it is an advance",
							},
							"not_booked": {
								"type": "boolean",
								"description": "true when the user says the voucher found is another payment",
							},
						},
						"required": ["date", "amount", "type"],
					},
				},
				"account": {
					"type": "string",
					"description": "Bank ledger account (name or part of it); left out, the company's only or default one",
				},
				"company": {"type": "string"},
				"submit": {
					"type": "boolean",
					"description": "true when the user asked to book, post or pay them; false for drafts to look at first",
				},
			},
			["statement_lines"],
		),
	},
}
