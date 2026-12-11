"""Why an exchange gain or loss is what it is, traced through the payments and journals that booked it.

explain_exchange_gain_loss: "why is there an exchange loss on this invoice?", "where does this exchange gain
come from?", "why is the Exchange Gain/Loss account so big this month?". A foreign-currency invoice is booked
at its own rate; when a payment (or journal / credit note) settles it at another rate, the same foreign amount
is worth a different amount in company currency. ERPNext books that difference as realised gain or loss (a
Journal Entry of type "Exchange Gain Or Loss", or a deduction row on the payment) on the company's Exchange
Gain/Loss account, dated by Accounts Settings (invoice, payment or reconciliation date). Exchange Rate
Revaluation books unrealised gain or loss on open balances at the period's rate, separately.

For one invoice or payment, or for the company's gain/loss accounts over a period.
"""

import frappe
from frappe import _
from frappe.utils import add_months, flt, getdate, today

from frappe_mcp.dashboard_tools import _company_for
from frappe_mcp.guards import ToolError, check_doctype
from frappe_mcp.utils import jsonable, schema, sql_function
from frappe_mcp.valuation_tools import _n
from frappe_mcp.write_tools import READ_ANNOTATIONS

INVOICES = {"Sales Invoice": "Customer", "Purchase Invoice": "Supplier"}
MAX_SHOWN = 15


def _rate(value):
	return f"{flt(value, 6):g}"


def _gain_journals(reference_type, reference_name):
	"""Submitted Exchange Gain Or Loss journals that reference this document, with the amount on the gain/loss side."""
	rows = frappe.get_all(
		"Journal Entry Account",
		filters={"reference_type": reference_type, "reference_name": reference_name, "docstatus": 1},
		fields=["parent"],
		distinct=True,
	)
	names = [r.parent for r in rows]
	if not names:
		return []
	# only journals the user may read
	journals = frappe.get_list(
		"Journal Entry",
		filters={"name": ["in", names], "voucher_type": "Exchange Gain Or Loss", "docstatus": 1},
		fields=["name", "posting_date"],
	)
	return journals


def _gl_on(company, voucher_no, accounts):
	rows = frappe.get_list(
		"GL Entry",
		filters={
			"voucher_no": voucher_no,
			"account": ["in", accounts],
			"is_cancelled": 0,
			"company": company,
		},
		fields=[sql_function("sum", "debit", "debit"), sql_function("sum", "credit", "credit")],
	)
	return round(flt(rows[0].credit) - flt(rows[0].debit), 2) if rows else 0.0


def _for_invoice(voucher_type, voucher_no):
	inv = frappe.db.get_value(
		voucher_type,
		voucher_no,
		[
			"company",
			"currency",
			"conversion_rate",
			"party_account_currency",
			"posting_date",
			"docstatus",
			"grand_total",
			"base_grand_total",
			"outstanding_amount",
		],
		as_dict=True,
	)
	if inv.docstatus != 1:
		raise ToolError(_("{0} {1} is not submitted").format(voucher_type, voucher_no))
	company_currency = frappe.get_cached_value("Company", inv.company, "default_currency")
	gl_accounts = [
		a
		for a in frappe.get_cached_value(
			"Company", inv.company, ["exchange_gain_loss_account", "unrealized_exchange_gain_loss_account"]
		)
		if a
	]
	steps = [
		_("{0} {1}: {2} {3} at {4} = {5} {6} on {7}.").format(
			voucher_type,
			voucher_no,
			inv.currency,
			_n(inv.grand_total),
			_rate(inv.conversion_rate),
			company_currency,
			_n(inv.base_grand_total),
			inv.posting_date,
		)
	]
	causes, settlements = [], []
	if inv.currency == company_currency and (inv.party_account_currency or inv.currency) == company_currency:
		causes.append(
			{
				"cause": "same_currency",
				"detail": _(
					"The invoice is in the company currency: there is no exchange gain or loss on it."
				),
			}
		)
	sign = 1 if voucher_type == "Sales Invoice" else -1
	ples = frappe.get_list(
		"Payment Ledger Entry",
		filters={
			"against_voucher_type": voucher_type,
			"against_voucher_no": voucher_no,
			"voucher_no": ["!=", voucher_no],
			"delinked": 0,
		},
		fields=["voucher_type", "voucher_no", "posting_date", "amount", "amount_in_account_currency"],
		order_by="posting_date asc",
	)
	total = 0.0
	for p in ples:
		foreign = -flt(p.amount_in_account_currency)
		if not foreign:
			continue
		row = {
			"voucher_type": p.voucher_type,
			"voucher_no": p.voucher_no,
			"date": str(p.posting_date),
			"foreign": foreign,
		}
		if p.voucher_type == "Payment Entry" and frappe.has_permission("Payment Entry", "read", p.voucher_no):
			ref = frappe.db.get_value(
				"Payment Entry Reference",
				{"parent": p.voucher_no, "reference_doctype": voucher_type, "reference_name": voucher_no},
				["allocated_amount", "exchange_rate", "exchange_gain_loss"],
				as_dict=True,
			)
			pe = frappe.db.get_value(
				"Payment Entry",
				p.voucher_no,
				["payment_type", "source_exchange_rate", "target_exchange_rate"],
				as_dict=True,
			)
			pay_rate = pe.source_exchange_rate if pe.payment_type == "Receive" else pe.target_exchange_rate
			gain = flt(ref.exchange_gain_loss) if ref else 0.0
			row.update(
				{
					"invoice_rate": flt(inv.conversion_rate),
					"payment_rate": flt(pay_rate),
					"gain_loss": round(sign * gain, 2),
				}
			)
			steps.append(
				_("{0} {1} on {2}: {3} {4} at {5} instead of {6}: {7} {8} x ({5} - {6}) = {9} {10}").format(
					p.voucher_type,
					p.voucher_no,
					p.posting_date,
					inv.currency,
					_n(foreign),
					_rate(pay_rate),
					_rate(inv.conversion_rate),
					inv.currency,
					_n(foreign),
					company_currency,
					_n(gain),
				)
				+ ((" " + (_("gain") if sign * gain > 0 else _("loss"))) if gain else "")
				+ "."
			)
			total += sign * gain
		else:
			steps.append(
				_("{0} {1} on {2}: {3} {4} settled.").format(
					p.voucher_type, p.voucher_no, p.posting_date, inv.currency, _n(foreign)
				)
			)
		settlements.append(row)

	journals = _gain_journals(voucher_type, voucher_no)
	booked = 0.0
	for j in journals:
		amount = _gl_on(inv.company, j.name, gl_accounts) if gl_accounts else 0.0
		booked += amount
		steps.append(
			_("Exchange Gain Or Loss journal {0} on {1}: {2} {3} on the gain/loss account.").format(
				j.name, j.posting_date, company_currency, _n(amount)
			)
		)
	if not settlements:
		causes.append(
			{
				"cause": "not_settled",
				"detail": _(
					"Nothing has settled this invoice yet: no gain or loss is realised until it is paid."
				),
			}
		)
	elif abs(total) > 0.005:
		causes.append(
			{
				"cause": "rate_changed",
				"detail": _(
					"It was paid at a different rate than invoiced: {0} {1} {2} realised. ERPNext books it in an "
					"Exchange Gain Or Loss journal (dated by Accounts Settings > Exchange Gain / Loss Posting Date: {3})."
				).format(
					company_currency,
					_n(abs(total)),
					_("gain") if total > 0 else _("loss"),
					frappe.db.get_single_value("Accounts Settings", "exchange_gain_loss_posting_date")
					or _("Payment"),
				),
			}
		)
		if not journals:
			causes.append(
				{
					"cause": "journal_missing",
					"detail": _(
						"The payment carries a gain / loss but no submitted Exchange Gain Or Loss journal references "
						"this invoice: the base outstanding stays open. Reconcile it again (Payment Reconciliation) or "
						"check the company's Exchange Gain / Loss account and default cost center."
					),
				}
			)
	revaluations = []
	if frappe.has_permission("Exchange Rate Revaluation", "read"):
		revaluations = frappe.get_list(
			"Exchange Rate Revaluation",
			filters=[
				["company", "=", inv.company],
				["docstatus", "=", 1],
				[
					"Exchange Rate Revaluation Account",
					"party",
					"=",
					frappe.db.get_value(
						voucher_type,
						voucher_no,
						"customer" if voucher_type == "Sales Invoice" else "supplier",
					),
				],
			],
			fields=[
				"name as parent",
				"`tabExchange Rate Revaluation Account`.new_exchange_rate as new_exchange_rate",
				"`tabExchange Rate Revaluation Account`.gain_loss as gain_loss",
			],
			limit_page_length=5,
		)
	if revaluations:
		causes.append(
			{
				"cause": "revaluation",
				"detail": _(
					"The party's open balance was also revalued (unrealised, separate from the gain / loss on payment): "
					"{0}."
				).format(
					"; ".join(
						f"{r.parent} at {_rate(r.new_exchange_rate)} = {_n(r.gain_loss)}"
						for r in revaluations
					)
				),
			}
		)
	return {
		"company": inv.company,
		"currency": inv.currency,
		"company_currency": company_currency,
		"invoice_rate": flt(inv.conversion_rate),
		"settlements": settlements,
		"realised_gain_loss": round(total, 2),
		"journals": [{"name": j.name, "date": str(j.posting_date)} for j in journals],
		"booked_on_gain_loss_account": round(booked, 2),
		"steps": steps,
		"causes": causes,
		"check_in_erpnext": {"document": f"/app/{frappe.scrub(voucher_type).replace('_', '-')}/{voucher_no}"},
	}


def _for_period(company, from_date, to_date):
	accounts = frappe.get_cached_value(
		"Company", company, ["exchange_gain_loss_account", "unrealized_exchange_gain_loss_account"]
	)
	realised_acc, unrealised_acc = accounts
	if not realised_acc and not unrealised_acc:
		raise ToolError(_("{0} has no Exchange Gain / Loss account set").format(company))
	currency = frappe.get_cached_value("Company", company, "default_currency")
	rows = frappe.get_list(
		"GL Entry",
		filters={
			"company": company,
			"account": ["in", [a for a in accounts if a]],
			"is_cancelled": 0,
			"posting_date": ["between", [from_date, to_date]],
		},
		fields=[
			"account",
			"voucher_type",
			"voucher_subtype",
			"voucher_no",
			sql_function("min", "posting_date", "posting_date"),
			sql_function("sum", "debit", "debit"),
			sql_function("sum", "credit", "credit"),
		],
		group_by="account, voucher_type, voucher_subtype, voucher_no",
		limit_page_length=5000,
	)
	kinds = {}
	for r in rows:
		amount = flt(r.credit) - flt(r.debit)
		kind = (
			"unrealised_revaluation"
			if r.voucher_subtype == "Exchange Rate Revaluation" or r.account == unrealised_acc
			else "realised_on_settlement"
			if r.voucher_subtype == "Exchange Gain Or Loss" or r.voucher_type == "Payment Entry"
			else "period_closing"
			if r.voucher_type == "Period Closing Voucher"
			else "other"
		)
		k = kinds.setdefault(kind, {"amount": 0.0, "vouchers": []})
		k["amount"] += amount
		k["vouchers"].append(
			{
				"voucher_type": r.voucher_type,
				"voucher_no": r.voucher_no,
				"date": str(r.posting_date),
				"amount": round(amount, 2),
			}
		)
	steps = [_("{0}, {1} to {2}, gain (+) / loss (-) in {3}:").format(company, from_date, to_date, currency)]
	labels = {
		"realised_on_settlement": _("realised when invoices were paid at another rate"),
		"unrealised_revaluation": _("unrealised, from Exchange Rate Revaluation of open balances"),
		"period_closing": _("closed into equity by Period Closing Vouchers"),
		"other": _("posted by hand on the account (journals and others)"),
	}
	for kind, k in kinds.items():
		k["amount"] = round(k["amount"], 2)
		k["vouchers"].sort(key=lambda v: -abs(v["amount"]))
		k["vouchers"] = k["vouchers"][:MAX_SHOWN]
		steps.append(
			f"{labels[kind]}: {_n(k['amount'])} ("
			+ "; ".join(f"{v['voucher_no']} {_n(v['amount'])}" for v in k["vouchers"][:5])
			+ ")"
		)
	total = round(sum(k["amount"] for k in kinds.values()), 2)
	steps.append(_("Total {0} {1}.").format(currency, _n(total)))
	causes = []
	if "unrealised_revaluation" in kinds:
		causes.append(
			{
				"cause": "revaluation_in_period",
				"detail": _(
					"Part of it is unrealised (revaluation of open balances). It is not the gain on payments; reverse "
					"the revaluation at the start of the next period, or it is counted twice when the invoices are paid."
				),
			}
		)
	if "other" in kinds:
		causes.append(
			{
				"cause": "manual_postings",
				"detail": _(
					"Some amounts were posted on the account by hand, not from payments or revaluation."
				),
			}
		)
	return {
		"company": company,
		"from_date": str(from_date),
		"to_date": str(to_date),
		"currency": currency,
		"total": total,
		"by_kind": kinds,
		"steps": steps,
		"causes": causes,
		"check_in_erpnext": {
			"general_ledger": f"/app/query-report/General Ledger?company={company}&account={realised_acc or unrealised_acc}"
			f"&from_date={from_date}&to_date={to_date}"
		},
	}


def explain_exchange_gain_loss(
	*, voucher_type=None, voucher_no=None, company=None, from_date=None, to_date=None
):
	check_doctype("GL Entry")
	if voucher_no:
		if voucher_type not in (*INVOICES, "Payment Entry"):
			raise ToolError(_("voucher_type must be Sales Invoice, Purchase Invoice or Payment Entry"))
		check_doctype(voucher_type)
		if not frappe.db.exists(voucher_type, voucher_no) or not frappe.has_permission(
			voucher_type, "read", voucher_no
		):
			raise ToolError(_("{0} {1} not found").format(voucher_type, voucher_no))
		if voucher_type == "Payment Entry":
			refs = frappe.get_all(
				"Payment Entry Reference",
				filters={
					"parent": voucher_no,
					"reference_doctype": ["in", list(INVOICES)],
					"exchange_gain_loss": ["!=", 0],
				},
				fields=["reference_doctype", "reference_name"],
			)
			if not refs:
				refs = frappe.get_all(
					"Payment Entry Reference",
					filters={"parent": voucher_no, "reference_doctype": ["in", list(INVOICES)]},
					fields=["reference_doctype", "reference_name"],
					limit=5,
				)
			if not refs:
				raise ToolError(_("Payment Entry {0} settles no invoice").format(voucher_no))
			# explain only the invoices the user may read, as the desk would show them
			readable = [
				r for r in refs if frappe.has_permission(r.reference_doctype, "read", r.reference_name)
			]
			if not readable:
				raise ToolError(
					_("No permission to read the invoices Payment Entry {0} settles").format(voucher_no)
				)
			parts = [_for_invoice(r.reference_doctype, r.reference_name) for r in readable[:5]]
			result = {
				"payment_entry": voucher_no,
				"invoices": parts,
				"realised_gain_loss": round(sum(p["realised_gain_loss"] for p in parts), 2),
				"steps": [s for p in parts for s in p["steps"]],
				"causes": [c for p in parts for c in p["causes"]],
				"check_in_erpnext": {"document": f"/app/payment-entry/{voucher_no}"},
			}
		else:
			result = _for_invoice(voucher_type, voucher_no)
	else:
		company = _company_for(company)
		to_date = getdate(to_date or today())
		from_date = getdate(from_date or add_months(to_date, -1))
		result = _for_period(company, from_date, to_date)
	result["rule"] = _(
		"A foreign-currency invoice is booked at its own rate; when it is settled at another rate the difference in "
		"company currency is a realised exchange gain or loss, booked in an Exchange Gain Or Loss journal. Exchange "
		"Rate Revaluation books unrealised gain or loss on open balances, separately."
	)
	return jsonable(result)


EXCHANGE_TOOLS = {
	"explain_exchange_gain_loss": {
		"func": explain_exchange_gain_loss,
		"requires": ["Payment Ledger Entry"],
		"annotations": READ_ANNOTATIONS,
		"title": "Explain Exchange Gain / Loss",
		"description": (
			'Why there is an exchange gain or loss ("why an exchange loss on this invoice?", "where does this '
			'exchange gain come from?", "why is the Exchange Gain/Loss account so big?"). For a Sales / Purchase '
			"Invoice or Payment Entry: the invoice rate, each payment's rate and foreign amount, the gain or loss = "
			"amount x (payment rate - invoice rate), the Exchange Gain Or Loss journals that booked it; causes: "
			"paid at another rate, journal missing, not settled yet, same currency, a revaluation of the party. "
			"Without a document: the company's gain/loss accounts over a period split into realised on payments, "
			"unrealised revaluation and manual postings, with the largest vouchers. Answer with the steps in the "
			"user's language, the causes and the check_in_erpnext link."
		),
		"inputSchema": schema(
			{
				"voucher_type": {"type": "string", "enum": [*INVOICES, "Payment Entry"]},
				"voucher_no": {"type": "string", "description": "The invoice or payment ID"},
				"company": {
					"type": "string",
					"description": "For the period view; default the user's company",
				},
				"from_date": {"type": "string", "description": "YYYY-MM-DD, default a month before to_date"},
				"to_date": {"type": "string", "description": "YYYY-MM-DD, default today"},
			}
		),
	},
}
