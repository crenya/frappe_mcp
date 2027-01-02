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


@frappe.whitelist(methods=["POST"])
def turn_off_core_mcp():
	"""Turn off Frappe's own MCP server, as its switch in System Settings does, for a System Manager."""
	frappe.only_for("System Manager")
	if not core_mcp_enabled():
		return
	settings = frappe.get_doc("System Settings")
	settings.enable_mcp = 0
	# a language or time zone never filled in must not stand in the way of this one switch
	settings.flags.ignore_mandatory = True
	settings.save()
