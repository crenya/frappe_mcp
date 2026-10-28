"""Client-run agents: an MCP Agent whose model runs in the user's own AI client (Claude routines,
Codex, any MCP-capable harness) through this connector, so the site needs no AI API key.

The client's scheduled task calls `get_agent_task` (the playbook with its arguments and the
unattended-run rules), works with the normal MCP tools as the signed-in user, then hands its
report to `save_agent_report`, which stores it as an MCP Agent Run and emails it. Only the agent's
Run As user may do either.
"""

import frappe
from frappe import _
from frappe.utils import now_datetime

from frappe_mcp.guards import ToolError
from frappe_mcp.utils import schema
from frappe_mcp.write_tools import READ_ANNOTATIONS

MAX_REPORT_CHARS = 100_000
REPORT_STATUSES = ("Success", "Stopped", "Error")


def _agent(name):
	if not isinstance(name, str) or not frappe.db.exists("MCP Agent", name):
		raise ToolError(_("Unknown agent: {0}").format(name))
	agent = frappe.get_doc("MCP Agent", name)
	if not agent.enabled:
		raise ToolError(_("Agent {0} is disabled").format(name))
	if frappe.session.user != agent.run_as:
		raise ToolError(
			_("Agent {0} runs as {1}; sign in to the connector as that user").format(name, agent.run_as)
		)
	return agent


def get_agent_task(*, agent):
	from frappe_mcp.agents import _arguments, run_rules
	from frappe_mcp.playbooks import get_available, render

	doc = _agent(agent)
	task = render(get_available(doc.playbook), _arguments(doc))
	rules = run_rules(doc)
	return {
		"agent": doc.name,
		"playbook": doc.playbook,
		"may_create_drafts": bool(doc.allow_write),
		"rules": rules,
		"task": task,
		"when_done": _('Call save_agent_report with agent "{0}" and your full report in Markdown.').format(
			doc.name
		),
	}


def save_agent_report(*, agent, report, status=None):
	from frappe_mcp.agents import _recipients, finish

	doc = _agent(agent)
	status = status or "Success"
	if status not in REPORT_STATUSES:
		raise ToolError(_("status must be one of: {0}").format(", ".join(REPORT_STATUSES)))
	if not isinstance(report, str) or not report.strip():
		raise ToolError(_("report must be non-empty Markdown text"))
	if len(report) > MAX_REPORT_CHARS:
		raise ToolError(_("report is longer than {0} characters").format(MAX_REPORT_CHARS))

	run_doc = frappe.get_doc(
		{
			"doctype": "MCP Agent Run",
			"agent": doc.name,
			"status": status,
			"run_as": doc.run_as,
			"started": now_datetime(),
			"output": report,
		}
	).insert(ignore_permissions=True)
	finish(doc, run_doc, report, status)
	return {"run": run_doc.name, "status": status, "emailed_to": _recipients(doc)}


AGENT_TASK_TOOLS = {
	"get_agent_task": {
		"func": get_agent_task,
		"annotations": READ_ANNOTATIONS,
		"title": "Get Agent Task",
		"description": (
			"For a scheduled agent configured in ERPNext (MCP Agent): returns its task (a playbook with "
			"arguments filled in) and the rules for an unattended run. Follow it, then call save_agent_report."
		),
		"inputSchema": schema({"agent": {"type": "string", "description": "MCP Agent name"}}, ["agent"]),
	},
	"save_agent_report": {
		"func": save_agent_report,
		"annotations": {
			"readOnlyHint": False,
			"destructiveHint": False,
			"idempotentHint": False,
			"openWorldHint": True,
		},
		"title": "Save Agent Report",
		"description": (
			"Store the final Markdown report of a scheduled agent run (MCP Agent Run) and email it to the "
			"agent's recipients. Call once at the end of the run."
		),
		"inputSchema": schema(
			{
				"agent": {"type": "string", "description": "MCP Agent name"},
				"report": {"type": "string", "description": "Full report in Markdown"},
				"status": {"type": "string", "enum": list(REPORT_STATUSES), "description": "Default Success"},
			},
			["agent", "report"],
		),
	},
}
