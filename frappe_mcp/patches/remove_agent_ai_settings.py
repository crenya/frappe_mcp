import frappe

AI_FIELDS = ("ai_provider", "ai_model", "ai_api_key", "ai_base_url", "ai_effort", "max_agent_steps")


def execute():
	"""Agents run in the user's AI client now: drop the stored AI model settings and API key."""
	frappe.db.delete("Singles", {"doctype": "MCP Settings", "field": ["in", AI_FIELDS]})
	frappe.db.delete("__Auth", {"doctype": "MCP Settings", "fieldname": "ai_api_key"})
	frappe.clear_document_cache("MCP Settings", "MCP Settings")
