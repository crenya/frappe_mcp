"""Move a document on in its workflow: Approve, Reject or whatever the site calls its actions.

Frappe's own apply_workflow does the work (who may take the action, its conditions, self approval, the submit
or cancel that belongs to the new state), as the signed-in user.
"""

import frappe
from frappe import _

from frappe_mcp import safety
from frappe_mcp.guards import ToolError
from frappe_mcp.utils import schema
from frappe_mcp.write_tools import _DOCTYPE, _NAME, WRITE_ANNOTATIONS, _check_doctype, _load, _result, _run


def available_actions(doc):
	"""[{"action", "next_state"}] the user may take on `doc` now."""
	from frappe.model.workflow import get_transitions

	return [{"action": t["action"], "next_state": t["next_state"]} for t in get_transitions(doc)]


def workflow_action(*, doctype, name, action, comment=None):
	def work():
		from frappe.model.workflow import apply_workflow, get_workflow_name

		if safety.drafts_only():
			raise ToolError(_("MCP Settings allow drafts only: take the workflow action in ERPNext yourself"))
		meta = _check_doctype(doctype, "read")
		doc = _load(meta, name, "read")
		workflow = get_workflow_name(meta.name)
		if not workflow:
			raise ToolError(_("{0} has no active workflow").format(meta.name))
		field = frappe.get_cached_doc("Workflow", workflow).workflow_state_field
		before = doc.get(field)
		offered = available_actions(doc)
		wanted = str(action or "").strip().casefold()
		chosen = next((a["action"] for a in offered if a["action"].casefold() == wanted), None)
		if not chosen:
			names = ", ".join(a["action"] for a in offered) or _("none")
			raise ToolError(
				_("{0} {1} is in the state {2}. Actions you can take now: {3}").format(
					meta.name, name, before, names
				)
			)
		doc = apply_workflow(doc, chosen)
		if comment and str(comment).strip():
			doc.add_comment("Comment", frappe.utils.escape_html(str(comment).strip()))
		result = _result(doc)
		result["workflow"] = {
			"action": chosen,
			"from_state": before,
			"state": doc.get(field),
			"next_actions": available_actions(doc),
		}
		return doc, _("Workflow: {0}").format(chosen), result

	args = {"doctype": doctype, "name": name, "action": action, "comment": comment}
	return _run("workflow_action", args, work)


WORKFLOW_TOOLS = {
	"workflow_action": {
		"func": workflow_action,
		"annotations": WRITE_ANNOTATIONS,
		"title": "Workflow Action",
		"description": (
			"Approve, reject or otherwise move on a document that is under a workflow, by the action's name as the "
			"site has it (e.g. 'Approve'). The user's own rights and the workflow's conditions decide; an action "
			"that is not open to them is refused with the ones that are. Some actions also submit or cancel the "
			"document. Needs Allow Write; refused in Drafts Only mode."
		),
		"inputSchema": schema(
			{
				"doctype": _DOCTYPE,
				"name": _NAME,
				"action": {"type": "string", "description": "The workflow action, e.g. 'Approve'"},
				"comment": {
					"type": "string",
					"description": "A reason to put on the document's timeline, when the user gave one",
				},
			},
			["doctype", "name", "action"],
		),
	},
}
