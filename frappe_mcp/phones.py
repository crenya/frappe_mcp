"""Phone notifications: when an approval starts to wait for somebody, or a number they follow passes its
level, the crenyaMCP app on their phone rings.

Apple and Google accept a notification only from the app's maker, so the site asks crenya's server to ring the
phone. It sends the phone's push key, the kind and a count, and nothing else: no names, amounts or document
numbers leave the site. The app reads the details from the site, as the user, when it is opened.

Off until a user turns it on in the app on their own phone; Allow Phone Notifications in MCP Settings turns it
off for everyone. No language model is involved.
"""

import re

import frappe
import requests
from frappe import _
from frappe.utils import add_to_date, get_datetime, now_datetime

from frappe_mcp.guards import ToolError

DOCTYPE = "MCP Phone"
METHOD = "crenya/phone"  # our own method, for the app's settings screen: never offered to a model
RELAY = "https://api.crenya.ai"
TIMEOUT_SECONDS = 10
QUIET_SECONDS = 120  # many approvals at once ring once; the rest are counted in the next one
GIVE_UP_MINUTES = 60
MAX_PHONES_PER_USER = 10
SLOT = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
KEY = re.compile(r"^[A-Za-z0-9_\-]{20,100}$")


def allowed(settings):
	return bool(settings) and bool(settings.get("allow_phone_notifications"))


# ------------------------------------------------------------------ the app's switch


def register(settings, user, params):
	"""action on (slot, key, platform), off (slot) or status (slot), for the signed-in user's own phone."""
	if user == "Guest":
		raise ToolError(_("Sign in first"))
	action, slot = params.get("action"), params.get("slot")
	if not isinstance(slot, str) or not SLOT.match(slot):
		raise ToolError(_("slot is not valid"))
	mine = frappe.get_all(DOCTYPE, filters={"user": user, "slot": slot}, pluck="name")
	if action == "status":
		return {"on": bool(mine) and allowed(settings), "allowed": allowed(settings)}
	if action == "off":
		_delete(mine)
		return {"on": False, "allowed": allowed(settings)}
	if action != "on":
		raise ToolError(_("action must be on, off or status"))
	if not allowed(settings):
		raise ToolError(_("Phone notifications are turned off in MCP Settings on this site"))
	key, platform = params.get("key"), params.get("platform")
	if platform not in ("ios", "android") or not isinstance(key, str) or not KEY.match(key):
		raise ToolError(_("key and platform are needed"))
	_delete(mine)
	older = frappe.get_all(DOCTYPE, filters={"user": user}, order_by="creation desc", pluck="name")
	_delete(older[MAX_PHONES_PER_USER - 1 :])
	frappe.get_doc(
		{"doctype": DOCTYPE, "user": user, "slot": slot, "platform": platform, "push_key": key}
	).insert(ignore_permissions=True)
	return {"on": True, "allowed": True}


def _delete(names):
	for name in names:
		frappe.delete_doc(DOCTYPE, name, ignore_permissions=True, force=True, delete_permanently=True)


# ------------------------------------------------------------------ what rings


def on_workflow_action(doc, method=None):
	if doc.status == "Open":
		_tell_later(doc.reference_doctype, doc.reference_name, "workflow")


def on_hr_document(doc, method=None):
	"""A leave application or expense claim that is new, or whose approver changed."""
	from frappe_mcp.approval_tools import STATUS_FLOWS, _has_workflow

	approver, field, waiting = STATUS_FLOWS[doc.doctype]
	if _has_workflow(doc.doctype):  # its Workflow Action rings instead
		return
	if doc.docstatus != 0 or doc.get(field) != waiting or not doc.get(approver):
		return
	before = doc.get_doc_before_save()
	if before and before.get(approver) == doc.get(approver) and before.get(field) == waiting:
		return
	_tell_later(doc.doctype, doc.name, "status")


def on_metric_alert(user):
	_enqueue("ring", user=user, kind="alert")


def _tell_later(doctype, name, kind):
	_enqueue("tell", doctype=doctype, name=name, kind=kind, actor=frappe.session.user)


def _enqueue(job, **kwargs):
	"""Queue it when any phone is registered. A notification must never stop the document being saved."""
	try:
		if frappe.flags.in_install or frappe.flags.in_migrate or not frappe.db.table_exists(DOCTYPE):
			return
		if not frappe.db.get_value(DOCTYPE, {}, "name"):
			return
		frappe.enqueue(f"frappe_mcp.phones.{job}", queue="short", enqueue_after_commit=True, **kwargs)
	except Exception:
		frappe.log_error(title="frappe_mcp phone notification was not queued")


# ------------------------------------------------------------------ the jobs


def tell(doctype, name, kind, actor=None):
	"""Ring everyone with a registered phone who can decide this document now, except who sent it on."""
	from frappe_mcp.approval_tools import open_to_me

	for user in sorted(set(frappe.get_all(DOCTYPE, pluck="user"))):
		if user != actor:
			_as(user, lambda user=user: open_to_me(doctype, name, kind) and ring(user, sure=True))


def ring(user, kind="approval", sure=False):
	"""Send now, or leave it waiting when this user's phone rang a moment ago. `sure`: one is known to wait, also
	when it is not among the oldest that are counted."""
	phones = _phones(user)
	if not phones:
		return
	now = now_datetime()
	if kind == "approval":
		last = max((get_datetime(p.last_sent) for p in phones if p.last_sent), default=None)
		if last and (now - last).total_seconds() < QUIET_SECONDS:
			_mark(phones, now)
			return
	_send(kind, phones, sure)


def send_waiting():
	"""Every few minutes: what was held back or could not be sent."""
	if not frappe.db.table_exists(DOCTYPE):
		return
	for user in sorted(set(frappe.get_all(DOCTYPE, {"waiting_since": ["is", "set"]}, pluck="user"))):
		_as(user, lambda user=user: ring(user))


def _as(user, work):
	"""Run as that user, under the endpoint's own access rules; one user's failure stops nobody else."""
	from frappe_mcp.api import _check_access, _Denied
	from frappe_mcp.settings import get_settings

	settings = get_settings()
	if not allowed(settings) or not frappe.db.get_value("User", user, "enabled"):
		return
	restore = frappe.session.user
	try:
		frappe.set_user(user)
		_check_access(settings, user)
		work()
		frappe.db.commit()
	except _Denied:
		pass
	except Exception:
		frappe.db.rollback()
		frappe.log_error(title="frappe_mcp phone notification failed")
	finally:
		frappe.set_user(restore)


def _phones(user):
	return frappe.get_all(DOCTYPE, filters={"user": user}, fields=["name", "last_sent", "waiting_since"])


def _mark(phones, now):
	for p in phones:
		if not p.waiting_since:
			frappe.db.set_value(DOCTYPE, p.name, "waiting_since", now, update_modified=False)


def _set(name, **values):
	frappe.db.set_value(DOCTYPE, name, values, update_modified=False)


def _send(kind, phones, sure):
	from frappe.utils.password import get_decrypted_password

	from frappe_mcp.approval_tools import count_waiting

	count = 1
	if kind == "approval":
		count = count_waiting() or int(sure)
		if not count:  # decided in the meantime
			for p in phones:
				_set(p.name, waiting_since=None)
			return
	keys = [get_decrypted_password(DOCTYPE, p.name, "push_key", raise_exception=False) for p in phones]
	usable = [(p, k) for p, k in zip(phones, keys, strict=True) if k]
	_delete([p.name for p, k in zip(phones, keys, strict=True) if not k])
	if not usable:
		return
	now = now_datetime()
	results = _post([k for _p, k in usable], kind, count)
	for (p, _k), result in zip(usable, results, strict=True):
		if result == "gone":  # the app was removed or signed out on that phone
			_delete([p.name])
		elif result == "sent":
			_set(p.name, last_sent=now, waiting_since=None)
		elif kind == "approval":
			since = get_datetime(p.waiting_since) if p.waiting_since else now
			_set(p.name, waiting_since=None if since < add_to_date(now, minutes=-GIVE_UP_MINUTES) else since)


def _post(keys, kind, count):
	"""One result per key. Anything but a proper answer counts as failed, to be tried again."""
	url = (frappe.conf.get("crenya_push_url") or RELAY).rstrip("/") + "/push/send"
	try:
		r = requests.post(url, json={"keys": keys, "kind": kind, "count": count}, timeout=TIMEOUT_SECONDS)
		results = r.json()["results"] if r.status_code == 200 else None
	except (requests.RequestException, ValueError, KeyError, TypeError):
		results = None
	return results if isinstance(results, list) and len(results) == len(keys) else ["failed"] * len(keys)
