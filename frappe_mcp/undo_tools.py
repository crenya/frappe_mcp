"""Undo a change made from a sheet.

save_rows keeps, for each record it saved, the values before and after (MCP Bulk Change, cleared after 30 days).
undo_rows puts the earlier values back and deletes the records that were added, newest first, through the same
guarded functions as any other change. What someone changed after that is theirs: such a record is left as it is
and reported. It can be called again: what is undone already is not listed any more.
"""

import json
import re
import time

import frappe
from frappe import _
from frappe.utils import cstr, flt

from frappe_mcp.guards import ToolError, check_write_access, to_tool_error
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import WRITE_ANNOTATIONS, _check_doctype, delete_document, update_document

LOG = "MCP Bulk Change"
CHANGE_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")
MAX_RECORDS = 200  # a call
SECONDS = 20
MAX_PROBLEMS = 20
NUMBERS = ("Int", "Float", "Currency", "Percent", "Check")


def check_change_id(change_id):
	if not isinstance(change_id, str) or not CHANGE_ID.match(change_id):
		raise ToolError(_("change_id must be the id a save_rows call returned"))
	owner = frappe.db.get_value(LOG, {"change_id": change_id}, "user")
	if owner and owner != frappe.session.user:
		raise ToolError(_("change_id must be the id a save_rows call returned"))
	return change_id


def remember_change(change_id, doctype, saved):
	created = sum(1 for s in saved if "created" in s)
	frappe.get_doc(
		{
			"doctype": LOG,
			"change_id": change_id,
			"user": frappe.session.user,
			"reference_doctype": doctype,
			"status": "Saved",
			"created_count": created,
			"updated_count": len(saved) - created,
			"changes": json.dumps(jsonable(saved), ensure_ascii=False, separators=(",", ":")),
		}
	).insert(ignore_permissions=True)


def _logs(change_id):
	"""The change's log rows, newest first. Only the user who made it, or a System Manager, may undo it."""
	if not isinstance(change_id, str) or not CHANGE_ID.match(change_id):
		raise ToolError(_("change_id must be the id a save_rows call returned"))
	logs = frappe.get_all(
		LOG,
		filters={"change_id": change_id},
		fields=["name", "user", "reference_doctype", "status", "changes"],
		order_by="creation desc, name desc",
	)
	mine = logs and logs[0].user == frappe.session.user
	if not logs or not (mine or "System Manager" in frappe.get_roles()):
		raise ToolError(_("There is no such change to undo; changes are kept for 30 days"))
	return logs


def describe_change(change_id):
	"""'2000 changes to Lead' for the confirm form, None when there is nothing to undo."""
	try:
		logs = _logs(change_id)
	except ToolError:
		return None
	n = sum(len(json.loads(log.changes or "[]")) for log in logs)
	return _("{0} changes to {1}").format(n, logs[0].reference_doctype) if n else None


def _same(df, now, then):
	if df and df.fieldtype in NUMBERS:
		return flt(now) == flt(then)
	if df and df.fieldtype in ("Date", "Datetime", "Time"):
		return cstr(now)[:19] == cstr(then)[:19]
	return cstr(now).strip() == cstr(then).strip()


class _Now:
	"""What the records hold now, with what this call has put back already (or, in a check, would have)."""

	def __init__(self, meta, entries):
		self.meta, self.rows = meta, {}
		fields = sorted({f for e in entries for f in e.get("to", {}) if meta.has_field(f)})
		names = sorted({e["name"] for e in entries})
		for start in range(0, len(names), 500):
			for r in frappe.get_list(
				meta.name,
				filters={"name": ["in", names[start : start + 500]]},
				fields=["name", "modified", *fields],
				limit_page_length=500,
			):
				self.rows[r.name] = r
		self.touched = set()

	def verdict(self, entry):
		"""None when the entry can be undone, else (result, message)."""
		row = self.rows.get(entry["name"])
		if not row:
			return "gone", _("it was deleted, or you may not see it any more")
		if "created" in entry:
			if entry["name"] not in self.touched and cstr(row.modified) != cstr(entry["created"]):
				return "changed_since", _("it was changed after it was added")
			return None
		for f, value in entry["to"].items():
			if not self.meta.has_field(f) or not _same(self.meta.get_field(f), row.get(f), value):
				return "changed_since", _("{0} was changed again after that").format(f)
		return None

	def undone(self, entry):
		if "created" in entry:
			self.rows.pop(entry["name"], None)
		else:
			self.rows[entry["name"]].update(entry["from"])
			self.touched.add(entry["name"])


def undo_rows(*, change_id, apply=False):
	check_write_access()
	logs = _logs(change_id)
	meta = _check_doctype(logs[0].reference_doctype, "read")
	counts, problems, left_over = {}, [], 0
	started, done = time.monotonic(), 0

	def note(result, name=None, message=None):
		counts[result] = counts.get(result, 0) + 1
		if message and len(problems) < MAX_PROBLEMS:
			problems.append({"record": name, "result": result, "message": message})

	work = [(log, json.loads(log.changes or "[]")) for log in logs]
	now = _Now(meta, [e for _log, entries in work for e in entries])
	for log, entries in work:
		keep, before = [], len(entries)
		for entry in reversed(entries):  # the last change of a record is undone first
			if entry.get("kept"):
				keep.append(entry)
				continue
			if apply and (done >= MAX_RECORDS or (done and time.monotonic() - started > SECONDS)):
				keep.append(entry)
				left_over += 1
				continue
			done += 1
			if problem := now.verdict(entry):
				note(problem[0], entry["name"], problem[1])
				keep.append({**entry, "kept": 1} if apply else entry)
				continue
			result = "deleted" if "created" in entry else "restored"
			if apply:
				try:
					if result == "deleted":
						delete_document(doctype=meta.name, name=entry["name"])
					else:
						update_document(doctype=meta.name, name=entry["name"], values=entry["from"])
				except Exception as e:
					note("error", entry["name"], str(to_tool_error(e, "undo_rows")))
					keep.append({**entry, "kept": 1})
					continue
			now.undone(entry)
			note(result)
		if apply and keep != list(reversed(entries)):
			keep.reverse()
			undone = before - len(keep)
			frappe.db.set_value(
				LOG,
				log.name,
				{
					"changes": json.dumps(keep, ensure_ascii=False, separators=(",", ":")),
					"status": "Undone" if not keep else "Partly Undone" if undone else log.status,
				},
			)

	out = {
		"change_id": change_id,
		"doctype": meta.name,
		"applied": bool(apply),
		"counts": counts,
		"problems": problems,
		"records_left": left_over,
	}
	if left_over:
		out["note"] = _("Stopped to answer in time: call again with the same change_id to go on.")
	elif not apply:
		out["note"] = (
			_(
				"Nothing was changed. Tell the user these counts, and call again with apply true once they agree."
			)
			if counts
			else _("Nothing is left to undo.")
		)
	return jsonable(out)


UNDO_TOOLS = {
	"undo_rows": {
		"func": undo_rows,
		"annotations": WRITE_ANNOTATIONS,
		"title": "Undo Rows",
		"description": (
			"Undo a change made from a sheet, by the change_id it returned: puts the earlier values back and deletes "
			"the records it added. Without apply nothing is changed: it returns how many would be restored or deleted "
			"and which stay as they are because someone changed them after that. Call it so first, tell the user, then "
			"with apply true, again while records_left is above 0. Changes are kept for 30 days. Needs Allow Write."
		),
		"inputSchema": schema(
			{
				"change_id": {"type": "string", "description": "The change_id a save returned"},
				"apply": {"type": "boolean", "description": "true undoes; left out, it only checks"},
			},
			["change_id"],
		),
	},
}
