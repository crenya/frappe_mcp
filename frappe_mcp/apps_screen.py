import frappe


def has_app_permission():
	"""Show crenyaMCP on the desk's Apps screen only to users who may open MCP Settings."""
	return bool(frappe.has_permission("MCP Settings", "read"))
