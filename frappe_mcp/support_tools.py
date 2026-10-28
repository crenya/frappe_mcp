"""Read-only Helpdesk answer: the open ticket queue with SLA risk, for Frappe Helpdesk (HD Ticket)
or, without it, ERPNext Support (Issue)."""

import json

import frappe
from frappe import _
from frappe.utils import add_to_date, get_datetime, now_datetime

from frappe_mcp.business_tools import MAX_SCANNED, readable_fields
from frappe_mcp.guards import ToolError, add_reference_filters, check_doctype, clamp_limit, is_blocked
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import READ_ANNOTATIONS

TICKET_DOCTYPES = ("HD Ticket", "Issue")
CLOSED = ["Resolved", "Closed"]
AT_RISK_HOURS = 4


def ticket_doctype():
	"""HD Ticket when Frappe Helpdesk is installed and readable, else Issue."""
	for doctype in TICKET_DOCTYPES:
		if (
			frappe.db.exists("DocType", doctype)
			and not is_blocked(doctype)
			and frappe.has_permission(doctype, "read")
		):
			return doctype
	raise ToolError(_("No readable ticket DocType (HD Ticket or Issue)"))


def _assignees(row):
	try:
		return json.loads(row.get("_assign") or "[]")
	except ValueError:
		return []


def support_queue(*, team=None, priority=None, assigned_to=None, limit=None):
	doctype = ticket_doctype()
	limit = clamp_limit(limit)
	team_field = "agent_group" if doctype == "HD Ticket" else "issue_type"
	filters = [["status", "not in", CLOSED]]
	if team:
		if not readable_fields(doctype, [team_field]):
			raise ToolError(_("{0} has no readable {1}").format(doctype, team_field))
		filters.append([team_field, "=", team])
	if priority:
		filters.append(["priority", "=", priority])
	if assigned_to:
		filters.append(["_assign", "like", f'%"{assigned_to}"%'])

	meta = check_doctype(doctype)
	fields = readable_fields(
		doctype,
		[
			"name",
			"subject",
			"status",
			"priority",
			team_field,
			"customer",
			"raised_by",
			"opening_date",
			"first_responded_on",
			"response_by",
			"resolution_by",
			"agreement_status",
			"creation",
			"modified",
		],
	)
	# _assign is a standard column, readable wherever the row is (list views show it)
	rows = frappe.get_list(
		doctype,
		filters=add_reference_filters(meta, filters),
		fields=[*fields, "_assign"],
		order_by="creation asc",
		limit_page_length=MAX_SCANNED,
	)

	now = now_datetime()
	soon = add_to_date(now, hours=AT_RISK_HOURS)
	by_status, by_priority = {}, {}
	breached, at_risk, unassigned, no_response = [], [], [], []
	for row in rows:
		by_status[row.status] = by_status.get(row.status, 0) + 1
		key = row.get("priority") or _("(none)")
		by_priority[key] = by_priority.get(key, 0) + 1
		row.assigned_to = _assignees(row)
		row.pop("_assign", None)
		row.age_hours = round((now - get_datetime(row.creation)).total_seconds() / 3600, 1)
		due = row.get("resolution_by")
		if row.get("agreement_status") == "Failed" or (due and get_datetime(due) < now):
			breached.append(row)
		elif due and get_datetime(due) <= soon:
			at_risk.append(row)
		if not row.assigned_to:
			unassigned.append(row)
		if "first_responded_on" in row and not row.first_responded_on:
			no_response.append(row)

	return jsonable(
		{
			"doctype": doctype,
			"open_count": len(rows),
			"by_status": by_status,
			"by_priority": by_priority,
			"sla_breached": breached[:limit],
			"sla_at_risk": at_risk[:limit],
			"at_risk_rule": _("resolution due within {0} hours").format(AT_RISK_HOURS),
			"unassigned": unassigned[:limit],
			"awaiting_first_response": no_response[:limit],
			"oldest": rows[:limit],
		}
	)


SUPPORT_TOOLS = {
	"support_queue": {
		"func": support_queue,
		"requires_any": list(TICKET_DOCTYPES),
		"annotations": READ_ANNOTATIONS,
		"title": "Support Queue",
		"description": (
			"Open helpdesk tickets (Frappe Helpdesk HD Ticket, or ERPNext Issue) by status and priority, "
			"with SLA breached and at-risk tickets, unassigned tickets, tickets awaiting a first response "
			"and the oldest open ones. Use for helpdesk triage and support reviews."
		),
		"inputSchema": schema(
			{
				"team": {
					"type": "string",
					"description": "HD Team (agent_group) or, for Issue, the issue type",
				},
				"priority": {"type": "string"},
				"assigned_to": {
					"type": "string",
					"description": "User ID: only tickets assigned to this agent",
				},
				"limit": {
					"type": "integer",
					"minimum": 1,
					"description": "Max rows per list (capped by MCP Settings)",
				},
			}
		),
	},
}
