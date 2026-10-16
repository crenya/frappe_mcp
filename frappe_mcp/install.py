import frappe

from frappe_mcp.settings import DEFAULT_BLOCKED, DEFAULT_BLOCKED_METHODS, DEFAULT_REDIRECT_URIS


def after_install():
	ensure_defaults()


def after_migrate():
	ensure_defaults()


def ensure_defaults():
	"""Seed default blocked doctypes and redirect URIs without undoing admin edits.

	Each default blocked doctype is added once, the first time it exists on the site (so defaults
	from newer versions, or from apps installed later, reach existing installs), and recorded in
	the hidden `seeded_blocked_defaults` field. A default the admin removed is never re-added.
	Redirect URIs are filled only when empty.
	"""
	doc = frappe.get_doc("MCP Settings")
	changed = False

	seeded = [line.strip() for line in (doc.seeded_blocked_defaults or "").splitlines() if line.strip()]
	present = {row.document_type for row in doc.get("blocked_doctypes") or []}
	newly_seeded = []
	for dt in DEFAULT_BLOCKED:
		if dt in seeded or dt in newly_seeded or not frappe.db.exists("DocType", dt):
			continue
		if dt not in present:
			doc.append("blocked_doctypes", {"document_type": dt})
			present.add(dt)
		newly_seeded.append(dt)
	if newly_seeded:
		doc.seeded_blocked_defaults = "\n".join(seeded + newly_seeded)
		changed = True

	# blocked methods: same seed-once rule, tracked in `seeded_blocked_methods`
	seeded_m = [line.strip() for line in (doc.seeded_blocked_methods or "").splitlines() if line.strip()]
	current_m = [line.strip() for line in (doc.blocked_methods or "").splitlines() if line.strip()]
	new_m = [m for m in DEFAULT_BLOCKED_METHODS if m not in seeded_m]
	if new_m:
		doc.blocked_methods = "\n".join(current_m + [m for m in new_m if m not in current_m])
		doc.seeded_blocked_methods = "\n".join(seeded_m + new_m)
		changed = True

	if not (doc.allowed_redirect_uris or "").strip():
		doc.allowed_redirect_uris = "\n".join(DEFAULT_REDIRECT_URIS)
		changed = True

	if changed:
		doc.flags.ignore_permissions = True
		doc.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
