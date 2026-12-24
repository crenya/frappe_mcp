"""The explain tools for assistants other than our own MCP endpoint.

On Frappe 16.60 and later two more assistants can work on a site: Flow, and any client of Frappe's own
MCP server (/api/v2/mcp). Both read the skill in skills/explain-erpnext-numbers and call `explain`; a
Flow agent made in the desk can also be given the tools one by one (flow_tools.py).

The answers are the ones our endpoint gives: the same access rules, permissions, masking when MCP
Settings say Always, and a row in the MCP Request Log.
"""

import json
import time

import frappe
from frappe import _
from frappe.deferred_insert import deferred_insert

from frappe_mcp import audit, masking
from frappe_mcp.guards import ToolError
from frappe_mcp.settings import get_settings
from frappe_mcp.utils import parse_json_container

PREFIX = "explain_"


def _names():
	from frappe_mcp.tools import TOOLS

	return sorted(name for name in TOOLS if name.startswith(PREFIX))


def _check_access(settings, user):
	from frappe_mcp import api

	if user == "Guest":
		frappe.throw(_("Sign in to use the explain tools"), frappe.PermissionError)
	try:
		api._check_access(settings, user)
	except api._Denied as e:
		frappe.throw(e.message, frappe.PermissionError)


def run(name, arguments, source):
	"""Run one explain tool as the session user. `source` says in the log who asked."""
	from frappe_mcp.tools import call_tool

	settings, user = get_settings(), frappe.session.user
	_check_access(settings, user)
	if name not in _names():
		frappe.throw(_("Unknown explain tool: {0}. Available: {1}").format(name, ", ".join(_names())))

	masked, known = masking.wanted(settings), {}
	if masked:
		arguments = masking.unmask(arguments, known)
	started, output, error = time.monotonic(), None, None
	try:
		output = call_tool(name, arguments)
	except ToolError as e:
		error = str(e) or _("Tool error")
	_log(settings, user, source, name, arguments, error, started)

	if masked:
		masker = masking.Masker(masking.directory())
		masker.seed(known)
		if error is None:
			output = masker.mask(json.loads(json.dumps(output, default=str)))
		else:
			error = masker.scrub_text(error)
		if masker.table:
			masking.remember(masker.table)
	if error is not None:
		frappe.throw(error)
	return output


def _log(settings, user, source, name, arguments, error, started):
	"""Through Redis, written by the scheduler: these calls run in read-only transactions, or in ones
	that are rolled back when the tool refuses."""
	if not settings.log_requests:
		return
	now = str(frappe.utils.now_datetime())
	row = {
		"user": user,
		"method": source,
		"tool": name,
		"arguments": audit.json_field(audit.redact(arguments)),
		"status": "Error" if error else "Success",
		"error": audit.truncate(error) if error else None,
		"duration_ms": int((time.monotonic() - started) * 1000),
		"owner": user,
		"modified_by": user,
		"creation": now,
		"modified": now,
	}
	try:
		deferred_insert("MCP Request Log", [row])
	except Exception:
		frappe.logger("frappe_mcp").error("explain log failed", exc_info=True)


# read_only inside whitelist: Flow runs it without asking the user, in a read-only transaction
@frappe.whitelist()
@frappe.read_only()
def explain(tool: str | None = None, arguments: dict | str | None = None):
	"""Why an ERPNext number or behaviour is what it is: outstanding, tax, stock rate, stock vs accounts,
	gross profit, balance sheet, net pay, leave balance, attendance, an error, a refused cancel.

	Traces it in this site's ledgers and returns the calculation, the causes and what to do. Call it
	without `tool` for the tools this site offers and their arguments, then with `tool` and `arguments`.
	"""
	if not tool:
		return {"tools": _available()}
	if arguments in (None, ""):
		arguments = {}
	if isinstance(arguments, str):
		arguments = parse_json_container(arguments)
	if not isinstance(arguments, dict):
		frappe.throw(_("arguments must be an object"))
	return run(tool, arguments, "explain")


def _available():
	from frappe_mcp.tools import TOOLS, is_available

	_check_access(get_settings(), frappe.session.user)
	return [
		{
			"tool": name,
			"description": TOOLS[name]["description"],
			"arguments": TOOLS[name]["inputSchema"]["properties"],
			"required": TOOLS[name]["inputSchema"]["required"],
		}
		for name in _names()
		if is_available(TOOLS[name])
	]
