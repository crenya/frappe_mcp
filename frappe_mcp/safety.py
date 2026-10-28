"""Write-safety rules enforced on every document saved while an MCP tool runs.

They are `doc_events` hooks, so they also cover documents that `run_action` or ERPNext code
submits or saves as a side effect, not only the document tools. Outside MCP tool calls they do
nothing.
"""

import contextlib

import frappe
from frappe import _
from frappe.utils import flt, fmt_money

from frappe_mcp.settings import get_settings

DRAFTS_ONLY = "Drafts Only"
MCP_TAG = "MCP"
# company-currency totals, first match wins (Payment Entry / Journal Entry have no grand total)
AMOUNT_FIELDS = ("base_grand_total", "base_rounded_total", "base_paid_amount", "total_debit")


@contextlib.contextmanager
def tool_call():
	"""Mark the enclosed code as running inside an MCP tool call."""
	previous = frappe.flags.frappe_mcp_tool_call
	frappe.flags.frappe_mcp_tool_call = True
	try:
		yield
	finally:
		frappe.flags.frappe_mcp_tool_call = previous


def active() -> bool:
	return bool(frappe.flags.frappe_mcp_tool_call)


def drafts_only() -> bool:
	# scheduled agents never post, whatever Write Mode says
	return bool(frappe.flags.frappe_mcp_agent_run) or get_settings().get("write_mode") == DRAFTS_ONLY


def before_submit(doc, method=None):
	if active() and drafts_only():
		frappe.throw(
			_("MCP Settings allow drafts only: submit {0} {1} in ERPNext yourself").format(
				doc.doctype, doc.name
			),
			frappe.PermissionError,
		)


def before_cancel(doc, method=None):
	if active() and drafts_only():
		frappe.throw(
			_("MCP Settings allow drafts only: cancel {0} {1} in ERPNext yourself").format(
				doc.doctype, doc.name
			),
			frappe.PermissionError,
		)


def document_amount(doc):
	for field in AMOUNT_FIELDS:
		if doc.meta.has_field(field):
			return abs(flt(doc.get(field)))
	return None


def validate(doc, method=None):
	if not active():
		return
	limit = flt(get_settings().get("max_document_amount"))
	if limit <= 0:
		return
	amount = document_amount(doc)
	if amount is not None and amount > limit:
		frappe.throw(
			_("{0} total {1} is above the MCP limit of {2}; make this change in ERPNext yourself").format(
				doc.doctype, fmt_money(amount), fmt_money(limit)
			),
			frappe.PermissionError,
		)


def tag(doc) -> None:
	"""Tag a document created through MCP so that every list can be filtered by it. Never raises."""
	if not get_settings().get("tag_mcp_documents"):
		return
	messages = list(frappe.local.message_log)
	try:
		from frappe.desk.doctype.tag.tag import add_tag

		add_tag(MCP_TAG, doc.doctype, doc.name)
	except Exception:
		frappe.log_error(title="frappe_mcp tag failure")
	finally:
		frappe.local.message_log = messages
