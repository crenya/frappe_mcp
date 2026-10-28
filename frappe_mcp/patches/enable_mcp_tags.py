import frappe


def execute():
	"""A new Check on a Single has no stored value on existing sites; turn tagging on there,
	matching the field default for new installs."""
	if frappe.db.exists("Singles", {"doctype": "MCP Settings", "field": "tag_mcp_documents"}):
		return
	frappe.db.set_single_value("MCP Settings", "tag_mcp_documents", 1)
	frappe.clear_document_cache("MCP Settings", "MCP Settings")
