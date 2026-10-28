"""Scheduled agents (MCP Agent), run by the user's own AI client through this connector.

The site calls no AI model and holds no API key. An MCP Agent stores a playbook with its
arguments, the Run As user and the report recipients; a scheduled task in any MCP client (Claude,
Codex, other harnesses and desktop apps) runs the short prompt shown on the agent, which fetches
the task with `get_agent_task` and hands the report to `save_agent_report` (see agent_tasks.py).
"""

import json

import frappe
from frappe import _
from frappe.utils import escape_html, md_to_html, now_datetime, today, validate_email_address

from frappe_mcp import audit


def _arguments(agent):
	try:
		args = json.loads(agent.arguments or "{}")
	except ValueError:
		frappe.throw(_("Arguments must be valid JSON"))
	if not isinstance(args, dict):
		frappe.throw(_("Arguments must be a JSON object"))
	return args


def _recipients(agent):
	return [line.strip() for line in (agent.recipients or "").replace(",", "\n").splitlines() if line.strip()]


def client_prompt(agent):
	"""What to paste into a scheduled task of an AI client that has this site's MCP connector."""
	return _(
		'Use the ERPNext connector for {0}. Call the tool get_agent_task with agent "{1}" and follow the '
		'task it returns exactly. When you are done, call save_agent_report with agent "{1}" and your '
		"full report in Markdown."
	).format(frappe.utils.get_url(), agent.name)


def validate_agent(agent):
	args = _arguments(agent)
	playbook = frappe.get_doc("MCP Playbook", agent.playbook)
	declared = {row.argument_name for row in playbook.arguments}
	unknown = set(args) - declared
	if unknown:
		frappe.throw(
			_("Unknown argument(s) for playbook {0}: {1}. Allowed: {2}").format(
				agent.playbook, ", ".join(sorted(unknown)), ", ".join(sorted(declared)) or "-"
			)
		)
	for email in _recipients(agent):
		validate_email_address(email, throw=True)
	agent.client_prompt = client_prompt(agent)


def run_rules(agent):
	"""The rules for an unattended run, given to the client together with the task."""
	if agent.allow_write:
		access = _(
			"You may create and update draft documents. Do not submit or cancel anything: leave posting to "
			"a person and list what needs posting."
		)
	else:
		access = _(
			"This agent is read-only: do not create or change anything; list proposed changes in your "
			"report instead."
		)
	recipients = ", ".join(_recipients(agent)) or _("the run log")
	context = _(
		'You are running unattended as the scheduled agent "{0}" for {1} on {2}; today is {3}. '
		"Nobody can answer questions during this run: when something is ambiguous, make the most "
		"reasonable assumption, say so, and continue. Do not send emails or messages yourself; "
		"your report is delivered to {4}, so put any drafts in it."
	).format(agent.title, agent.run_as, frappe.local.site, today(), recipients)
	report = _(
		"Finish with a concise report in Markdown: what you found, what you did (with document "
		"names), the drafts, and what needs a person."
	)
	return "\n\n".join([context, access, report])


def finish(agent, run_doc, report, status, error=None):
	"""Record the outcome on the agent and in MCP Request Log, and email the report."""
	message = f"{status}: {error}" if error else status
	frappe.db.set_value(
		"MCP Agent", agent.name, {"last_run": now_datetime(), "last_status": message}, update_modified=False
	)
	audit.insert_log(
		user=agent.run_as,
		method="agent",
		tool=agent.playbook,
		status="Success" if status == "Success" else "Error",
		error=error,
		reference_doctype="MCP Agent Run",
		reference_name=run_doc.name,
	)
	recipients = _recipients(agent)
	if recipients and (report or error):
		body = md_to_html(report) if report else ""
		if error:
			body += f"<p><b>{escape_html(message)}</b></p>"
		frappe.sendmail(
			recipients=recipients,
			subject=f"{agent.title}: {status} ({today()})",
			message=body,
			reference_doctype="MCP Agent Run",
			reference_name=run_doc.name,
		)
