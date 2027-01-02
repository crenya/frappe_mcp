"""The approval inbox: what waits for the signed-in user's decision, each with enough on the card to decide, and
the decision itself. Made for an app's own screen (no AI involved), and usable from a chat as well.

Three sources: documents under a workflow with an action open to the user, leave applications and expense
claims that name the user as approver. Deciding goes through Frappe's workflow or HR's own submit, as the user.
"""

import frappe
from frappe import _
from frappe.utils import cstr, date_diff, flt, get_datetime, now_datetime

from frappe_mcp import safety
from frappe_mcp.business_tools import query
from frappe_mcp.confirm import SUMMARY_FIELDS
from frappe_mcp.guards import (
	ToolError,
	check_doctype,
	check_write_access,
	clamp_limit,
	readable_permlevels,
)
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.workflow_tools import available_actions, workflow_action
from frappe_mcp.write_tools import (
	_DOCTYPE,
	_NAME,
	READ_ANNOTATIONS,
	WRITE_ANNOTATIONS,
	_check_doctype,
	_load,
	_result,
	_run,
)

WHO = (
	"customer_name",
	"supplier_name",
	"party_name",
	"employee_name",
	"title",
	"party",
	"customer",
	"supplier",
)
AMOUNTS = ("rounded_total", "grand_total", "paid_amount", "total_claimed_amount", "total_debit", "amount")
# HR documents decided by a status the approver sets before submitting
STATUS_FLOWS = {
	"Leave Application": ("leave_approver", "status", "Open"),
	"Expense Claim": ("expense_approver", "approval_status", "Draft"),
}
MAX_FACTS = 6
MAX_LINES = 5
LINE_TABLES = ("items", "expenses", "accounts", "references")
PLAIN = {
	"Data", "Link", "Dynamic Link", "Select", "Date", "Datetime", "Int", "Float", "Currency", "Percent",
	"Small Text",
}  # fmt: skip


class _Reader:
	"""Fields of a document the user may read, by permission level."""

	def __init__(self, doc):
		self.doc = doc
		self.levels = readable_permlevels(doc.meta)

	def may(self, df):
		return (
			df.fieldtype in PLAIN
			and not df.hidden
			and (self.levels is None or (df.permlevel or 0) in self.levels)
		)

	def first(self, names):
		for f in names:
			df = self.doc.meta.get_field(f)
			if df and self.may(df) and self.doc.get(f) not in (None, "", 0):
				return f, self.doc.get(f)
		return None, None

	def facts(self, skip):
		out = []
		for df in self.doc.meta.fields:
			if len(out) >= MAX_FACTS:
				break
			value = self.doc.get(df.fieldname)
			if df.fieldname in skip or not self.may(df) or value in (None, "", 0):
				continue
			if df.in_list_view or df.bold or df.in_standard_filter or df.fieldtype == "Date":
				out.append(
					{"label": _(df.label or df.fieldname), "value": cstr(value)[:140], "type": df.fieldtype}
				)
		return out

	def lines(self):
		tables = {df.fieldname: df for df in self.doc.meta.get_table_fields()}
		for name in LINE_TABLES:
			df = tables.get(name)
			rows = (
				self.doc.get(name)
				if df and (self.levels is None or (df.permlevel or 0) in self.levels)
				else None
			)
			if not rows:
				continue
			columns = [
				c
				for c in frappe.get_meta(df.options).fields
				if c.in_list_view
				and c.fieldtype in PLAIN
				and (self.levels is None or (c.permlevel or 0) in self.levels)
			][:4]
			return {
				"columns": [_(c.label or c.fieldname) for c in columns],
				"rows": [[cstr(r.get(c.fieldname))[:80] for c in columns] for r in rows[:MAX_LINES]],
				"total": len(rows),
			}
		return None


def _files(doc):
	if not frappe.has_permission("File", "read"):
		return []
	return frappe.get_list(
		"File",
		filters={"attached_to_doctype": doc.doctype, "attached_to_name": doc.name},
		fields=["file_name", "file_url"],
		limit_page_length=5,
	)


def _notes(doc):
	"""What an approver would look up before saying yes."""
	if doc.doctype != "Leave Application" or not doc.get("department"):
		return []
	away = query(
		"Leave Application",
		[
			["docstatus", "=", 1],
			["status", "=", "Approved"],
			["department", "=", doc.department],
			["employee", "!=", doc.employee],
			["from_date", "<=", doc.to_date],
			["to_date", ">=", doc.from_date],
		],
		["employee_name"],
	)
	if not away:
		return []
	names = ", ".join(sorted({a.employee_name for a in away if a.get("employee_name")})[:3])
	return [_("{0} of the same department already on leave then: {1}").format(len(away), names)]


def _card(doc, actions, since, state=None):
	r = _Reader(doc)
	who_field, who = r.first(WHO)
	amount_field, amount = r.first(AMOUNTS)
	skip = {
		who_field,
		amount_field,
		"currency",
		"status",
		"approval_status",
		"naming_series",
		"workflow_state",
	}
	return {
		"doctype": doc.doctype,
		"name": doc.name,
		"who": cstr(who) if who else None,
		"amount": flt(amount) if amount_field else None,
		"currency": (
			doc.get("currency") or frappe.get_cached_value("Company", doc.get("company"), "default_currency")
		)
		if amount_field and doc.get("company")
		else doc.get("currency"),
		"state": state,
		"waiting_days": max(date_diff(now_datetime(), since), 0),
		"facts": r.facts(skip),
		"lines": r.lines(),
		"files": _files(doc),
		"notes": _notes(doc),
		"actions": actions,
		"modified": cstr(doc.modified),
		"open": f"/app/{frappe.scrub(doc.doctype).replace('_', '-')}/{doc.name}".replace(" ", "%20"),
	}


def _has_workflow(doctype):
	from frappe.model.workflow import get_workflow_name

	return get_workflow_name(doctype)


def _status_actions():
	return [
		{"action": "Approve", "next_state": _("Approved")},
		{"action": "Reject", "next_state": _("Rejected")},
	]


def _waiting(user):
	"""[(doctype, name, since, kind)], oldest first; a source the user may not read is left out."""
	found = []
	try:
		for w in query(
			"Workflow Action",
			[["status", "=", "Open"]],
			["reference_doctype", "reference_name", "creation"],
			"creation asc",
		):
			found.append((w.reference_doctype, w.reference_name, w.creation, "workflow"))
	except (ToolError, frappe.PermissionError):
		pass
	for doctype, (approver, field, value) in STATUS_FLOWS.items():
		if not frappe.db.exists("DocType", doctype) or _has_workflow(doctype):
			continue
		try:
			rows = query(
				doctype,
				[[field, "=", value], ["docstatus", "=", 0], [approver, "=", user]],
				["name", "creation"],
				"creation asc",
			)
		except (ToolError, frappe.PermissionError):
			continue
		found += [(doctype, r.name, r.creation, "status") for r in rows]
	unique = {}
	for row in sorted(found, key=lambda f: get_datetime(f[2])):
		unique.setdefault(row[:2], row)
	return list(unique.values())


def _why_not():
	"""Why this user cannot decide from here, or None."""
	try:
		check_write_access()
	except ToolError as e:
		return str(e)
	if safety.drafts_only():
		return _("MCP Settings allow drafts only: decide in ERPNext")
	return None


def open_to_me(doctype, name, kind):
	"""(doc, actions, state) when the signed-in user can decide this document now, else None."""
	try:
		doc = _load(check_doctype(doctype), name, "read")
		if kind == "status":
			approver, field, waiting = STATUS_FLOWS[doctype]
			mine = (
				doc.docstatus == 0 and doc.get(field) == waiting and doc.get(approver) == frappe.session.user
			)
			return (doc, _status_actions(), None) if mine else None
		actions = available_actions(doc)
		field = frappe.get_cached_doc("Workflow", _has_workflow(doctype)).workflow_state_field
		return (doc, actions, doc.get(field)) if actions else None
	except Exception:
		# deleted, blocked for the assistant, or its workflow is gone: not this user's to decide here
		frappe.clear_last_message() if frappe.message_log else None
		return None


def count_waiting(limit=20, scan=200):
	"""How many documents wait for the signed-in user, up to `limit`. Rows left behind by deleted documents are
	looked past, `scan` rows at most."""
	found = 0
	for doctype, name, _since, kind in _waiting(frappe.session.user)[:scan]:
		found += bool(open_to_me(doctype, name, kind))
		if found >= limit:
			break
	return found


def waiting_approvals(*, limit=None):
	limit = clamp_limit(limit or 20)
	cards, more = [], 0
	for doctype, name, since, kind in _waiting(frappe.session.user):
		if len(cards) >= limit:
			more += 1
			continue
		if found := open_to_me(doctype, name, kind):
			doc, actions, state = found
			cards.append(_card(doc, actions, since, state))
	return jsonable({"approvals": cards, "more": more, "cannot_decide": _why_not()})


def _decide_by_status(doctype, name, action):
	approver, field, waiting = STATUS_FLOWS[doctype]

	def work():
		meta = _check_doctype(doctype, "submit")
		doc = _load(meta, name, "submit")
		if doc.docstatus != 0 or doc.get(field) != waiting:
			raise ToolError(_("{0} {1} has been decided already").format(doctype, name))
		if doc.get(approver) != frappe.session.user:
			raise ToolError(_("{0} {1} waits for another approver").format(doctype, name))
		doc.set(field, "Approved" if action == "Approve" else "Rejected")
		doc.submit()
		return doc, _("Approved") if action == "Approve" else _("Rejected"), _result(doc)

	return _run("decide_approval", {"doctype": doctype, "name": name, "action": action}, work)


def decide_approval(*, doctype, name, action, modified, comment=None):
	check_write_access()
	if reason := _why_not():
		raise ToolError(reason)
	meta = check_doctype(doctype)
	doc = _load(meta, name, "read")
	if cstr(doc.modified) != cstr(modified):
		raise ToolError(
			_("{0} {1} was changed after you opened it. Look at it again before you decide").format(
				meta.name, name
			)
		)
	if _has_workflow(meta.name):
		out = workflow_action(doctype=meta.name, name=name, action=action, comment=comment)
		return {"doctype": meta.name, "name": name, "done": action, "state": out["workflow"]["state"]}
	if meta.name not in STATUS_FLOWS:
		raise ToolError(_("{0} is not something to approve: it has no active workflow").format(meta.name))
	if action not in ("Approve", "Reject"):
		raise ToolError(_("action must be Approve or Reject"))
	_decide_by_status(meta.name, name, action)
	if comment and cstr(comment).strip():
		frappe.get_doc(meta.name, name).add_comment(
			"Comment", frappe.utils.escape_html(cstr(comment).strip())
		)
	return {
		"doctype": meta.name,
		"name": name,
		"done": action,
		"state": _("Approved") if action == "Approve" else _("Rejected"),
	}


APPROVAL_TOOLS = {
	"waiting_approvals": {
		"func": waiting_approvals,
		"annotations": READ_ANNOTATIONS,
		"title": "Waiting Approvals",
		"description": (
			"Documents that wait for the signed-in user's own decision, oldest first: those under a workflow with an "
			"action open to them, and leave applications and expense claims that name them as approver. Each comes "
			"with who and how much, its main facts, first lines, attachments and the actions open to them."
		),
		"inputSchema": schema(
			{"limit": {"type": "integer", "description": "At most this many (default 20)"}}
		),
	},
	"decide_approval": {
		"func": decide_approval,
		"annotations": WRITE_ANNOTATIONS,
		"title": "Decide Approval",
		"description": (
			"Take one decision on a waiting approval, by its action's name as listed. Pass the modified value the list "
			"gave: a document changed since then is refused, so nobody approves what they did not see. Some decisions "
			"also submit the document. Needs Allow Write; refused in Drafts Only mode."
		),
		"inputSchema": schema(
			{
				"doctype": _DOCTYPE,
				"name": _NAME,
				"action": {
					"type": "string",
					"description": "The action as listed, e.g. 'Approve' or 'Reject'",
				},
				"modified": {"type": "string", "description": "The modified value from the list"},
				"comment": {
					"type": "string",
					"description": "The user's reason, for the document's timeline",
				},
			},
			["doctype", "name", "action", "modified"],
		),
	},
}
