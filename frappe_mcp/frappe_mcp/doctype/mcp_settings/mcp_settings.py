# Copyright (c) 2026, sammish and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document

from frappe_mcp.access_check import users_without_access
from frappe_mcp.frappe_updates import frappe_update


class MCPSettings(Document):
	def onload(self):
		self.set_onload("core_mcp", core_mcp_enabled())
		if "System Manager" in frappe.get_roles():
			self.set_onload("frappe_update", frappe_update())
			self.set_onload("no_access", users_without_access(self) if self.enabled else None)


def core_mcp_enabled():
	"""Whether Frappe's own MCP server (16.53 and later, /api/v2/mcp) answers on this site."""
	if not frappe.get_meta("System Settings").has_field("enable_mcp"):
		return False
	return bool(frappe.db.get_single_value("System Settings", "enable_mcp"))
