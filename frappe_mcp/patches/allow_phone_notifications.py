import frappe


def execute():
	"""Allow Phone Notifications (0.45.0) is on by default, but a new Check on a Single is stored as off when an
	existing site migrates. Nothing is sent until a user turns it on for their own phone."""
	frappe.db.set_single_value("MCP Settings", "allow_phone_notifications", 1)
	frappe.clear_document_cache("MCP Settings", "MCP Settings")
