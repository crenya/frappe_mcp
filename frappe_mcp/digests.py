"""Scheduled summary emails (MCP Digest): run a read-only summary tool as a named user and email
the result. No language model is involved, so digests work whichever MCP client people use; the
email names a playbook to run in that client as the next step.
"""

import json
from urllib.parse import quote

import frappe
from frappe import _
from frappe.utils import escape_html, flt, get_url, getdate, now_datetime, today, validate_email_address

from frappe_mcp import audit, day_tools
from frappe_mcp.guards import ToolError
from frappe_mcp.settings import get_settings
from frappe_mcp.tools import TOOLS, call_tool

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MAX_EMAIL_ROWS = 30

# (heading, path into the tool result, columns) per summary tool; my_day has its own layout
LAYOUT = {
	"my_day": [],
	"receivables_summary": [
		(
			"Customers, most overdue first",
			("rows",),
			["customer_name", "currency", "overdue", "1_30", "31_60", "61_90", "over_90", "max_days_overdue"],
		),
	],
	"overdue_purchase_orders": [
		("Suppliers", ("suppliers",), ["supplier_name", "orders", "max_days_late"]),
		(
			"Late purchase orders",
			("rows",),
			[
				"name",
				"supplier_name",
				"schedule_date",
				"days_late",
				"per_received",
				"currency",
				"grand_total",
			],
		),
	],
	"crm_pipeline": [
		(
			"Open opportunities by stage",
			("opportunities", "by_stage"),
			["sales_stage", "count", "amount", "weighted"],
		),
		(
			"Past expected closing",
			("opportunities", "past_expected_closing"),
			[
				"name",
				"party_name",
				"sales_stage",
				"opportunity_amount",
				"expected_closing",
				"days_past_closing",
			],
		),
		(
			"Idle opportunities",
			("opportunities", "stale"),
			["name", "party_name", "sales_stage", "days_idle"],
		),
		(
			"Leads not contacted",
			("leads", "not_contacted"),
			["lead_name", "company_name", "source", "lead_owner", "days_waiting"],
		),
		(
			"Open deals by status (Frappe CRM)",
			("crm_deals", "by_status"),
			["status", "count", "amount", "weighted"],
		),
		(
			"Deals past expected closure",
			("crm_deals", "past_expected_closing"),
			["name", "organization", "status", "deal_owner", "expected_closure_date", "days_past_closing"],
		),
		(
			"Deals with a failed SLA",
			("crm_deals", "sla_failed"),
			["name", "organization", "status", "deal_owner"],
		),
		(
			"CRM leads not contacted",
			("crm_leads", "not_contacted"),
			["lead_name", "organization", "source", "lead_owner", "days_waiting"],
		),
	],
	"hr_overview": [
		(
			"On leave today",
			("leave", "on_leave_today"),
			["employee_name", "department", "leave_type", "from_date", "to_date"],
		),
		(
			"Leave waiting for approval",
			("leave", "pending_approval"),
			["employee_name", "leave_type", "from_date", "to_date", "leave_approver", "days_waiting"],
		),
		("Attendance not marked", ("attendance", "not_marked"), ["employee_name", "department"]),
		(
			"Expense claims waiting for approval",
			("expense_claims", "oldest"),
			["employee_name", "total_claimed_amount", "expense_approver", "days_waiting"],
		),
		("Coming up", ("upcoming",), ["date", "event", "employee_name", "department"]),
	],
	"stock_reorder": [
		(
			"To reorder, most urgent first",
			("rows",),
			[
				"item_code",
				"item_name",
				"warehouse",
				"projected_qty",
				"days_of_cover",
				"suggested_qty",
				"material_request_type",
				"estimated_value",
				"reason",
			],
		),
	],
	"support_queue": [
		(
			"SLA breached",
			("sla_breached",),
			["name", "subject", "priority", "customer", "resolution_by", "age_hours"],
		),
		("SLA at risk", ("sla_at_risk",), ["name", "subject", "priority", "resolution_by", "assigned_to"]),
		("Unassigned", ("unassigned",), ["name", "subject", "priority", "customer", "age_hours"]),
		(
			"Awaiting first response",
			("awaiting_first_response",),
			["name", "subject", "raised_by", "age_hours"],
		),
	],
}


def _arguments(digest):
	try:
		args = json.loads(digest.arguments or "{}")
	except ValueError:
		frappe.throw(_("Arguments must be valid JSON"))
	if not isinstance(args, dict):
		frappe.throw(_("Arguments must be a JSON object"))
	return args


def _recipients(digest):
	return [
		line.strip() for line in (digest.recipients or "").replace(",", "\n").splitlines() if line.strip()
	]


def validate_digest(digest):
	if digest.tool not in LAYOUT:
		frappe.throw(_("Unsupported summary {0}").format(digest.tool))
	args = _arguments(digest)
	allowed = set(TOOLS[digest.tool]["inputSchema"]["properties"])
	unknown = set(args) - allowed
	if unknown:
		frappe.throw(
			_("Unknown argument(s) for {0}: {1}. Allowed: {2}").format(
				digest.tool, ", ".join(sorted(unknown)), ", ".join(sorted(allowed))
			)
		)
	recipients = _recipients(digest)
	if not recipients:
		frappe.throw(_("Add at least one recipient"))
	for email in recipients:
		validate_email_address(email, throw=True)


def is_due_now(digest, now=None):
	"""Hourly check: due today, the send hour has come, and not yet sent today."""
	now = now or now_datetime()
	if not is_due(digest, now.date()):
		return False
	if now.hour < (digest.send_at_hour or 0):
		return False
	return not digest.last_sent or getdate(digest.last_sent) < now.date()


def is_due(digest, day=None):
	day = getdate(day or today())
	if digest.frequency == "Daily":
		return True
	if digest.frequency == "Weekly":
		return WEEKDAYS[day.weekday()] == (digest.day_of_week or "Monday")
	return digest.frequency == "Monthly" and day.day == 1


def previous_snapshot(digest):
	"""What the last my_day email listed, or None when there was none (or it cannot be read)."""
	try:
		snapshot = json.loads(digest.get("snapshot") or "null")
	except ValueError:
		return None
	return snapshot if isinstance(snapshot, dict) else None


def build(digest, extra=None):
	"""Run the summary as digest.run_as (with the endpoint's access rules) and return the result."""
	from frappe_mcp.api import _check_access, _Denied

	user = frappe.session.user
	frappe.set_user(digest.run_as)
	try:
		try:
			_check_access(get_settings(), digest.run_as)
		except _Denied as e:
			raise ToolError(e.message)
		return call_tool(digest.tool, {**_arguments(digest), **(extra or {})})
	finally:
		frappe.set_user(user)


def _cell(value):
	if isinstance(value, float):
		value = f"{value:,.2f}"
	return escape_html("" if value is None else str(value))


def _get(result, path):
	"""The rows at `path`, or the {"error": ...} of the part that failed on the way."""
	for key in path:
		if not isinstance(result, dict) or result.get("error"):
			return result
		result = result.get(key)
	return result


def _desk_url(doctype, name):
	return get_url(f"/app/{frappe.scrub(doctype).replace('_', '-')}/{quote(str(name))}")


def change_text(change, since_label):
	"""'new', '▲ 3 since yesterday' or '▼ 2 since yesterday' for an item's change; '' when unchanged."""
	status = (change or {}).get("status")
	if status == "new":
		return _("new")
	if status == "up":
		return f"▲ {change['delta']} {since_label}"
	if status == "down":
		return f"▼ {-change['delta']} {since_label}"
	return ""


def _render_my_day(digest, result):
	"""The morning summary: a short list a person reads on the phone, each item with its records and
	the pages to open; the prompt is what to ask the assistant to fix it."""
	link = "color:#2563eb"
	items = result.get("items") or []
	first = escape_html((result.get("user") or {}).get("first_name") or "")
	count = result.get("item_count") or len(items)
	parts = [f"<p>{_('Good morning {0},').format(first) if first else _('Good morning,')}</p>"]
	if not items:
		parts.append(f"<p>{_('Nothing needs you today.')}</p>")
	else:
		parts.append(
			"<p><b>"
			+ (_("1 thing needs you today.") if count == 1 else _("{0} things need you today.").format(count))
			+ "</b></p>"
		)
	since_label = _("since yesterday") if digest.frequency == "Daily" else _("since the last summary")
	for item in items:
		dot = {"high": "#dc2626", "medium": "#d97706"}.get(item.get("severity"), "#6b7280")
		lines = [
			f"<div style='margin:0 0 16px;padding-left:10px;border-left:3px solid {dot}'>"
			f"<b>{escape_html(item.get('title') or '')}</b>"
		]
		change = change_text(item.get("change"), since_label)
		if change:
			lines.append(f" <span style='color:#2563eb'>{escape_html(change)}</span>")
		if item.get("detail"):
			lines.append(f"<br><span style='color:#555'>{escape_html(item['detail'])}</span>")
		refs = [
			f"<a style='{link}' href='{escape_html(_desk_url(r['doctype'], r['name']))}'>{escape_html(r.get('label') or r['name'])}</a>"
			for r in item.get("records") or []
			if r.get("doctype") and r.get("name")
		]
		if refs:
			lines.append("<br>" + ", ".join(refs))
		opens = [
			f"<a style='{link}' href='{escape_html(get_url(a['open']))}'>{escape_html(a['label'])}</a>"
			for a in item.get("actions") or []
			if a.get("open")
		]
		if opens:
			lines.append("<br>" + " · ".join(opens))
		if item.get("prompt"):
			lines.append(
				f"<br><span style='color:#555'>{_('Ask your assistant')}: “{escape_html(item['prompt'])}”</span>"
			)
		lines.append("</div>")
		parts.append("".join(lines))
	cleared = result.get("cleared") or []
	if cleared:
		parts.append(
			f"<p><b>{_('Cleared since yesterday') if digest.frequency == 'Daily' else _('Cleared since the last summary')}</b></p><ul>"
			+ "".join(f"<li>{escape_html(c.get('title') or '')}</li>" for c in cleared)
			+ "</ul>"
		)
	if count > len(items):
		parts.append(f"<p>{_('{0} more in your assistant.').format(count - len(items))}</p>")
	parts.append(
		f"<p style='color:#888'>{_('Only what you may see in {0} is included. Turn this email off by asking your assistant to stop the morning summary, or in MCP Digest.').format(escape_html(get_url()))}</p>"
	)
	return "".join(parts)


def render(digest, result):
	if digest.tool == "my_day":
		return _render_my_day(digest, result)
	style = "border:1px solid #ddd;padding:4px 8px;text-align:left"
	parts = [f"<p>{escape_html(digest.title)}: {_('as of')} {_cell(result.get('as_of'))}</p>"]
	totals = result.get("totals_by_currency")
	if totals:
		cols = ["outstanding", "overdue", "1_30", "31_60", "61_90", "over_90"]
		head = "".join(f"<th style='{style}'>{c}</th>" for c in ["currency", *cols])
		body = "".join(
			"<tr>"
			+ f"<td style='{style}'>{_cell(cur)}</td>"
			+ "".join(f"<td style='{style}'>{_cell(flt(t.get(c)))}</td>" for c in cols)
			+ "</tr>"
			for cur, t in totals.items()
		)
		parts.append(
			f"<h4>{_('Totals')}</h4><table style='border-collapse:collapse'><tr>{head}</tr>{body}</table>"
		)
	for heading, path, cols in LAYOUT[digest.tool]:
		if path[0] not in result:  # a part for an app the site does not have (e.g. Frappe CRM)
			continue
		rows = _get(result, path)
		if isinstance(rows, dict) and rows.get("error"):
			parts.append(f"<h4>{escape_html(heading)}</h4><p>{escape_html(rows['error'])}</p>")
			continue
		if not rows:
			parts.append(f"<h4>{escape_html(heading)}</h4><p>{_('Nothing to report.')}</p>")
			continue
		head = "".join(f"<th style='{style}'>{escape_html(c)}</th>" for c in cols)
		body = "".join(
			"<tr>" + "".join(f"<td style='{style}'>{_cell(row.get(c))}</td>" for c in cols) + "</tr>"
			for row in rows[:MAX_EMAIL_ROWS]
		)
		more = (
			f"<p>{_('{0} more not shown.').format(len(rows) - MAX_EMAIL_ROWS)}</p>"
			if len(rows) > MAX_EMAIL_ROWS
			else ""
		)
		parts.append(
			f"<h4>{escape_html(heading)}</h4><table style='border-collapse:collapse'><tr>{head}</tr>{body}</table>{more}"
		)
	if digest.playbook:
		parts.append(
			"<p>"
			+ _(
				"Next step: in your AI assistant, run the playbook <b>{0}</b> (or ask it to list your playbooks)."
			).format(escape_html(digest.playbook))
			+ "</p>"
		)
	parts.append(
		f"<p style='color:#888'>{_('Built with the permissions of {0}.').format(escape_html(digest.run_as))}</p>"
	)
	return "".join(parts)


def _subject(digest, result):
	day = getdate(result.get("as_of") or today())
	if digest.tool == "my_day":
		n = result.get("item_count") or 0
		return _("Your day: {0} to do ({1})").format(n, day) if n else _("Your day ({0})").format(day)
	return f"{digest.title} ({day})"


def send(digest):
	"""Build and email one digest; records the outcome on the digest and in MCP Request Log."""
	status, error = "Success", None
	try:
		earlier = previous_snapshot(digest) if digest.tool == "my_day" else None
		result = build(digest, {"since": earlier}) if earlier is not None else build(digest)
		# remembered for the next summary; a result cut short by the item limit is not a full picture
		items = result.get("items") or []
		complete = digest.tool == "my_day" and (result.get("item_count") or len(items)) == len(items)
		snapshot = json.dumps(day_tools.snapshot_of(items)) if complete else None
		if digest.skip_when_empty and digest.tool == "my_day" and not items and not result.get("cleared"):
			values = {"last_sent": now_datetime(), "last_status": _("Nothing to report; not sent")}
			if snapshot is not None:
				values["snapshot"] = snapshot
			frappe.db.set_value("MCP Digest", digest.name, values, update_modified=False)
			return _("Nothing to report; not sent")
		frappe.sendmail(
			recipients=_recipients(digest),
			subject=_subject(digest, result),
			message=render(digest, result),
			reference_doctype="MCP Digest",
			reference_name=digest.name,
		)
		message = _("Sent to {0}").format(", ".join(_recipients(digest)))
		if snapshot is not None:
			frappe.db.set_value("MCP Digest", digest.name, "snapshot", snapshot, update_modified=False)
	except ToolError as e:
		status, error = "Error", str(e)
		message = _("Not sent: {0}").format(error)
	frappe.db.set_value(
		"MCP Digest",
		digest.name,
		{"last_sent": now_datetime(), "last_status": message},
		update_modified=False,
	)
	audit.insert_log(
		user=digest.run_as,
		method="digest",
		tool=digest.tool,
		status=status,
		error=error,
		reference_doctype="MCP Digest",
		reference_name=digest.name,
	)
	return message


def send_due_digests():
	"""Hourly scheduler job: each digest goes out once on its day, from its send hour."""
	now = now_datetime()
	for name in frappe.get_all("MCP Digest", filters={"enabled": 1}, pluck="name"):
		digest = frappe.get_doc("MCP Digest", name)
		if not is_due_now(digest, now):
			continue
		try:
			send(digest)
			frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title=f"frappe_mcp digest {name} failed")


@frappe.whitelist(methods=["POST"])
def send_now(name):
	frappe.only_for("System Manager")
	digest = frappe.get_doc("MCP Digest", name)
	digest.check_permission("write")
	return send(digest)
