"""find_users: user IDs for colleagues' names, so documents can be assigned or shared with them.

User stays blocked for the general document tools. This answers only what ERPNext's own Assign To box
shows any desk user: enabled system users' ID and full name, nothing else.
"""

import frappe
from frappe import _

from frappe_mcp.guards import ToolError, clamp_limit
from frappe_mcp.utils import schema
from frappe_mcp.write_tools import READ_ANNOTATIONS


def find_users(*, query, limit=None):
	text = (query or "").strip()
	if len(text) < 2:
		raise ToolError(_("query needs at least 2 characters of a name or email"))
	if frappe.get_cached_value("User", frappe.session.user, "user_type") != "System User":
		raise ToolError(_("Only desk users can look up colleagues"))
	like = f"%{text}%"
	users = frappe.get_all(
		"User",
		filters={"enabled": 1, "user_type": "System User", "name": ["not in", ["Administrator", "Guest"]]},
		or_filters={"full_name": ["like", like], "name": ["like", like]},
		fields=["name", "full_name"],
		order_by="full_name asc",
		limit_page_length=clamp_limit(limit),
	)
	return {"users": [{"user": u.name, "full_name": u.full_name} for u in users]}


PEOPLE_TOOLS = {
	"find_users": {
		"func": find_users,
		"annotations": READ_ANNOTATIONS,
		"title": "Find Users",
		"description": (
			"Find colleagues' user IDs by part of their name or email, e.g. to assign a task, ToDo or "
			"document to 'Arun'. Returns only enabled system users' user ID and full name (what the Assign "
			"To box shows). Use the user ID in assignments and in filters such as _assign like %<user>%."
		),
		"inputSchema": schema(
			{
				"query": {"type": "string", "description": "Part of a name or email, at least 2 characters"},
				"limit": {
					"type": "integer",
					"minimum": 1,
					"description": "Max users (capped by MCP Settings)",
				},
			},
			["query"],
		),
	},
}
