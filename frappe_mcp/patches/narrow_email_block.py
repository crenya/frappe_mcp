import frappe


def execute():
	"""v0.2.0 seeded the broad `frappe.email.*` block, which also refused email templates and
	Email Group actions. Drop it where it came from our seeding; after_migrate seeds the narrower
	outgoing-email paths that replace it."""
	if not frappe.db.exists("DocType", "MCP Settings"):
		return
	doc = frappe.get_doc("MCP Settings")
	seeded = [line.strip() for line in (doc.seeded_blocked_methods or "").splitlines() if line.strip()]
	current = [line.strip() for line in (doc.blocked_methods or "").splitlines() if line.strip()]
	if "frappe.email.*" not in seeded or "frappe.email.*" not in current:
		return
	doc.blocked_methods = "\n".join(m for m in current if m != "frappe.email.*")
	doc.flags.ignore_permissions = True
	doc.save()
	frappe.clear_document_cache("MCP Settings", "MCP Settings")
