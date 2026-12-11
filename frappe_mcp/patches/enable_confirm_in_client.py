import frappe


def execute():
	"""Confirm in the AI app (0.22.0) is on by default, but migrating an existing site stored it as off: a new
	Check on a Single gets no default there. Turn it on once, as on new installs; an administrator can still
	turn it off in MCP Settings."""
	frappe.db.set_single_value("MCP Settings", "confirm_in_client", 1)
	frappe.clear_document_cache("MCP Settings", "MCP Settings")
