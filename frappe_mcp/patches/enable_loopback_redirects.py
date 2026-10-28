import frappe


def execute():
	"""A new Check on a Single has no stored value on existing sites; turn desktop (loopback)
	redirects on there, matching the field default for new installs."""
	if frappe.db.exists("Singles", {"doctype": "MCP Settings", "field": "allow_loopback_redirects"}):
		return
	frappe.db.set_single_value("MCP Settings", "allow_loopback_redirects", 1)
	frappe.clear_document_cache("MCP Settings", "MCP Settings")
