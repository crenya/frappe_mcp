"""Why a submitted document cannot be cancelled, checked against everything that blocks a cancel.

explain_cannot_cancel: "why can't I cancel this invoice?", "cancel button not working", "it says linked with
...". A cancel is refused when: later submitted documents point at it (they are cancelled first, newest
first), payments are linked to an invoice and Accounts Settings does not unlink them, the posting date is in
a closed Accounting Period, before the last Period Closing Voucher or on / before the frozen accounts date,
an India e-Invoice is older than 24 hours, cancelling would take stock below zero, or the user's role cannot
cancel. Nothing is cancelled here.
"""

import frappe
from frappe import _
from frappe.utils import add_to_date, flt, get_datetime, getdate

from frappe_mcp.guards import ToolError, check_doctype, is_blocked
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.valuation_tools import _q
from frappe_mcp.write_tools import READ_ANNOTATIONS

# ledgers and reposts are reversed by the cancel itself, never block it
LEDGER_DOCTYPES = {
	"GL Entry",
	"Stock Ledger Entry",
	"Payment Ledger Entry",
	"Advance Payment Ledger Entry",
	"Repost Item Valuation",
	"Repost Payment Ledger",
	"Repost Accounting Ledger",
	"Serial and Batch Bundle",
	"Unreconcile Payment",
	"Unreconcile Payment Entries",
	"Process Deferred Accounting",
	"Transaction Deletion Record",
	"Bank Transaction",
}
PAYMENTS = {"Payment Entry", "Journal Entry"}
INVOICES = {"Sales Invoice", "Purchase Invoice", "POS Invoice"}
MAX_SHOWN = 15


def _slug(doctype):
	return frappe.scrub(doctype).replace("_", "-")


def _date(doc):
	return getdate(doc.get("posting_date") or doc.get("transaction_date") or doc.get("creation"))


def _cancel_roles(doctype):
	table = "Custom DocPerm" if frappe.db.exists("Custom DocPerm", {"parent": doctype}) else "DocPerm"
	return sorted(
		set(frappe.get_all(table, filters={"parent": doctype, "cancel": 1, "permlevel": 0}, pluck="role"))
	)


def _linked(doctype, name):
	from frappe.desk.form.linked_with import get_submitted_linked_docs

	try:
		docs = get_submitted_linked_docs(doctype, name).get("docs") or []
	except frappe.PermissionError:
		frappe.clear_last_message()
		return []
	return [d for d in docs if d["doctype"] not in LEDGER_DOCTYPES]


def _closed_period(doc, doctype, date):
	if not frappe.db.exists("DocType", "Accounting Period"):
		return None
	filters = [
		["company", "=", doc.get("company")],
		["start_date", "<=", date],
		["end_date", ">=", date],
		["Closed Document", "document_type", "=", doctype],
		["Closed Document", "closed", "=", 1],
	]
	meta = frappe.get_meta("Accounting Period")
	if meta.has_field("disabled"):
		filters.append(["disabled", "=", 0])
	fields = ["name", "start_date", "end_date"] + (
		["exempted_role"] if meta.has_field("exempted_role") else []
	)
	rows = frappe.get_all("Accounting Period", filters=filters, fields=fields, limit=1)
	if not rows:
		return None
	row = rows[0]
	if row.get("exempted_role") and row.exempted_role in frappe.get_roles():
		return None
	return row


def _frozen(company):
	"""(frozen up to date, role that may still post) from Company (v16) or Accounts Settings (v15)."""
	if frappe.get_meta("Company").has_field("accounts_frozen_till_date"):
		row = frappe.get_cached_value(
			"Company", company, ["accounts_frozen_till_date", "role_allowed_for_frozen_entries"], as_dict=True
		)
		return row.accounts_frozen_till_date, row.role_allowed_for_frozen_entries
	return (
		frappe.db.get_single_value("Accounts Settings", "acc_frozen_upto"),
		frappe.db.get_single_value("Accounts Settings", "frozen_accounts_modifier"),
	)


def _negative_stock(doctype, name):
	"""Items this document brought in that are no longer all in the warehouse."""
	if not frappe.db.exists("DocType", "Stock Ledger Entry"):
		return []
	rows = frappe.get_all(
		"Stock Ledger Entry",
		filters={"voucher_type": doctype, "voucher_no": name, "is_cancelled": 0, "actual_qty": [">", 0]},
		fields=["item_code", "warehouse", "actual_qty"],
	)
	if not rows or frappe.db.get_single_value("Stock Settings", "allow_negative_stock"):
		return []
	incoming = {}
	for r in rows:
		incoming[(r.item_code, r.warehouse)] = incoming.get((r.item_code, r.warehouse), 0.0) + flt(
			r.actual_qty
		)
	short = []
	for (item, warehouse), qty in incoming.items():
		if frappe.get_cached_value("Item", item, "allow_negative_stock"):
			continue
		now = flt(frappe.db.get_value("Bin", {"item_code": item, "warehouse": warehouse}, "actual_qty"))
		if now < qty - 1e-9:
			short.append({"item_code": item, "warehouse": warehouse, "received": qty, "in_stock": now})
	return short


def explain_cannot_cancel(*, doctype, name):
	check_doctype(doctype)
	meta = frappe.get_meta(doctype)
	if not meta.is_submittable:
		raise ToolError(_("{0} is not a submittable DocType: it has no cancel").format(doctype))
	if not frappe.db.exists(doctype, name):
		raise ToolError(_("{0} {1} not found").format(doctype, name))
	if not frappe.has_permission(doctype, "read", name):
		raise ToolError(_("No permission to read {0} {1}").format(doctype, name))
	doc = frappe.get_doc(doctype, name)
	link = f"/app/{_slug(doctype)}/{name}"
	if doc.docstatus != 1:
		state = (
			_("a draft: there is nothing to cancel, delete it or submit it")
			if doc.docstatus == 0
			else _("already cancelled")
		)
		return jsonable(
			{
				"doctype": doctype,
				"name": name,
				"docstatus": doc.docstatus,
				"can_cancel": False,
				"causes": [
					{"cause": "not_submitted", "detail": _("{0} {1} is {2}.").format(doctype, name, state)}
				],
				"check_in_erpnext": {"document": link},
			}
		)

	date = _date(doc)
	company = doc.get("company")
	posts_gl = bool(
		frappe.db.exists("DocType", "GL Entry")
		and frappe.db.exists("GL Entry", {"voucher_type": doctype, "voucher_no": name, "is_cancelled": 0})
	)
	causes, notes = [], []

	if not frappe.has_permission(doctype, "cancel", name):
		roles = _cancel_roles(doctype)
		causes.append(
			{
				"cause": "no_cancel_permission",
				"detail": _("Your role cannot cancel {0}. Roles that can: {1}.").format(
					doctype, ", ".join(roles) or _("none")
				),
			}
		)

	linked = _linked(doctype, name)
	unlink = False
	if doctype in INVOICES:
		unlink = bool(
			frappe.db.get_single_value("Accounts Settings", "unlink_payment_on_cancellation_of_invoice")
		)
	elif doctype in ("Sales Order", "Purchase Order"):
		unlink = bool(
			frappe.db.get_single_value("Accounts Settings", "unlink_advance_payment_on_cancelation_of_order")
		)
	if doctype in INVOICES and frappe.db.exists("DocType", "Payment Ledger Entry"):
		# payments reference the invoice through a Dynamic Link, which the linked-documents tree does not follow
		seen = {(d["doctype"], d["name"]) for d in linked}
		for r in frappe.get_all(
			"Payment Ledger Entry",
			filters={
				"against_voucher_type": doctype,
				"against_voucher_no": name,
				"voucher_no": ["!=", name],
				"delinked": 0,
			},
			fields=["voucher_type", "voucher_no"],
			distinct=True,
			limit=50,
		):
			if (r.voucher_type, r.voucher_no) not in seen:
				seen.add((r.voucher_type, r.voucher_no))
				linked.append({"doctype": r.voucher_type, "name": r.voucher_no})
	payments = [d for d in linked if d["doctype"] in PAYMENTS]
	later = [d for d in linked if d["doctype"] not in PAYMENTS or not unlink]
	if payments and unlink:
		notes.append(
			_("{0} payment(s) are linked; Accounts Settings unlinks them on cancel: {1}.").format(
				len(payments), ", ".join(d["name"] for d in payments[:MAX_SHOWN])
			)
		)
	if later:
		shown = [
			{"doctype": d["doctype"], "name": d["name"] if not is_blocked(d["doctype"]) else _("(hidden)")}
			for d in later
		]
		counts = {}
		for d in later:
			counts[d["doctype"]] = counts.get(d["doctype"], 0) + 1
		detail = _(
			"Submitted documents made from it must be cancelled first, newest first: {0}. In the desk, Cancel "
			"offers to cancel them all together."
		).format("; ".join(f"{d['doctype']} {d['name']}" for d in shown[:MAX_SHOWN]))
		if payments and not unlink:
			detail += " " + _(
				'Payments stay linked because Accounts Settings > "Unlink Payment on Cancellation of Invoice" is '
				"off: turn it on to cancel the invoice and keep the payments as advances."
			)
		causes.append(
			{"cause": "linked_documents", "detail": detail, "documents": shown[:MAX_SHOWN], "counts": counts}
		)

	if posts_gl:
		period = _closed_period(doc, doctype, date)
		if period:
			causes.append(
				{
					"cause": "closed_accounting_period",
					"detail": _(
						"{0} is in Accounting Period {1} ({2} to {3}), which is closed for {4}. Reopen it for {4} "
						"(untick Closed) or post the correction in an open period (a return / credit note or journal "
						"entry)."
					).format(date, period.name, period.start_date, period.end_date, doctype),
					"link": f"/app/accounting-period/{period.name}",
				}
			)
		pcv = frappe.get_all(
			"Period Closing Voucher",
			filters={"company": company, "docstatus": 1, "period_end_date": [">=", date]},
			fields=["name", "period_end_date"],
			order_by="period_end_date desc",
			limit=1,
		)
		if pcv:
			causes.append(
				{
					"cause": "period_closed",
					"detail": _(
						"The books are closed up to {0} by Period Closing Voucher {1}, and {2} is on or before that. "
						"Cancel the Period Closing Voucher, correct, and submit it again, or correct in the current "
						"period."
					).format(pcv[0].period_end_date, pcv[0].name, date),
					"link": f"/app/period-closing-voucher/{pcv[0].name}",
				}
			)
		frozen, role = _frozen(company)
		# as ERPNext checks it: even Administrator is stopped, only a user with the allowed role may post
		allowed = bool(role) and role in frappe.get_roles() and frappe.session.user != "Administrator"
		if frozen and date <= getdate(frozen) and not allowed:
			causes.append(
				{
					"cause": "accounts_frozen",
					"detail": _(
						"Accounts are frozen up to {0} and {1} is on or before that. Only a user with the role {2} "
						"(not Administrator) can change entries in the frozen period."
					).format(frozen, date, role or _("(none set)")),
				}
			)

	if doc.get("irn"):
		acknowledged = None
		if frappe.db.exists("DocType", "e-Invoice Log"):
			acknowledged = frappe.db.get_value("e-Invoice Log", doc.irn, "acknowledged_on")
		restrict = frappe.db.get_single_value("GST Settings", "restrict_cancel_if_e_invoice_final")
		if not acknowledged or add_to_date(get_datetime(acknowledged), days=1) < get_datetime():
			if restrict:
				causes.append(
					{
						"cause": "e_invoice_final",
						"detail": _(
							"The e-Invoice (IRN) was generated on {0}; it can only be cancelled within 24 hours and GST "
							"Settings stop cancelling the invoice after that. Make a Credit Note instead."
						).format(acknowledged or _("an unknown date")),
					}
				)
			else:
				notes.append(
					_(
						"The e-Invoice (IRN) is older than 24 hours: the invoice can be cancelled here, but the "
						"e-Invoice stays valid on the portal; report it in GSTR-1 or make a Credit Note."
					)
				)

	short = _negative_stock(doctype, name)
	if short:
		causes.append(
			{
				"cause": "stock_would_go_negative",
				"detail": _(
					"Cancelling takes back stock that has already gone out: {0}. Negative stock is not allowed. Cancel "
					"or return the later issues / deliveries first."
				).format(
					"; ".join(
						f"{s['item_code']} in {s['warehouse']}: received {_q(s['received'])}, now {_q(s['in_stock'])}"
						for s in short[:MAX_SHOWN]
					)
				),
				"items": short[:MAX_SHOWN],
			}
		)

	if frappe.get_all("Workflow", filters={"document_type": doctype, "is_active": 1}, limit=1):
		notes.append(
			_(
				"{0} has an active workflow: the cancel may be a workflow action for a given role and state."
			).format(doctype)
		)

	steps = [
		_("{0} {1} is submitted, dated {2}.").format(doctype, name, date),
		*[c["detail"] for c in causes],
		*notes,
	]
	if not causes:
		steps.append(
			_(
				"Nothing found that blocks the cancel. If the desk shows an error, ask the user for its exact text; it "
				"names the document or setting that stops it."
			)
		)

	return jsonable(
		{
			"doctype": doctype,
			"name": name,
			"docstatus": 1,
			"date": str(date),
			"can_cancel": not causes,
			"causes": causes,
			"notes": notes,
			"steps": steps,
			"check_in_erpnext": {"document": link},
			"rule": _(
				"A submitted document is cancelled after everything made from it is cancelled (newest first), only by "
				"a role with Cancel permission, and only while its date is in an open period: not in a closed "
				"Accounting Period, not before the last Period Closing Voucher, not on or before the frozen accounts "
				"date. To change it, cancel and amend; when it cannot be cancelled, correct it with a return, credit "
				"/ debit note or journal entry."
			),
		}
	)


CANCEL_TOOLS = {
	"explain_cannot_cancel": {
		"func": explain_cannot_cancel,
		"requires": [],
		"annotations": READ_ANNOTATIONS,
		"title": "Explain Cannot Cancel",
		"description": (
			'Why a submitted document cannot be cancelled ("cancel not working", "it says linked with ...", "why '
			"can't I cancel this invoice?\"). Checks, without cancelling: the user's Cancel permission (and which "
			"roles have it), submitted documents made from it (cancel first, newest first), payments linked to an "
			"invoice and the Accounts Settings unlink option, a closed Accounting Period, a Period Closing Voucher, "
			"frozen accounts, an India e-Invoice older than 24 hours, stock that would go negative, an active "
			"workflow. Answer with the causes in order and what to do for each, and the check_in_erpnext link."
		),
		"inputSchema": schema(
			{
				"doctype": {
					"type": "string",
					"description": "e.g. Sales Invoice, Purchase Receipt, Stock Entry",
				},
				"name": {"type": "string", "description": "The document ID"},
			},
			required=["doctype", "name"],
		),
	},
}
