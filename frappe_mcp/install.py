import frappe

from frappe_mcp.settings import DEFAULT_BLOCKED, DEFAULT_REDIRECT_URIS


def after_install():
	ensure_defaults()


def after_migrate():
	ensure_defaults()


def ensure_defaults():
	"""Fill blocked doctypes and redirect URIs only when empty; never overwrite admin edits."""
	doc = frappe.get_doc("MCP Settings")
	changed = False

	if not doc.get("blocked_doctypes"):
		for dt in DEFAULT_BLOCKED:
			if frappe.db.exists("DocType", dt):
				doc.append("blocked_doctypes", {"document_type": dt})
		changed = True

	if not (doc.allowed_redirect_uris or "").strip():
		doc.allowed_redirect_uris = "\n".join(DEFAULT_REDIRECT_URIS)
		changed = True

	if changed:
		doc.flags.ignore_permissions = True
		doc.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
