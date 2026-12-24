"""The explain tools as Flow Tools, for agents made in the desk (Frappe 16.60 and later).

hooks.flow_tools names them; Flow writes each as a locked Flow Tool that any agent can be given. They
only read, so Flow runs them without asking. Older Frappe has no Flow and never imports this module.
"""

try:
	from frappe.flow import Tool, ToolContext
except ImportError:
	Tool = ToolContext = None


def _flow_tool(name, spec):
	from frappe_mcp.explain_api import run

	def call(*, ctx: ToolContext, **arguments):
		return run(name, arguments, "flow")

	return Tool(
		name=name,
		description=spec["description"],
		parameters={k: v for k, v in spec["inputSchema"].items() if k != "$schema"},
		func=call,
	)


if Tool is not None:
	from frappe_mcp.explain_api import PREFIX
	from frappe_mcp.tools import TOOLS

	# Flow finds a tool by the module attribute that holds it
	globals().update(
		{name: _flow_tool(name, spec) for name, spec in TOOLS.items() if name.startswith(PREFIX)}
	)
