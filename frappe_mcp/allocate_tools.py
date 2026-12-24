"""Link a payment that is already in the books to the invoice it pays.

"Allocate it", "adjust the advance", "the payment is there but the invoice is still unpaid": a submitted
Payment Entry cannot be edited, and ERPNext links it only through Payment Reconciliation, a form that is
never saved, so no document tool or button reaches it. This tool lists a party's unallocated payments,
advances, journal entries and credit notes beside its open invoices, and allocates through the same
Payment Reconciliation code (its permission, its checks, its exchange gain or loss entries).
"""

import frappe
from frappe import _
from frappe.utils import flt

from frappe_mcp.dashboard_tools import _company_for
from frappe_mcp.explain_tools import INVOICES, _url
from frappe_mcp.guards import ToolError, check_doctype, check_write_blocked, is_blocked
from frappe_mcp.settings import get_settings
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.valuation_tools import _n
from frappe_mcp.write_tools import WRITE_ANNOTATIONS, _run

TOOL = "Payment Reconciliation"
PAYMENT_TYPES = ("Payment Entry", "Journal Entry", "Sales Invoice", "Purchase Invoice")
INVOICE_TYPES = ("Sales Invoice", "Purchase Invoice", "Journal Entry")
MAX_SHOWN = 50
MAX_ALLOCATIONS = 50


def _check_form(ptype):
	"""check_doctype refuses virtual DocTypes, which this form is: the same checks, without that one."""
	if is_blocked(TOOL):
		raise ToolError(_("DocType {0} is not available to the assistant").format(TOOL))
	if ptype == "write":
		check_write_blocked(TOOL)
	if not frappe.has_permission(TOOL, ptype):
		raise ToolError(_("No permission to use Payment Reconciliation"))


def _readable(doctype, name, allowed):
	"""A submitted document of an allowed type that the user may read."""
	if doctype not in allowed:
		raise ToolError(_("{0} must be one of {1}").format(doctype or _("The type"), ", ".join(allowed)))
	check_doctype(doctype)
	if not name or not frappe.db.exists(doctype, name):
		raise ToolError(_("{0} {1} not found").format(doctype, name))
	if not frappe.has_permission(doctype, "read", name):
		raise ToolError(_("No permission to read {0} {1}").format(doctype, name))
	docstatus = frappe.db.get_value(doctype, name, "docstatus")
	if docstatus != 1:
		raise ToolError(
			_("{0} {1} is {2}: only submitted documents can be allocated").format(
				doctype, name, _("a draft") if docstatus == 0 else _("cancelled")
			)
		)


def _party_of(doctype, name):
	"""{party_type, party, company, account} a document belongs to; {} for a journal entry with no single party."""
	if doctype in INVOICES:
		spec = INVOICES[doctype]
		row = frappe.db.get_value(doctype, name, [spec["party"], spec["account"], "company"], as_dict=True)
		return {
			"party_type": spec["party_type"],
			"party": row[spec["party"]],
			"company": row.company,
			"account": row[spec["account"]],
		}
	if doctype == "Payment Entry":
		row = frappe.db.get_value(doctype, name, ["party_type", "party", "company"], as_dict=True)
		return dict(row) if row.party else {}
	rows = frappe.get_all(
		"Journal Entry Account",
		filters={"parent": name, "party": ["is", "set"]},
		fields=["party_type", "party", "account"],
		distinct=True,
	)
	if len(rows) != 1:
		return {}
	return {**rows[0], "company": frappe.db.get_value(doctype, name, "company")}


def _scope(party_type, party, company, account, documents):
	"""Whose books to reconcile: what the call names, completed from the documents (invoices first: with
	advances in a separate account, only the invoice carries the receivable or payable account)."""
	found = {"party_type": party_type, "party": party, "company": company, "account": account}
	for doctype, name in sorted(documents, key=lambda d: d[0] not in INVOICES):
		for key, value in _party_of(doctype, name).items():
			if key == "account":
				found[key] = found[key] or value
			elif value and found[key] and value != found[key]:
				raise ToolError(
					_(
						"{0} {1} belongs to {2}, not {3}: a payment is allocated only within one party and company"
					).format(doctype, name, value, found[key])
				)
			else:
				found[key] = found[key] or value
	if not (found["party_type"] and found["party"]):
		raise ToolError(_("Pass the invoice or payment, or party_type and party"))
	check_doctype(found["party_type"])
	if not frappe.db.exists(found["party_type"], found["party"]):
		raise ToolError(_("{0} {1} not found").format(found["party_type"], found["party"]))
	if not frappe.has_permission(found["party_type"], "read", found["party"]):
		raise ToolError(_("No permission to read {0} {1}").format(found["party_type"], found["party"]))
	found["company"] = _company_for(found["company"])

	from erpnext.accounts.party import get_party_account

	accounts = get_party_account(found["party_type"], found["party"], found["company"], include_advance=True)
	accounts = [a for a in (accounts if isinstance(accounts, list) else [accounts]) if a]
	found["account"] = found["account"] or (accounts[0] if accounts else None)
	if not found["account"]:
		raise ToolError(_("No receivable or payable account for {0}").format(found["party"]))
	if frappe.db.get_value("Account", found["account"], "company") != found["company"]:
		raise ToolError(_("{0} is not an account of {1}").format(found["account"], found["company"]))
	found["advance_account"] = next((a for a in accounts[1:] if a != found["account"]), None)
	return found


def _form(scope):
	"""ERPNext's Payment Reconciliation form, filled for this party and refreshed."""
	doc = frappe.new_doc(TOOL)
	doc.update(
		{
			"company": scope["company"],
			"party_type": scope["party_type"],
			"party": scope["party"],
			"receivable_payable_account": scope["account"],
			"default_advance_account": scope["advance_account"],
			# the form shows 50 of each; a cap could hide the very payment the user means
			"invoice_limit": 0,
			"payment_limit": 0,
		}
	)
	doc.get_unreconciled_entries()
	return doc


def _may_read(doctype, name):
	return bool(frappe.has_permission(doctype, "read", name))


def _open_items(doc):
	payments = [
		{
			"payment_type": p.reference_type,
			"payment_no": p.reference_name,
			"posting_date": p.posting_date,
			"unallocated": flt(p.amount, 2),
			"currency": p.currency,
			"remarks": (p.remarks or "")[:140],
		}
		for p in doc.payments
		if flt(p.amount) > 0 and _may_read(p.reference_type, p.reference_name)
	]
	invoices = [
		{
			"invoice_type": i.invoice_type,
			"invoice_no": i.invoice_number,
			"invoice_date": i.invoice_date,
			"invoice_amount": flt(i.amount, 2),
			"outstanding": flt(i.outstanding_amount, 2),
			"currency": i.currency,
		}
		for i in doc.invoices
		if _may_read(i.invoice_type, i.invoice_number)
	]
	return payments, invoices


def _links(scope):
	return {
		"payment_reconciliation": _url(
			"/app/payment-reconciliation",
			company=scope["company"],
			party_type=scope["party_type"],
			party=scope["party"],
		)
	}


def _list(scope):
	payments, invoices = _open_items(_form(scope))
	return jsonable(
		{
			"company": scope["company"],
			"party_type": scope["party_type"],
			"party": scope["party"],
			"account": scope["account"],
			"payment_count": len(payments),
			"payments_unallocated": flt(sum(p["unallocated"] for p in payments), 2),
			"payments": payments[:MAX_SHOWN],
			"invoice_count": len(invoices),
			"invoices_outstanding": flt(sum(i["outstanding"] for i in invoices), 2),
			"invoices": invoices[:MAX_SHOWN],
			"check_in_erpnext": _links(scope),
			"next": _(
				"When the user said which payment pays which invoice, or only one pair fits, call action allocate; "
				"otherwise show both lists and ask."
			),
		}
	)


def _allocate_one(scope, row):
	"""One payment against one invoice, through a freshly read form (an earlier row may have used some of it)."""
	doc = _form(scope)
	payment = (row["payment_type"], row["payment_no"])
	invoice = (row["invoice_type"], row["invoice_no"])
	pays = [p for p in doc.payments if (p.reference_type, p.reference_name) == payment and flt(p.amount) > 0]
	inv = next((i for i in doc.invoices if (i.invoice_type, i.invoice_number) == invoice), None)
	if not pays:
		raise ToolError(
			_("{0} {1} has nothing left to allocate for {2} on {3}").format(
				*payment, scope["party"], scope["account"]
			)
		)
	if not inv:
		raise ToolError(
			_("{0} {1} has nothing outstanding for {2} on {3}").format(
				*invoice, scope["party"], scope["account"]
			)
		)
	available, outstanding = flt(sum(flt(p.amount) for p in pays), 2), flt(inv.outstanding_amount, 2)
	amount = flt(row["amount"], 2) if row.get("amount") not in (None, "") else min(available, outstanding)
	if amount <= 0:
		raise ToolError(_("The amount to allocate must be above zero"))
	if amount > available or amount > outstanding:
		raise ToolError(
			_("Cannot allocate {0}: {1} has {2} left and {3} has {4} outstanding").format(
				_n(amount), payment[1], _n(available), invoice[1], _n(outstanding)
			)
		)
	# allocate_entries fills payments into invoices up to each one's outstanding: capping it gives a part allocation
	target = {**inv.as_dict(), "outstanding_amount": amount}
	doc.allocate_entries({"payments": [p.as_dict() for p in pays], "invoices": [target]})
	difference = flt(sum(flt(a.difference_amount) for a in doc.allocation), 2)
	doc.reconcile()
	left = next((i for i in doc.invoices if (i.invoice_type, i.invoice_number) == invoice), None)
	result = {
		"payment_type": payment[0],
		"payment_no": payment[1],
		"invoice_type": invoice[0],
		"invoice_no": invoice[1],
		"allocated": amount,
		"currency": inv.currency,
		"invoice_outstanding_before": outstanding,
		"invoice_outstanding_after": flt(left.outstanding_amount, 2) if left else 0.0,
		"payment_unallocated_after": flt(
			sum(flt(p.amount) for p in doc.payments if (p.reference_type, p.reference_name) == payment), 2
		),
	}
	if invoice[0] in INVOICES:
		result["invoice_status"] = frappe.db.get_value(*invoice, "status")
	if difference:
		result["exchange_gain_or_loss"] = difference
	if abs(result["invoice_outstanding_after"] - flt(outstanding - amount, 2)) > 0.01:
		raise ToolError(
			_("ERPNext did not allocate {0} to {1}; nothing was changed").format(payment[1], invoice[1])
		)
	return result


def _allocate(scope_args, rows):
	if get_settings().write_mode == "Drafts Only":
		raise ToolError(
			_("MCP Settings allow drafts only, so payments are not allocated through the assistant")
		)
	_check_form("write")
	if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows):
		raise ToolError(_("Pass allocations: [{payment_type, payment_no, invoice_type, invoice_no, amount}]"))
	if len(rows) > MAX_ALLOCATIONS:
		raise ToolError(_("At most {0} allocations in one call").format(MAX_ALLOCATIONS))
	documents = []
	for r in rows:
		_readable(r.get("payment_type"), r.get("payment_no"), PAYMENT_TYPES)
		_readable(r.get("invoice_type"), r.get("invoice_no"), INVOICE_TYPES)
		for doctype, name in (
			(r["payment_type"], r["payment_no"]),
			(r["invoice_type"], r["invoice_no"]),
		):
			check_write_blocked(doctype)
			documents.append((doctype, name))
	scope = _scope(*scope_args, documents)
	# one account per call: an invoice booked to another account of the party would silently not be found
	done = [_allocate_one(scope, r) for r in rows]
	frappe.clear_messages()  # ERPNext's "Successfully Reconciled"
	comments = []
	for d in done:
		text = _("allocated {0} of {1} to {2}").format(_n(d["allocated"]), d["payment_no"], d["invoice_no"])
		comments.append((frappe.get_doc(d["payment_type"], d["payment_no"]), text))
		comments.append((frappe.get_doc(d["invoice_type"], d["invoice_no"]), text))
	return scope, done, comments


def allocate_payment(
	*,
	action,
	party_type=None,
	party=None,
	company=None,
	account=None,
	voucher_type=None,
	voucher_no=None,
	allocations=None,
):
	scope_args = (party_type, party, company, account)
	if action == "list":
		_check_form("read")
		documents = []
		if voucher_type or voucher_no:
			_readable(voucher_type, voucher_no, PAYMENT_TYPES)
			documents.append((voucher_type, voucher_no))
		return _list(_scope(*scope_args, documents))
	if action != "allocate":
		raise ToolError(_("action must be list or allocate"))

	def work():
		scope, done, comments = _allocate(scope_args, allocations)
		result = jsonable(
			{
				"company": scope["company"],
				"party_type": scope["party_type"],
				"party": scope["party"],
				"account": scope["account"],
				"allocated": done,
				"check_in_erpnext": _links(scope),
			}
		)
		return None, comments, result

	args = {"doctype": TOOL, "name": TOOL, "party": party, "company": company, "allocations": allocations}
	return _run(
		"allocate_payment",
		args,
		work,
		summarize=lambda r: (
			r["allocated"][0]["payment_type"],
			r["allocated"][0]["payment_no"],
			{"allocated": r["allocated"]},
		),
	)


ALLOCATE_TOOLS = {
	"allocate_payment": {
		"func": allocate_payment,
		"requires": [TOOL],
		"annotations": WRITE_ANNOTATIONS,
		"title": "Allocate Payment",
		"description": (
			"Link a submitted payment, advance, journal entry or credit note to the invoice it pays, through "
			"ERPNext's Payment Reconciliation (the only way once the payment is submitted; nothing needs "
			"cancelling). Covers 'allocate it', 'adjust the advance', 'knock off this invoice', 'the payment is "
			"there but the invoice is unpaid'. action list "
			"shows the party's unallocated payments and open invoices, from voucher_type and voucher_no (either "
			"side) or party_type and party; allocate links the given pairs, in full or for amount (a write: needs "
			"Allow Write, never in Drafts Only mode), and returns each invoice's outstanding before and after."
		),
		"inputSchema": schema(
			{
				"action": {"type": "string", "enum": ["list", "allocate"]},
				"voucher_type": {
					"type": "string",
					"enum": list(PAYMENT_TYPES),
					"description": "list: the invoice or payment to start from",
				},
				"voucher_no": {"type": "string"},
				"party_type": {"type": "string", "description": "e.g. Customer, Supplier, Employee"},
				"party": {"type": "string"},
				"company": {"type": "string"},
				"account": {
					"type": "string",
					"description": "Receivable or payable account; default the invoice's or the party's",
				},
				"allocations": {
					"type": "array",
					"description": "allocate: which payment pays which invoice (one party per call)",
					"items": {
						"type": "object",
						"properties": {
							"payment_type": {"type": "string", "enum": list(PAYMENT_TYPES)},
							"payment_no": {"type": "string"},
							"invoice_type": {"type": "string", "enum": list(INVOICE_TYPES)},
							"invoice_no": {"type": "string"},
							"amount": {
								"type": "number",
								"description": "default: as much as both sides allow",
							},
						},
						"required": ["payment_type", "payment_no", "invoice_type", "invoice_no"],
					},
				},
			},
			["action"],
		),
	},
}
