"""follow_metric: a user asks to be told when a number passes a level (a count of records, or the
sum of a numeric field, under the same filters count_documents and aggregate take). Each alert is an
MCP Metric Alert owned by the user. An hourly job evaluates every enabled alert as its owner, with
the same counting and summing code the tools use, and emails the owner once when the value crosses
the level. Crossed alerts also show on Today (my_day). No language model is involved.
"""

import json

import frappe
from frappe import _
from frappe.utils import escape_html, flt, get_url, now_datetime

from frappe_mcp import phones
from frappe_mcp.guards import ToolError, check_write_access, validate_filters
from frappe_mcp.utils import jsonable, schema

DOCTYPE = "MCP Metric Alert"
MAX_ALERTS_PER_USER = 20
MEASURES = ("count", "sum")
OPERATORS = {
	">": lambda value, threshold: value > threshold,
	">=": lambda value, threshold: value >= threshold,
	"<": lambda value, threshold: value < threshold,
	"<=": lambda value, threshold: value <= threshold,
}
LIST_FIELDS = [
	"name",
	"label",
	"reference_doctype",
	"measure",
	"field",
	"filters",
	"op",
	"threshold",
	"enabled",
	"state",
	"last_value",
	"last_checked",
	"last_alerted",
]


# ------------------------------------------------------------------ pure rules


def is_crossed(value, op, threshold) -> bool:
	"""Whether `value` is on the alert side of `threshold`."""
	if op not in OPERATORS:
		raise ToolError(_("op must be one of {0}").format(", ".join(OPERATORS)))
	return bool(OPERATORS[op](flt(value), flt(threshold)))


def next_state(previous, crossed) -> tuple[str, bool]:
	"""(new state, whether to email now). The email goes out only when the state goes from ok to
	crossed, so a value that stays over the level does not email again until it has gone back."""
	state = "crossed" if crossed else "ok"
	return state, state == "crossed" and previous != "crossed"


def number_text(value) -> str:
	value = flt(value)
	return f"{value:,.0f}" if value == int(value) else f"{value:,.2f}"


def condition_text(alert) -> str:
	what = _("count") if alert.measure == "count" else _("sum of {0}").format(alert.field)
	return f"{what} {alert.op} {number_text(alert.threshold)}"


# ------------------------------------------------------------------ evaluation


def _filters(alert):
	try:
		return json.loads(alert.filters) if alert.filters else None
	except ValueError:
		return None


def compute(doctype, measure, field=None, filters=None):
	"""(value, basis) from the same code the count_documents and aggregate tools run, as the current user."""
	from frappe_mcp.tools import aggregate, count_documents

	if measure == "count":
		result = count_documents(doctype=doctype, filters=filters)
		return flt(result["count"]), result["basis"]
	result = aggregate(doctype=doctype, metrics=[{"function": "sum", "field": field}], filters=filters)
	row = (result.get("rows") or [{}])[0]
	value = next((v for k, v in row.items() if k.startswith("sum_")), 0)
	return flt(value), result["basis"]


def _email(alert, value, basis):
	filters = basis.get("filters") or []
	scope = escape_html(basis["doctype"]) + (" (" + escape_html("; ".join(filters)) + ")" if filters else "")
	user = frappe.db.get_value("User", alert.user, "email") or alert.user
	frappe.sendmail(
		recipients=[user],
		subject=_("Alert: {0} is {1}").format(alert.label, number_text(value)),
		message=(
			f"<p><b>{escape_html(alert.label)}</b> {_('is now')} <b>{number_text(value)}</b>; "
			f"{_('you asked to be told when it is')} {escape_html(condition_text(alert))}.</p>"
			f"<p>{_('Counted from')}: {scope}.</p>"
			f"<p><a style='color:#2563eb' href='{escape_html(get_url(basis['open']))}'>{_('Open the list')}</a></p>"
			f"<p style='color:#888'>{_('Stop this alert by asking your assistant to stop following it.')}</p>"
		),
		reference_doctype=DOCTYPE,
		reference_name=alert.name,
	)


def evaluate(alert, *, notify=True):
	"""Evaluate one alert as the current user and store the outcome. The owner is emailed once when
	the state goes from ok to crossed; when the email cannot be sent the alert stays ok, so the next
	run tries again."""
	value, basis = compute(alert.reference_doctype, alert.measure, alert.field, _filters(alert))
	state, send = next_state(alert.state, is_crossed(value, alert.op, alert.threshold))
	values = {"last_value": value, "last_checked": now_datetime()}
	alerted = False
	if send and notify:
		try:
			_email(alert, value, basis)
			alerted = True
			values["last_alerted"] = now_datetime()
			phones.on_metric_alert(alert.user)
		except Exception:
			frappe.log_error(title=f"frappe_mcp metric alert {alert.name} email failed")
			state = alert.state
	values["state"] = state
	frappe.db.set_value(DOCTYPE, alert.name, values, update_modified=False)
	alert.update(values)
	return {"value": value, "state": state, "emailed": alerted, "basis": basis}


def evaluate_all():
	"""Hourly job: every enabled alert, as its owner (with the endpoint's access rules)."""
	from frappe_mcp.api import _check_access, _Denied
	from frappe_mcp.settings import get_settings

	settings = get_settings()
	restore = frappe.session.user
	for row in frappe.get_all(DOCTYPE, filters={"enabled": 1}, fields=["name", "user"]):
		if not frappe.db.get_value("User", row.user, "enabled"):
			continue
		frappe.set_user(row.user)
		try:
			_check_access(settings, row.user)
			evaluate(frappe.get_doc(DOCTYPE, row.name))
			frappe.db.commit()
		except _Denied:
			continue
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title=f"frappe_mcp metric alert {row.name} failed")
		finally:
			frappe.set_user(restore)


def has_permission(doc, ptype=None, user=None, **kwargs):
	"""Each user sees and changes only their own alerts; System Managers see all. Never None."""
	user = user or frappe.session.user
	if "System Manager" in frappe.get_roles(user):
		return True
	return doc.get("user") == user


# ------------------------------------------------------------------ the tool


def _mine(user):
	return frappe.get_list(DOCTYPE, filters={"user": user}, fields=LIST_FIELDS, order_by="creation asc")


def _shown(row):
	return {
		"name": row.name,
		"label": row.label,
		"doctype": row.reference_doctype,
		"measure": row.measure,
		"field": row.field or None,
		"filters": _filters(row),
		"op": row.op,
		"threshold": row.threshold,
		"enabled": bool(row.enabled),
		"state": row.state,
		"last_value": row.last_value,
		"last_checked": row.last_checked,
		"last_alerted": row.last_alerted,
		"condition": condition_text(row),
	}


def _add(user, label, doctype, measure, field, filters, op, threshold):
	check_write_access()
	if not isinstance(label, str) or not label.strip():
		raise ToolError(_("label is required: say what the number is in the user's words"))
	if not doctype:
		raise ToolError(_("doctype is required"))
	if measure not in MEASURES:
		raise ToolError(_("measure must be count or sum"))
	if measure == "sum" and not field:
		raise ToolError(_("measure sum needs the numeric field to add up"))
	if measure == "count":
		field = None
	if op not in OPERATORS:
		raise ToolError(_("op must be one of {0}").format(", ".join(OPERATORS)))
	if isinstance(threshold, bool) or not isinstance(threshold, int | float):
		raise ToolError(_("threshold must be a number"))
	if len(_mine(user)) >= MAX_ALERTS_PER_USER:
		raise ToolError(
			_("You already follow {0} metrics, the most allowed. Remove one first.").format(
				MAX_ALERTS_PER_USER
			)
		)

	from frappe_mcp.guards import check_doctype

	meta = check_doctype(doctype)
	asked = validate_filters(meta.name, filters)
	# the same code the hourly job runs: a bad field or filter fails here, not silently later
	value, basis = compute(meta.name, measure, field, asked)
	state, _send = next_state(None, is_crossed(value, op, threshold))
	doc = frappe.get_doc(
		{
			"doctype": DOCTYPE,
			"user": user,
			"label": label.strip()[:140],
			"enabled": 1,
			"reference_doctype": meta.name,
			"measure": measure,
			"field": field,
			"filters": json.dumps(asked) if asked else "",
			"op": op,
			"threshold": threshold,
			"state": state,
			"last_value": value,
			"last_checked": now_datetime(),
		}
	)
	doc.insert()
	return {
		"alert": _shown(doc),
		"basis": basis,
		"message": _(
			"You will get an email when {0} is {1}. It is {2} now. Alerts arrive by email and on Today in "
			"the app; they are checked every hour."
		).format(doc.label, condition_text(doc), number_text(value)),
	}


def _find(user, name, label):
	rows = _mine(user)
	if name:
		found = [r for r in rows if r.name == name]
	elif label:
		found = [r for r in rows if r.label.lower() == str(label).strip().lower()]
	else:
		raise ToolError(_("Say which alert to remove, by name or label. Use action list to see them."))
	if not found:
		raise ToolError(_("No alert of yours matches that. Use action list to see them."))
	if len(found) > 1:
		raise ToolError(
			_("More than one alert has that label; remove it by name: {0}").format(
				", ".join(r.name for r in found)
			)
		)
	return found[0]


def follow_metric(
	*,
	action,
	label=None,
	doctype=None,
	measure=None,
	field=None,
	filters=None,
	op=None,
	threshold=None,
	name=None,
):
	user = frappe.session.user
	if user == "Guest":
		raise ToolError(_("Sign in first."))
	if action not in ("add", "list", "remove", "check"):
		raise ToolError(_("action must be add, list, remove or check"))
	if action == "add":
		return jsonable(_add(user, label, doctype, measure, field, filters, op, threshold))
	if action == "list":
		return jsonable({"alerts": [_shown(r) for r in _mine(user)], "limit": MAX_ALERTS_PER_USER})
	if action == "remove":
		row = _find(user, name, label)
		frappe.delete_doc(DOCTYPE, row.name)
		return jsonable(
			{"removed": row.label, "message": _("You will no longer be told about {0}.").format(row.label)}
		)

	# check: run now as this user; the email is for the hourly job, the answer is right here
	results = []
	for row in _mine(user):
		if not row.enabled:
			continue
		entry = {"name": row.name, "label": row.label, "condition": condition_text(row)}
		try:
			doc = frappe.get_doc(DOCTYPE, row.name)
			outcome = evaluate(doc, notify=False)
			entry.update(value=outcome["value"], state=outcome["state"], basis=outcome["basis"])
		except ToolError as e:
			frappe.clear_last_message()
			entry["error"] = str(e)
		results.append(entry)
	return jsonable({"alerts": results})


METRIC_TOOLS = {
	"follow_metric": {
		"func": follow_metric,
		"annotations": {
			"readOnlyHint": False,
			"destructiveHint": False,
			"idempotentHint": False,
			"openWorldHint": False,
		},
		"title": "Follow a metric",
		"description": (
			"Tell the user when a number passes a level. action add sets up an alert on a count of records "
			"or the sum of a numeric field of one DocType, under filters written as when reading the number "
			"(use the same filters you used to read it), with an operator "
			"(>, >=, <, <=) and a threshold; label is the user's own words for the number. The alert is "
			"checked every hour as the user, with the user's permissions, and emails them once when the "
			"value crosses the level (not again until it has gone back and crossed again); crossed alerts "
			"also show on Today. Alerts arrive by email and on Today only: never promise push "
			"notifications. list shows the user's alerts with their last value and state; remove deletes "
			"one by name or label; check evaluates the user's alerts now and returns the values. Each user "
			"can follow up to 20 metrics. Adding needs write access like the morning summary; list, check "
			"and remove always work."
		),
		"inputSchema": schema(
			{
				"action": {"type": "string", "enum": ["add", "list", "remove", "check"]},
				"label": {
					"type": "string",
					"description": "The user's words for the number, e.g. 'Overdue invoices'",
				},
				"doctype": {"type": "string", "description": "DocType name, e.g. 'Sales Invoice'"},
				"measure": {
					"type": "string",
					"enum": list(MEASURES),
					"description": "count records, or sum a field",
				},
				"field": {"type": "string", "description": "The numeric field to add up when measure is sum"},
				"filters": {
					"description": (
						"Either an object {fieldname: value | [operator, value]} or a list of "
						"[fieldname, operator, value], as when counting records."
					),
					"type": ["object", "array"],
				},
				"op": {"type": "string", "enum": list(OPERATORS)},
				"threshold": {"type": "number"},
				"name": {"type": "string", "description": "An alert's name from list, for remove"},
			},
			["action"],
		),
	},
}
