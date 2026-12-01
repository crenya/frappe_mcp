"""Department playbooks: admin-editable step-by-step instructions with company rules.

Served two ways so that every MCP client can use them: as MCP prompts (`prompts/list`,
`prompts/get`; clients such as Claude Code and VS Code show them as slash commands) and as the
`list_playbooks` / `get_playbook` tools for clients that only support tools.
"""

import re

import frappe
from frappe import _

from frappe_mcp.guards import ToolError, is_blocked
from frappe_mcp.utils import schema
from frappe_mcp.write_tools import READ_ANNOTATIONS

PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-z][a-z0-9_]*)\s*\}\}")
NOT_SPECIFIED = "not specified"
MAX_ARGUMENT_LENGTH = 500


def _visible(playbook, roles):
	allowed = {row.role for row in playbook.roles if row.role}
	if allowed and not allowed & roles:
		return False
	dt = playbook.required_doctype
	if dt and (
		not frappe.db.exists("DocType", dt) or is_blocked(dt) or not frappe.has_permission(dt, "read")
	):
		return False
	return True


def available_playbooks(department=None):
	"""Enabled playbooks the session user may use, as documents, ordered by department and name."""
	filters = {"enabled": 1}
	if department:
		filters["department"] = department
	names = frappe.get_all("MCP Playbook", filters=filters, pluck="name", order_by="department asc, name asc")
	roles = set(frappe.get_roles())
	playbooks = [frappe.get_cached_doc("MCP Playbook", name) for name in names]
	return [p for p in playbooks if _visible(p, roles)]


def get_available(name):
	if not isinstance(name, str) or not frappe.db.exists("MCP Playbook", {"name": name, "enabled": 1}):
		raise ToolError(_("Unknown playbook: {0}").format(name))
	playbook = frappe.get_cached_doc("MCP Playbook", name)
	if not _visible(playbook, set(frappe.get_roles())):
		raise ToolError(_("Unknown playbook: {0}").format(name))
	return playbook


def render(playbook, arguments=None):
	"""The instructions with {{ argument }} placeholders filled in; values must be strings."""
	arguments = arguments or {}
	if not isinstance(arguments, dict):
		raise ToolError(_("arguments must be an object"))
	declared = {row.argument_name: row for row in playbook.arguments}
	unknown = set(arguments) - set(declared)
	if unknown:
		raise ToolError(_("Unknown argument(s): {0}").format(", ".join(sorted(unknown))))
	values = {}
	for key, value in arguments.items():
		if value is None or value == "":
			continue
		if not isinstance(value, str | int | float) or isinstance(value, bool):
			raise ToolError(_("Argument {0} must be a string").format(key))
		value = str(value).strip()
		if len(value) > MAX_ARGUMENT_LENGTH:
			raise ToolError(_("Argument {0} is too long").format(key))
		values[key] = value
	missing = [key for key, row in declared.items() if row.required and key not in values]
	if missing:
		raise ToolError(_("Missing required argument(s): {0}").format(", ".join(missing)))

	def _fill(match):
		key = match.group(1)
		if key not in declared:
			return match.group(0)
		return values.get(key, NOT_SPECIFIED)

	return PLACEHOLDER_RE.sub(_fill, playbook.instructions or "")


def _arguments(playbook):
	return [
		{"name": row.argument_name, "description": row.description or "", "required": bool(row.required)}
		for row in playbook.arguments
	]


# ---------------------------------------------------------------- MCP prompts


def prompt_definitions():
	return [
		{
			"name": p.name,
			"title": p.title,
			"description": p.description,
			"arguments": _arguments(p),
		}
		for p in available_playbooks()
	]


def get_prompt(name, arguments=None):
	playbook = get_available(name)
	return {
		"description": playbook.description,
		"messages": [{"role": "user", "content": {"type": "text", "text": render(playbook, arguments)}}],
	}


# ---------------------------------------------------------------- tools


def list_playbooks(*, department=None):
	return {
		"playbooks": [
			{
				"name": p.name,
				"title": p.title,
				"department": p.department,
				"description": p.description,
				"arguments": _arguments(p),
			}
			for p in available_playbooks(department)
		]
	}


def get_playbook(*, name, arguments=None):
	playbook = get_available(name)
	return {"name": playbook.name, "title": playbook.title, "instructions": render(playbook, arguments)}


PLAYBOOK_TOOLS = {
	"list_playbooks": {
		"func": list_playbooks,
		"annotations": READ_ANNOTATIONS,
		"description": (
			"List the company's department playbooks (step-by-step procedures with company rules, "
			"e.g. AR follow-up, supplier PO chasing). Check this before doing a recurring business task."
		),
		"inputSchema": schema(
			{
				"department": {
					"type": "string",
					"enum": ["Accounts", "HR", "Sales", "CRM", "Procurement", "Stock", "Support", "General"],
				}
			}
		),
	},
	"get_playbook": {
		"func": get_playbook,
		"annotations": READ_ANNOTATIONS,
		"description": "A saved playbook (the company's written procedure for a recurring task, kept on the site) with its arguments filled in.",
		"inputSchema": schema(
			{
				"name": {"type": "string", "description": "Playbook name"},
				"arguments": {"type": "object", "description": "Argument values by name (strings)"},
			},
			["name"],
		),
	},
}
