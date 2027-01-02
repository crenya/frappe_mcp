"""Confirm before posting: ask the user in their AI app before a submit, cancel or delete runs.

MCP 2026-07-28 lets a tools/call answer "input_required" with an elicitation form; the client shows it to the
user and calls again with the answer (multi round-trip requests). We use it for the changes that cannot be
quietly undone: submitting (posts to the ledgers), cancelling (reverses them) and deleting. The form says what
will happen, from the document itself, and the call only goes ahead on "yes".

Only when the client declares form elicitation on that call (older protocol versions and clients without it
work as before; the crenya app has its own approval step) and MCP Settings > Confirm in the AI app is on.
The state handed to the client is signed (HMAC with the site's encryption key) and bound to the user, the tool,
the exact arguments and a short expiry, so it cannot be forged, replayed for another document or reused later.
"""

import base64
import hashlib
import hmac
import json
import time

import frappe
from frappe import _
from frappe.utils import flt, fmt_money

CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
# translated when used, so each user sees their own language
CONFIRM_TOOLS = {
	"submit_document": ("Submit", "This posts it: ledger and stock entries are made."),
	"cancel_document": (
		"Cancel",
		"This reverses its ledger and stock entries; documents made from it may need cancelling first.",
	),
	"delete_document": ("Delete", "This removes it for good."),
	"decide_approval": ("Decide", "This takes the decision; it may also submit the document."),
	"workflow_action": (
		"Move on",
		"This takes the workflow action; it may also submit or cancel the document.",
	),
	"book_bank_lines": ("Book", "This posts the bills, payments and journal entries they need."),
	"save_rows": ("Save", "This changes or adds a record for each of them."),
	"undo_rows": ("Undo", "This puts the earlier values back and deletes the records that were added."),
}
KEY = "confirm"
TTL_SECONDS = 600
SUMMARY_FIELDS = (
	"title",
	"customer_name",
	"supplier_name",
	"party_name",
	"employee_name",
	"party",
	"posting_date",
	"transaction_date",
	"currency",
	"grand_total",
	"rounded_total",
	"paid_amount",
	"total_debit",
)


def wants_form(params):
	"""True when this call's client can show a form (form elicitation declared in _meta)."""
	meta = params.get("_meta") if isinstance(params, dict) else None
	caps = meta.get(CAPABILITIES) if isinstance(meta, dict) else None
	elicitation = caps.get("elicitation") if isinstance(caps, dict) else None
	if not isinstance(elicitation, dict):
		return False
	# an empty object means form mode (backwards compatibility in the spec)
	return not elicitation or "form" in elicitation


def applies(settings, name, params, stateless):
	"""Ask first? Never for a change the settings would refuse anyway (writes off, Drafts Only)."""
	if not (stateless and name in CONFIRM_TOOLS and settings.get("confirm_in_client") and wants_form(params)):
		return False
	if not settings.get("allow_write"):
		return False
	if name == "book_bank_lines" and not (params.get("arguments") or {}).get("submit"):
		return False  # drafts
	if name in ("save_rows", "undo_rows") and not (params.get("arguments") or {}).get("apply"):
		return False  # only checks
	return not (name != "delete_document" and settings.get("write_mode") == "Drafts Only")


def _key():
	from frappe.utils.password import get_encryption_key

	return get_encryption_key().encode()


def _digest(user, name, arguments):
	body = json.dumps([user, name, arguments], sort_keys=True, separators=(",", ":"), default=str)
	return hashlib.sha256(body.encode()).hexdigest()


def _sign(payload):
	raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
	mac = hmac.new(_key(), raw, hashlib.sha256).digest()
	return base64.urlsafe_b64encode(raw).decode() + "." + base64.urlsafe_b64encode(mac).decode()


def _verify(state, user, name, arguments):
	"""True when `state` is ours, unexpired and for this user, tool and arguments."""
	if not isinstance(state, str) or "." not in state:
		return False
	try:
		raw_b64, mac_b64 = state.split(".", 1)
		raw = base64.urlsafe_b64decode(raw_b64.encode())
		mac = base64.urlsafe_b64decode(mac_b64.encode())
		payload = json.loads(raw)
	except Exception:
		return False
	if not hmac.compare_digest(mac, hmac.new(_key(), raw, hashlib.sha256).digest()):
		return False
	return (
		isinstance(payload, dict)
		and payload.get("d") == _digest(user, name, arguments)
		and isinstance(payload.get("exp"), int | float)
		and payload["exp"] >= time.time()
	)


def _summary(doctype, docname):
	"""One line about the document from its own fields: party, date and amount where it has them."""
	if not (
		isinstance(doctype, str)
		and isinstance(docname, str)
		and frappe.db.exists("DocType", doctype)
		and frappe.db.exists(doctype, docname)
		and frappe.has_permission(doctype, "read", docname)
	):
		return None
	meta = frappe.get_meta(doctype)
	fields = [f for f in SUMMARY_FIELDS if meta.has_field(f)]
	values = frappe.db.get_value(doctype, docname, fields, as_dict=True) if fields else {}
	details = []
	who = next(
		(
			values.get(f)
			for f in ("customer_name", "supplier_name", "party_name", "employee_name", "party", "title")
			if values.get(f)
		),
		None,
	)
	if who and who != docname:
		details.append(str(who))
	amount = next(
		(
			values.get(f)
			for f in ("rounded_total", "grand_total", "paid_amount", "total_debit")
			if flt(values.get(f))
		),
		None,
	)
	if amount is not None:
		details.append(fmt_money(amount, currency=values.get("currency")))
	when = values.get("posting_date") or values.get("transaction_date")
	if when:
		details.append(str(when))
	head = f"{_(doctype)} {docname}"
	return f"{head} ({', '.join(details)})" if details else head


def _bank_lines(arguments):
	"""'4 bank lines (out 26,009.00, in 8,500.00)'."""
	lines = [d for d in arguments.get("statement_lines") or [] if isinstance(d, dict)]
	total = {"debit": 0.0, "credit": 0.0}
	for d in lines:
		side = "credit" if str(d.get("type") or "").lower() in ("credit", "cr", "deposit", "in") else "debit"
		total[side] += abs(flt(d.get("amount")))
	if not lines:
		return None
	return _("{0} bank lines (out {1}, in {2})").format(
		len(lines), fmt_money(total["debit"]), fmt_money(total["credit"])
	)


def _sheet_rows(arguments):
	rows = arguments.get("rows")
	return (
		_("{0} rows to {1}").format(len(rows), arguments.get("doctype"))
		if isinstance(rows, list) and rows
		else None
	)


def _subject(name, arguments):
	if name == "book_bank_lines":
		return _bank_lines(arguments)
	if name == "save_rows":
		return _sheet_rows(arguments)
	if name == "undo_rows":
		from frappe_mcp.undo_tools import describe_change

		return describe_change(arguments.get("change_id"))
	summary = _summary(arguments.get("doctype"), arguments.get("name"))
	if summary and name in ("workflow_action", "decide_approval"):
		return f"{summary}: {arguments.get('action')}"
	return summary


def ask(user, name, arguments):
	"""The input_required result asking the user to confirm, or None when there is nothing to show (the tool
	then runs and reports its own error, e.g. a document that does not exist)."""
	summary = _subject(name, arguments)
	if not summary:
		return None
	verb, effect = (_(t) for t in CONFIRM_TOOLS[name])
	state = _sign({"d": _digest(user, name, arguments), "exp": int(time.time()) + TTL_SECONDS})
	return {
		"resultType": "input_required",
		"inputRequests": {
			KEY: {
				"method": "elicitation/create",
				"params": {
					"mode": "form",
					"message": _("{0} {1}? {2}").format(verb, summary, effect),
					"requestedSchema": {
						"type": "object",
						"properties": {
							KEY: {
								"type": "boolean",
								"title": _("Yes, {0}").format(verb.lower()),
								"default": False,
							}
						},
						"required": [KEY],
					},
				},
			}
		},
		"requestState": state,
	}


def answer(params, user, name, arguments):
	"""What the retry says: "yes" (go ahead), "no" (the user declined or cancelled), or "ask" (no valid answer:
	ask again, e.g. a missing, altered or expired state)."""
	if not _verify(params.get("requestState"), user, name, arguments):
		return "ask"
	responses = params.get("inputResponses")
	response = responses.get(KEY) if isinstance(responses, dict) else None
	if not isinstance(response, dict):
		return "ask"
	if response.get("action") != "accept":
		return "no"
	content = response.get("content")
	return "yes" if isinstance(content, dict) and content.get(KEY) is True else "no"


def declined(name, arguments):
	verb = _(CONFIRM_TOOLS[name][0])
	if name in ("book_bank_lines", "save_rows", "undo_rows"):
		return _("Not done: the user chose not to {0} {1}.").format(verb.lower(), _subject(name, arguments))
	return _("Not done: the user chose not to {0} {1} {2}.").format(
		verb.lower(), arguments.get("doctype"), arguments.get("name")
	)
