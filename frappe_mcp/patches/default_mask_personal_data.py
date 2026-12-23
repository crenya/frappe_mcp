import frappe


def execute():
	"""Hide Personal Data from the AI (0.34.0) defaults to "When the client asks", but a new field on a Single
	gets no default on an existing site. Set it once when it is empty; an administrator's choice is kept."""
	if not frappe.db.get_single_value("MCP Settings", "mask_personal_data"):
		frappe.db.set_single_value("MCP Settings", "mask_personal_data", "When the client asks")
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
