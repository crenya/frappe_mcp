import frappe


def execute():
	"""Sites that already used run_action keep it (new installs start with it off: make_document and
	press_button cover the usual needs). Playbooks seeded before 0.8 call run_action."""
	if not frappe.db.exists("DocType", "MCP Settings"):
		return
	if frappe.db.get_single_value("MCP Settings", "seeded_playbooks"):
		frappe.db.set_single_value("MCP Settings", "allow_run_action", 1)
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
