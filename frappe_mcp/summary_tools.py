"""morning_summary: the signed-in user switches their own morning summary email on or off (an MCP
Digest of my_day, run as themselves, sent to their own address). It changes nothing but that digest.
Switching it on is a change, so it needs write access like any other (MCP Settings > Allow Write and
Write Allowed Roles); status and off are always allowed, so nobody is stuck with an email they can't stop."""

import frappe
from frappe import _
from frappe.utils import cint, get_fullname

from frappe_mcp.guards import ToolError, check_write_access
from frappe_mcp.utils import jsonable, schema

DEFAULT_HOUR = 7


def _own_digest(user):
	return frappe.db.get_value("MCP Digest", {"run_as": user, "tool": "my_day"}, "name")


def _state(user, name):
	if not name:
		return {"on": False, "hour": None, "email": frappe.db.get_value("User", user, "email")}
	d = frappe.db.get_value(
		"MCP Digest", name, ["enabled", "send_at_hour", "recipients", "last_sent", "last_status"], as_dict=True
	)
	return {
		"on": bool(d.enabled),
		"hour": d.send_at_hour,
		"email": d.recipients,
		"last_sent": d.last_sent,
		"last_status": d.last_status,
	}


def morning_summary(*, action="status", hour=None):
	user = frappe.session.user
	if user == "Guest":
		raise ToolError(_("Sign in first."))
	if action not in ("status", "on", "off"):
		raise ToolError(_("action must be status, on or off"))
	name = _own_digest(user)
	if action == "status":
		return jsonable(_state(user, name))
	if action == "off":
		if name:
			frappe.db.set_value("MCP Digest", name, "enabled", 0)
		return jsonable({**_state(user, name), "message": _("The morning summary is off.")})

	check_write_access()
	if hour is not None and not 0 <= cint(hour) <= 23:
		raise ToolError(_("hour must be 0 to 23"))
	email = frappe.db.get_value("User", user, "email")
	if not email:
		raise ToolError(_("Your user has no email address to send the summary to."))
	doc = frappe.get_doc("MCP Digest", name) if name else frappe.new_doc("MCP Digest")
	doc.update(
		{
			"title": _("Morning summary ({0})").format(get_fullname(user)),
			"enabled": 1,
			"tool": "my_day",
			"arguments": "{}",
			"run_as": user,
			"frequency": "Daily",
			"send_at_hour": cint(hour) if hour is not None else (doc.send_at_hour if name else DEFAULT_HOUR),
			"skip_when_empty": 1,
			"recipients": email,
		}
	)
	# a personal setting, limited to the user's own digest and run with their own permissions
	if name:
		doc.save(ignore_permissions=True)
	else:
		doc.insert(ignore_permissions=True)
	return jsonable(
		{
			**_state(user, doc.name),
			"message": _("The morning summary goes to {0} every day from {1}:00 (site time).").format(
				email, doc.send_at_hour
			),
		}
	)


SUMMARY_TOOLS = {
	"morning_summary": {
		"func": morning_summary,
		"annotations": {
			"readOnlyHint": False,
			"destructiveHint": False,
			"idempotentHint": True,
			"openWorldHint": False,
		},
		"title": "Morning summary",
		"description": (
			"The signed-in user's own morning summary email: what needs them today (the my_day items, with "
			"links to each record), sent to their email address once a day. action: status (default), on "
			"(optionally with hour, 0 to 23 in the site's time zone, default 7) or off. It is skipped on days "
			"with nothing to report. Switching it on needs write access; status and off always work. Use it when the user asks to get a daily summary, a morning email, or "
			"to stop it."
		),
		"inputSchema": schema(
			{
				"action": {"type": "string", "enum": ["status", "on", "off"]},
				"hour": {"type": "integer", "minimum": 0, "maximum": 23},
			}
		),
	},
}
