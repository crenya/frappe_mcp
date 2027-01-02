"""Write-safety rules enforced on every document saved while an MCP tool runs.

They are `doc_events` hooks, so they also cover documents that `run_action` or ERPNext code
submits or saves as a side effect, not only the document tools. Outside MCP tool calls they do
nothing.
"""

import contextlib

import frappe
from frappe import _
from frappe.model.document import Document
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
	return get_settings().get("write_mode") == DRAFTS_ONLY


def _workflow(doc):
	"""(workflow, state before this save, roles that may edit in it) of a document under an active workflow."""
	from frappe.model.workflow import get_workflow_name

	name = get_workflow_name(doc.doctype)
	before = doc.get_doc_before_save()
	if not name or not before:
		return None, None, None
	workflow = frappe.get_cached_doc("Workflow", name)
	state = before.get(workflow.workflow_state_field) or workflow.states[0].state
	return workflow, state, {s.allow_edit for s in workflow.states if s.state == state}


def _refuse_edit(doc, state, roles):
	frappe.throw(
		_(
			"{0} {1} is in the workflow state {2}, where only {3} may edit it. Use one of its workflow actions, or ask someone with that role"
		).format(doc.doctype, doc.name, state, ", ".join(sorted(r for r in roles if r))),
		frappe.PermissionError,
	)


def check_workflow(doc, method=None):
	"""Hold a workflow's "Only Allow Edit For" while a tool runs. Frappe enforces it in the form only: on the
	server it checks who may move the state, not who may edit in it, nor that a submit goes through the workflow.
	What ERPNext itself saves on the side (ignore_permissions) is left alone, as in the desk."""
	if not active() or not isinstance(doc, Document) or doc.flags.ignore_permissions:
		return
	workflow, state, roles = _workflow(doc)
	if not workflow or (doc.get(workflow.workflow_state_field) or state) != state:
		return  # the state moves: Frappe checks who may do that
	if method == "before_submit":
		frappe.throw(
			_("{0} {1} is submitted through its workflow {2} (now {3}): use a workflow action").format(
				doc.doctype, doc.name, workflow.name, state
			),
			frappe.PermissionError,
		)
	if not roles & set(frappe.get_roles()):
		_refuse_edit(doc, state, roles)


def check_workflow_values(doc, values):
	"""A move of the state carries no other changes along, unless the user may edit in the state it leaves."""
	from frappe.model.workflow import get_workflow_name

	name = get_workflow_name(doc.doctype)
	if not name:
		return
	workflow = frappe.get_cached_doc("Workflow", name)
	if not set(values) - {workflow.workflow_state_field, "modified"}:
		return
	state = doc.get(workflow.workflow_state_field) or workflow.states[0].state
	roles = {s.allow_edit for s in workflow.states if s.state == state}
	if not roles & set(frappe.get_roles()):
		_refuse_edit(doc, state, roles)


def before_submit(doc, method=None):
	check_workflow(doc, "before_submit")
	if active() and drafts_only():
		frappe.throw(
			_("MCP Settings allow drafts only: submit {0} {1} in ERPNext yourself").format(
				doc.doctype, doc.name
			),
			frappe.PermissionError,
		)


def before_cancel(doc, method=None):
	check_workflow(doc)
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
	if doc.get("_action") != "submit":  # before_submit says it better
		check_workflow(doc)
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
