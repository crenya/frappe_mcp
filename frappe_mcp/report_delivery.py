"""Reports by email: email_report sends a statement or report to a client now, and schedule_report
sends one on a daily, weekly or monthly schedule.

Both build the files with report_pdf (the same rows and totals for the PDF and the Excel file) and
send them with Frappe's email. email_report needs Allow Write and Allow Emailing Reports in MCP
Settings, and the user's yes in the app, because it sends data outside the site; it is limited to 30
mails per user per hour. A schedule (MCP Report Schedule) is owned by the user and runs as the owner
in the hourly job, so the owner's permissions apply at send time; its recipients are the owner, site
users who can read the same report themselves, or, for a party statement, the party's own contacts.
No language model is involved.
"""

import calendar
import json
from datetime import datetime, time, timedelta

import frappe
from frappe import _
from frappe.utils import (
	add_days,
	add_months,
	cint,
	escape_html,
	get_first_day,
	get_last_day,
	get_url,
	getdate,
	now_datetime,
	today,
	validate_email_address,
)

from frappe_mcp import report_pdf
from frappe_mcp.guards import ToolError, check_write_access
from frappe_mcp.settings import get_settings
from frappe_mcp.utils import jsonable, schema

DOCTYPE = "MCP Report Schedule"
MAX_SCHEDULES_PER_USER = 20
MAX_RECIPIENTS = 10
MAX_EMAILS_PER_HOUR = 30
RATE_KEY = "frappe_mcp_report_mail"
FREQUENCIES = ("Daily", "Weekly", "Monthly")
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
PERIODS = (
	"Yesterday",
	"Today",
	"This month to date",
	"Last month",
	"Financial year to date",
	"As of today",
)
FORMAT_CHOICES = {"PDF": ("pdf",), "Excel": ("xlsx",), "PDF and Excel": ("pdf", "xlsx")}
REPORT_ARGS = (
	"kind",
	"party_type",
	"party",
	"customer",
	"supplier",
	"report_name",
	"preset",
	"filters",
	"style",
	"letter_head",
	"accent",
	"orientation",
	"company",
)


# ------------------------------------------------------------------ pure rules


def latest_slot(frequency, weekday, day_of_month, hour, now):
	"""The most recent moment, not after `now`, at which a schedule is due to send."""
	hour = min(max(cint(hour), 0), 23)
	at = lambda d: datetime.combine(d, time(hour, 0))  # noqa: E731
	today_ = now.date()
	if frequency == "Daily":
		slot = at(today_)
		return slot if slot <= now else slot - timedelta(days=1)
	if frequency == "Weekly":
		wanted = WEEKDAYS.index(weekday or "Monday")
		slot = at(today_ - timedelta(days=(today_.weekday() - wanted) % 7))
		return slot if slot <= now else slot - timedelta(days=7)
	if frequency == "Monthly":

		def in_month(year, month):
			last = calendar.monthrange(year, month)[1]
			day = last if str(day_of_month) == "Last" else min(max(cint(day_of_month) or 1, 1), 28)
			return at(datetime(year, month, min(day, last)).date())

		slot = in_month(now.year, now.month)
		if slot <= now:
			return slot
		previous = add_months(datetime(now.year, now.month, 1).date(), -1)
		return in_month(previous.year, previous.month)
	raise ToolError(_("frequency must be Daily, Weekly or Monthly"))


def is_due(frequency, weekday, day_of_month, hour, last_sent, created, now):
	"""Whether a schedule should send now: its latest slot has passed and is later than the last send
	(or, before any send, than the moment the schedule was made, so a new schedule does not send at once)."""
	slot = latest_slot(frequency, weekday, day_of_month, hour, now)
	reference = last_sent or created
	return slot <= now and (reference is None or slot > reference)


def resolve_period(period, on, company=None):
	"""(from_date, to_date) for a rolling period, worked out on date `on`; from_date is None for 'As of today'."""
	on = getdate(on)
	if period == "Yesterday":
		d = add_days(on, -1)
		return d, d
	if period == "Today":
		return on, on
	if period == "This month to date":
		return get_first_day(on), on
	if period == "Last month":
		start = get_first_day(add_months(on, -1))
		return start, get_last_day(start)
	if period == "Financial year to date":
		return report_pdf._year_start(on, company), on
	if period in ("As of today", None, ""):
		return None, on
	raise ToolError(_("period must be one of: {0}").format(", ".join(PERIODS)))


# ------------------------------------------------------------------ recipients


def _emails(text):
	return [e.strip() for e in (text or "").replace(";", ",").replace("\n", ",").split(",") if e.strip()]


def clean_recipients(addresses, label="to", required=True):
	"""Valid, de-duplicated addresses; at most MAX_RECIPIENTS."""
	if isinstance(addresses, str):
		addresses = _emails(addresses)
	out = []
	for address in addresses or []:
		if not isinstance(address, str) or not validate_email_address(address, throw=False):
			raise ToolError(_("{0} is not a valid email address").format(address))
		if address.strip().lower() not in [o.lower() for o in out]:
			out.append(address.strip())
	if required and not out:
		raise ToolError(_("Pass at least one email address in {0}").format(label))
	if len(out) > MAX_RECIPIENTS:
		raise ToolError(_("At most {0} recipients are allowed").format(MAX_RECIPIENTS))
	return out


def party_contacts(party_type, party):
	"""The party's own email addresses: primary and billing contacts (as Process Statement Of Accounts
	does for customers), or an employee's preferred email. [{email, name, role}]"""
	found = []

	def add(email, name, role):
		if (
			email
			and validate_email_address(email, throw=False)
			and email.lower() not in [f["email"].lower() for f in found]
		):
			found.append({"email": email.strip(), "name": name, "role": role})

	meta = frappe.get_meta(party_type)
	if party_type == "Employee":
		doc = frappe.get_doc("Employee", party)
		preferred = doc.get("prefered_email")
		add(preferred, doc.employee_name, "preferred")
		for field in ("company_email", "personal_email", "user_id"):
			add(doc.get(field), doc.employee_name, field.replace("_", " "))
		return found
	if frappe.db.exists("DocType", "Contact") and frappe.has_permission("Contact", "read"):
		links = frappe.get_all(
			"Dynamic Link",
			filters={"link_doctype": party_type, "link_name": party, "parenttype": "Contact"},
			pluck="parent",
		)
		contacts = frappe.get_all(
			"Contact",
			filters={"name": ["in", links or [""]]},
			fields=[
				"name",
				"first_name",
				"last_name",
				"is_primary_contact",
				"is_billing_contact",
				"email_id",
			],
			order_by="is_primary_contact desc, is_billing_contact desc, modified desc",
		)
		for c in contacts:
			role = "billing" if c.is_billing_contact else "primary" if c.is_primary_contact else "contact"
			who = " ".join(p for p in (c.first_name, c.last_name) if p) or c.name
			rows = frappe.get_all(
				"Contact Email",
				filters={"parent": c.name},
				fields=["email_id", "is_primary"],
				order_by="is_primary desc",
			)
			add(c.email_id, who, role)
			for r in rows:
				add(r.email_id, who, role)
	if meta.has_field("email_id"):
		add(frappe.db.get_value(party_type, party, "email_id"), party, "party")
	return found


def _own_email(user):
	return frappe.db.get_value("User", user, "email") or user


def _can_read_as(user, args):
	"""Whether `user`, with their own permissions, could make this report themselves."""
	restore = frappe.session.user
	frappe.set_user(user)
	try:
		report_pdf.resolve(**args)
		return True
	except (ToolError, frappe.PermissionError, frappe.DoesNotExistError):
		frappe.clear_last_message()
		return False
	finally:
		frappe.set_user(restore)


def check_scheduled_recipients(owner, args, addresses):
	"""Recipients of a schedule: the owner, site users who could read the same report, or the party's
	own contacts for a party statement. Anything else is refused."""
	addresses = clean_recipients(addresses, "recipients")
	own = _own_email(owner).lower()
	contacts = set()
	if args.get("kind") == "statement":
		spec = report_pdf.resolve(**{**args, "format": "pdf"})
		contacts = {c["email"].lower() for c in party_contacts(spec.party_type, spec.party)}
	for address in addresses:
		low = address.lower()
		if low == own or low in contacts:
			continue
		user = frappe.db.get_value(
			"User", {"email": address, "enabled": 1, "user_type": "System User"}, "name"
		)
		if user and _can_read_as(user, args):
			continue
		raise ToolError(
			_(
				"{0} cannot receive this scheduled report: recipients must be you, a site user who can read the "
				"same report, or (for a statement) the party's own contact."
			).format(address)
		)
	return addresses


# ------------------------------------------------------------------ sending


def _rate_check(user):
	key = user
	now = now_datetime().timestamp()
	recent = [t for t in (frappe.cache.hget(RATE_KEY, key) or []) if now - t < 3600]
	if len(recent) >= MAX_EMAILS_PER_HOUR:
		raise ToolError(
			_("You have sent {0} report emails in the last hour, the most allowed. Try again later.").format(
				MAX_EMAILS_PER_HOUR
			)
		)
	return key, recent, now


def _body(meta, data_note, message=None, greeting=None):
	lines = []
	if message:
		lines.append("<p>" + escape_html(message).replace("\n", "<br>") + "</p>")
	else:
		if greeting:
			lines.append(f"<p>{_('Dear')} {escape_html(greeting)},</p>")
		lines.append(
			"<p>"
			+ _("Please find attached {0} from {1}, {2}.").format(
				escape_html(meta["title"]), escape_html(meta["company"]), escape_html(meta["period"])
			)
			+ "</p>"
		)
	figures = "".join(
		f"<li>{escape_html(h['label'])}: <b>{escape_html(h['value'])}"
		f"{' ' + escape_html(meta['currency']) if meta.get('currency') and h['label'] != _('Rows') else ''}</b></li>"
		for h in meta.get("headline") or []
	)
	if figures:
		lines.append(f"<ul>{figures}</ul>")
	if data_note:
		lines.append(data_note)
	return "".join(lines)


def _desk_link(spec):
	if spec.kind == "report" and spec.get("report_type") == "Report Builder":
		return None
	from urllib.parse import quote

	return get_url("/app/query-report/" + quote(spec.source))


def default_subject(meta):
	who = f" \u2013 {meta['party']}" if meta.get("party") else ""
	return f"{meta['title']}{who} \u2013 {meta['period']}"


def _formats(value):
	value = value or ["pdf"]
	if isinstance(value, str):
		value = [v.strip() for v in value.replace(" and ", ",").split(",")]
	out = []
	for v in value:
		v = {"excel": "xlsx", "pdf": "pdf", "xlsx": "xlsx"}.get(str(v).lower())
		if not v:
			raise ToolError(_("formats must be pdf, xlsx or both"))
		if v not in out:
			out.append(v)
	return out


def _report_args(**kw):
	return {
		k: v for k, v in kw.items() if k in (*REPORT_ARGS, "from_date", "to_date") and v not in (None, "")
	}


def email_report(
	*,
	action=None,
	to=None,
	cc=None,
	subject=None,
	message=None,
	formats=None,
	**report_kwargs,
):
	"""Send a statement or report to the client by email, or list the party's own contacts to offer."""
	user = frappe.session.user
	if user == "Guest":
		raise ToolError(_("Sign in first."))
	args = _report_args(**report_kwargs)
	if action == "suggest_recipients":
		spec = report_pdf.resolve(**{**args, "format": "pdf"})
		if spec.kind != "statement" and not spec.get("party"):
			raise ToolError(_("Contacts can be suggested for a party: pass kind statement with the party"))
		return jsonable(
			{
				"party_type": spec.party_type,
				"party": spec.party,
				"contacts": party_contacts(spec.party_type, spec.party),
				"note": _("Offer these; the user may also give any other address."),
			}
		)
	if action not in (None, "send"):
		raise ToolError(_("action must be send or suggest_recipients"))

	check_write_access()
	settings = get_settings()
	if settings.get("allow_email_reports") in (0, "0"):
		raise ToolError(_("Emailing reports is switched off in MCP Settings"))
	recipients = clean_recipients(to, "to")
	copies = clean_recipients(cc, "cc", required=False)
	if len(recipients) + len(copies) > MAX_RECIPIENTS:
		raise ToolError(_("At most {0} recipients are allowed").format(MAX_RECIPIENTS))
	key, recent, now = _rate_check(user)

	spec = report_pdf.resolve(**{**args, "format": "pdf"})
	files, meta, _data = report_pdf.build_files(spec, _formats(formats))
	subject = (subject or "").strip() or default_subject(meta)
	party_name = meta.get("party")
	link = _desk_link(spec)
	note = (
		f"<p><a href='{escape_html(link)}'>{_('Open the report in the system')}</a></p>"
		if False and link
		else ""
	)
	content = _body(meta, note, message, party_name if spec.kind == "statement" else None)

	ref_doctype = spec.get("party_type") if spec.get("party") else "Report"
	ref_name = spec.get("party") if spec.get("party") else spec.get("report_name") or spec.source
	sent = False
	if spec.get("party") and frappe.has_permission(ref_doctype, "email", doc=ref_name):
		from frappe.core.doctype.communication.email import make

		make(
			doctype=ref_doctype,
			name=ref_name,
			content=content,
			subject=subject,
			recipients=", ".join(recipients),
			cc=", ".join(copies),
			send_email=True,
			attachments=files,
			communication_medium="Email",
			sent_or_received="Sent",
		)
		sent = True
	if not sent:
		frappe.sendmail(
			recipients=recipients,
			cc=copies,
			subject=subject,
			message=content,
			attachments=files,
			reference_doctype=ref_doctype if frappe.db.exists(ref_doctype, ref_name) else None,
			reference_name=ref_name if frappe.db.exists(ref_doctype, ref_name) else None,
		)
	frappe.cache.hset(RATE_KEY, key, [*recent, now])
	from frappe_mcp import audit

	result = {
		"sent_to": recipients,
		"cc": copies,
		"subject": subject,
		"attachments": [f["fname"] for f in files],
		"on_timeline_of": f"{ref_doctype} {ref_name}" if sent else None,
	}
	audit.log_write(
		"email_report",
		ref_doctype,
		ref_name,
		None,
		{"kind": spec.kind, "to": recipients, "subject": subject},
		result,
		"Success",
	)
	return jsonable(result)


# ------------------------------------------------------------------ schedules


def has_permission(doc, ptype=None, user=None, **kwargs):
	"""Each user sees and changes only their own schedules; System Managers see all. Never None."""
	user = user or frappe.session.user
	if "System Manager" in frappe.get_roles(user):
		return True
	return doc.get("user") == user


def _mine(user):
	return frappe.get_list(
		DOCTYPE,
		filters={"user": user},
		fields=[
			"name",
			"title",
			"enabled",
			"report_args",
			"formats",
			"recipients",
			"frequency",
			"weekday",
			"day_of_month",
			"hour",
			"period",
			"last_sent",
			"last_error",
		],
		order_by="creation asc",
	)


def _when(row):
	hour = f"{cint(row.hour):02d}:00"
	if row.frequency == "Weekly":
		return _("every {0} at {1}").format(row.weekday, hour)
	if row.frequency == "Monthly":
		day = _("the last day") if str(row.day_of_month) == "Last" else _("day {0}").format(row.day_of_month)
		return _("monthly on {0} at {1}").format(day, hour)
	return _("every day at {0}").format(hour)


def _shown(row):
	return {
		"name": row.name,
		"title": row.title,
		"report": json.loads(row.report_args or "{}"),
		"formats": row.formats,
		"recipients": _emails(row.recipients),
		"when": _when(row),
		"period": row.period,
		"enabled": bool(row.enabled),
		"last_sent": row.last_sent,
		"last_error": row.last_error,
	}


def _args_of(doc):
	return json.loads(doc.report_args or "{}")


def _make(doc, args, now, files_only=False):
	"""Build the files for a schedule at `now`, as the current user."""
	start, end = resolve_period(doc.period, now.date(), args.get("company"))
	spec = report_pdf.resolve(
		**{**args, "from_date": str(start) if start else None, "to_date": str(end), "format": "pdf"}
	)
	return spec, *report_pdf.build_files(spec, FORMAT_CHOICES[doc.formats])


def send_schedule(doc, now=None):
	"""Make and email one schedule, as the current user (its owner). Returns what was sent."""
	now = now or now_datetime()
	args = _args_of(doc)
	recipients = check_scheduled_recipients(doc.user, args, doc.recipients)
	spec, files, meta, _data = _make(doc, args, now)
	subject = f"{doc.title}: " + default_subject(meta)
	link = _desk_link(spec)
	note = f"<p><a href='{escape_html(link)}'>{_('Open the report in the system')}</a></p>" if link else ""
	party = spec.get("party")
	frappe.sendmail(
		recipients=recipients,
		subject=subject,
		message=_body(meta, note, None, meta.get("party") if spec.kind == "statement" else None),
		attachments=files,
		reference_doctype=DOCTYPE,
		reference_name=doc.name,
	)
	frappe.db.set_value(DOCTYPE, doc.name, {"last_sent": now, "last_error": None}, update_modified=False)
	return {
		"sent_to": recipients,
		"subject": subject,
		"attachments": [f["fname"] for f in files],
		"party": party,
	}


def send_due_reports(now=None):
	"""Hourly job: each due schedule, as its owner. A schedule the owner can no longer run is skipped
	and its reason stored in last_error."""
	from frappe_mcp.api import _check_access, _Denied

	settings = get_settings()
	restore = frappe.session.user
	now = now or now_datetime()
	for row in frappe.get_all(
		DOCTYPE,
		filters={"enabled": 1},
		fields=["name", "user", "frequency", "weekday", "day_of_month", "hour", "last_sent", "creation"],
	):
		if not is_due(
			row.frequency, row.weekday, row.day_of_month, row.hour, row.last_sent, row.creation, now
		):
			continue
		frappe.set_user(row.user)
		try:
			if not frappe.db.get_value("User", row.user, "enabled"):
				continue
			_check_access(settings, row.user)
			send_schedule(frappe.get_doc(DOCTYPE, row.name), now)
			frappe.db.commit()
		except _Denied as e:
			frappe.db.rollback()
			_record_error(row.name, e.message)
		except (ToolError, frappe.PermissionError, frappe.ValidationError) as e:
			frappe.db.rollback()
			_record_error(row.name, str(e))
		except Exception as e:
			frappe.db.rollback()
			frappe.log_error(title=f"frappe_mcp report schedule {row.name} failed")
			_record_error(row.name, f"{type(e).__name__}: {e}")
		finally:
			frappe.set_user(restore)


def _record_error(name, message):
	# a failed run is retried at the next slot, so last_sent stays as it was
	frappe.db.set_value(
		DOCTYPE, name, "last_error", frappe.utils.strip_html(message)[:500], update_modified=False
	)
	frappe.db.commit()


def _find(user, name, title):
	rows = _mine(user)
	if name:
		found = [r for r in rows if r.name == name]
	elif title:
		found = [r for r in rows if r.title.lower() == str(title).strip().lower()]
	else:
		raise ToolError(_("Say which schedule, by name or title. Use action list to see them."))
	if not found:
		raise ToolError(_("No schedule of yours matches that. Use action list to see them."))
	if len(found) > 1:
		raise ToolError(
			_("More than one schedule has that title; use its name: {0}").format(
				", ".join(r.name for r in found)
			)
		)
	return found[0]


def _formats_label(value):
	choices = {"pdf": "PDF", "xlsx": "Excel"}
	got = _formats(value)
	return "PDF and Excel" if len(got) == 2 else choices[got[0]]


def schedule_report(
	*,
	action,
	title=None,
	name=None,
	formats=None,
	frequency=None,
	weekday=None,
	day_of_month=None,
	hour=None,
	period=None,
	recipients=None,
	**report_kwargs,
):
	user = frappe.session.user
	if user == "Guest":
		raise ToolError(_("Sign in first."))
	if action not in ("add", "list", "remove", "run_now"):
		raise ToolError(_("action must be add, list, remove or run_now"))
	if action == "list":
		return jsonable({"schedules": [_shown(r) for r in _mine(user)], "limit": MAX_SCHEDULES_PER_USER})
	check_write_access()
	if action == "remove":
		row = _find(user, name, title)
		frappe.delete_doc(DOCTYPE, row.name)
		return jsonable({"removed": row.title, "message": _("{0} will no longer be sent.").format(row.title)})
	if action == "run_now":
		row = _find(user, name, title)
		doc = frappe.get_doc(DOCTYPE, row.name)
		return jsonable({"schedule": row.title, **send_schedule(doc)})

	# add
	if len(_mine(user)) >= MAX_SCHEDULES_PER_USER:
		raise ToolError(
			_("You already have {0} scheduled reports, the most allowed. Remove one first.").format(
				MAX_SCHEDULES_PER_USER
			)
		)
	frequency = frequency or "Daily"
	if frequency not in FREQUENCIES:
		raise ToolError(_("frequency must be Daily, Weekly or Monthly"))
	weekday = weekday or "Monday"
	if weekday not in WEEKDAYS:
		raise ToolError(_("weekday must be one of: {0}").format(", ".join(WEEKDAYS)))
	day = str(day_of_month or "1")
	if day != "Last" and not (day.isdigit() and 1 <= int(day) <= 28):
		raise ToolError(_("day_of_month must be 1 to 28 or Last"))
	hour = 8 if hour is None else hour
	if isinstance(hour, bool) or not isinstance(hour, int) or not 0 <= hour <= 23:
		raise ToolError(_("hour must be a whole number from 0 to 23, in the site's time zone"))
	args = _report_args(**report_kwargs)
	kind = args.get("kind")
	period = period or ("As of today" if kind in ("receivables", "payables") else "This month to date")
	if period not in PERIODS:
		raise ToolError(_("period must be one of: {0}").format(", ".join(PERIODS)))
	recipients = recipients or [_own_email(user)]
	addresses = check_scheduled_recipients(user, args, recipients)
	label = _formats_label(formats)
	if not isinstance(title, str) or not title.strip():
		raise ToolError(_("title is required: say what the report is in the user's words"))
	doc = frappe.get_doc(
		{
			"doctype": DOCTYPE,
			"user": user,
			"title": title.strip()[:140],
			"enabled": 1,
			"report_args": json.dumps(args, default=str),
			"formats": label,
			"recipients": ", ".join(addresses),
			"frequency": frequency,
			"weekday": weekday,
			"day_of_month": day,
			"hour": hour,
			"period": period,
		}
	)
	# build it once now, as the hourly job will, so a mistake shows now and not at 8 in the morning
	_spec, _files, meta, _data = _make(doc, args, now_datetime())
	doc.insert()
	return jsonable(
		{
			"schedule": _shown(frappe._dict(doc.as_dict())),
			"preview": {"title": meta["title"], "period": meta["period"], "headline": meta.get("headline")},
			"message": _("{0} will be emailed to {1} {2}, as {3}, for the period '{4}'.").format(
				doc.title, ", ".join(addresses), _when(doc), label, period
			),
		}
	)


_REPORT_PROPS = {
	"kind": {"type": "string", "enum": list(report_pdf.KINDS)},
	"party_type": {
		"type": "string",
		"description": "statement: a Party Type, e.g. Customer, Supplier, Employee",
	},
	"party": {"type": "string", "description": "statement: the party's ID"},
	"customer": {"type": "string", "description": "Shorthand: statement or receivables of one customer"},
	"supplier": {"type": "string", "description": "Shorthand: statement or payables of one supplier"},
	"report_name": {"type": "string", "description": "kind=report: any report's name"},
	"preset": {
		"type": "string",
		"description": "kind=report: a preset name from the report file tool's list",
	},
	"filters": {"type": "object", "description": "kind=report: the report's filters"},
	"style": {"type": "string", "enum": list(report_pdf.STYLES), "description": "Default professional"},
	"letter_head": report_pdf._LETTER_HEAD,
	"accent": {"type": "string", "description": "Premium accent colour as hex"},
	"orientation": {"type": "string", "enum": list(report_pdf.ORIENTATIONS)},
	"company": {"type": "string", "description": "Default: the user's default company"},
	"from_date": {"type": "string", "description": "YYYY-MM-DD"},
	"to_date": {"type": "string", "description": "YYYY-MM-DD"},
}
_WRITE_ANNOTATIONS = {
	"readOnlyHint": False,
	"destructiveHint": False,
	"idempotentHint": False,
	"openWorldHint": True,
}

DELIVERY_TOOLS = {
	"email_report": {
		"func": email_report,
		"requires": ["Report"],
		"annotations": _WRITE_ANNOTATIONS,
		"title": "Email a report",
		"description": (
			"Email a statement of accounts, outstanding or any report (the same arguments as the report file tool) to a "
			"client as PDF and/or Excel attachments. First call with action suggest_recipients and the party "
			"to get the party's own contacts (primary and billing; an employee's preferred email) and offer "
			"them; the user may give any other address. ALWAYS show the user the recipients, subject and "
			"formats and get a clear yes before action send: this sends data outside the system. Needs "
			"Allow Write and Allow Emailing Reports in MCP Settings; at most 10 recipients and 30 report "
			"emails per user per hour. The email appears on the party's timeline."
		),
		"inputSchema": schema(
			{
				"action": {
					"type": "string",
					"enum": ["send", "suggest_recipients"],
					"description": "Default send",
				},
				**_REPORT_PROPS,
				"to": {
					"type": "array",
					"items": {"type": "string"},
					"description": "Email addresses to send to",
				},
				"cc": {"type": "array", "items": {"type": "string"}},
				"subject": {
					"type": "string",
					"description": "Default: 'Statement of Account \u2013 <party> \u2013 <period>' or the report title",
				},
				"message": {
					"type": "string",
					"description": "Plain text body; default a short polite note with the key figure",
				},
				"formats": {
					"type": "array",
					"items": {"type": "string", "enum": list(report_pdf.FORMATS)},
					"description": "Default pdf",
				},
			},
			required=["kind"],
		),
	},
	"schedule_report": {
		"func": schedule_report,
		"requires": ["Report"],
		"annotations": {**_WRITE_ANNOTATIONS, "openWorldHint": False},
		"title": "Schedule a report by email",
		"description": (
			"Email a statement, outstanding or any report (the same arguments as the report file tool) automatically "
			"every day, week or month. action add sets it up (kind and its arguments, title in the user's "
			"words, formats pdf/xlsx, frequency Daily/Weekly/Monthly with weekday or day_of_month 1-28 or "
			"Last, hour 0-23 in the site's time, a rolling period: Yesterday, Today, This month to date, "
			"Last month, Financial year to date, As of today) and builds the report once to check it. "
			"Recipients default to the user; others must be site users who can read the same report, or "
			"the party's own contact for a statement. The schedule runs as the user, with their "
			"permissions, every hour check. list shows the user's schedules, remove deletes one, run_now "
			"sends it at once to test. Confirm the time, period, formats and recipients with the user. Up "
			"to 20 per user. Adding needs write access."
		),
		"inputSchema": schema(
			{
				"action": {"type": "string", "enum": ["add", "list", "remove", "run_now"]},
				**{k: v for k, v in _REPORT_PROPS.items() if k not in ("from_date", "to_date")},
				"title": {"type": "string", "description": "The user's words for this report"},
				"name": {
					"type": "string",
					"description": "A schedule's name from list, for remove / run_now",
				},
				"formats": {"type": "array", "items": {"type": "string", "enum": list(report_pdf.FORMATS)}},
				"frequency": {"type": "string", "enum": list(FREQUENCIES)},
				"weekday": {"type": "string", "enum": list(WEEKDAYS)},
				"day_of_month": {"type": ["string", "integer"], "description": "1 to 28, or Last"},
				"hour": {"type": "integer", "minimum": 0, "maximum": 23},
				"period": {"type": "string", "enum": list(PERIODS)},
				"recipients": {"type": "array", "items": {"type": "string"}},
			},
			required=["action"],
		),
	},
}
