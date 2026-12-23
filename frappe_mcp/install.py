import frappe

from frappe_mcp.playbook_defaults import DEFAULT_PLAYBOOKS
from frappe_mcp.settings import (
	DEFAULT_BLOCKED,
	DEFAULT_BLOCKED_METHODS,
	DEFAULT_REDIRECT_URIS,
	DEFAULT_WRITE_BLOCKED,
)


def after_install():
	ensure_defaults()


def after_migrate():
	ensure_defaults()
	from frappe_mcp.apps import clear_app_map_cache
	from frappe_mcp.compliance_status import clear_cache
	from frappe_mcp.error_tools import clear_error_index
	from frappe_mcp.profile_tools import clear_profile_cache

	clear_cache()
	clear_app_map_cache()
	clear_profile_cache()
	clear_error_index()
	# the new code's messages are indexed in the background, so no user waits for it
	frappe.enqueue(
		"frappe_mcp.error_tools.warm_error_index",
		queue="long",
		job_id="frappe_mcp_warm_error_index",
		deduplicate=True,
		enqueue_after_commit=True,
	)


def ensure_defaults():
	"""Seed default blocked / write-blocked doctypes, blocked methods and redirect URIs without
	undoing admin edits.

	Each default blocked doctype is added once, the first time it exists on the site (so defaults
	from newer versions, or from apps installed later, reach existing installs), and recorded in
	the hidden `seeded_blocked_defaults` (`seeded_write_blocked`) field. A default the admin removed is never re-added.
	Redirect URIs are filled only when empty.
	"""
	doc = frappe.get_doc("MCP Settings")
	changed = False

	changed |= _seed_doctypes(doc, "blocked_doctypes", "seeded_blocked_defaults", DEFAULT_BLOCKED)
	changed |= _seed_doctypes(doc, "write_blocked_doctypes", "seeded_write_blocked", DEFAULT_WRITE_BLOCKED)

	# blocked methods: same seed-once rule, tracked in `seeded_blocked_methods`
	seeded_m = [line.strip() for line in (doc.seeded_blocked_methods or "").splitlines() if line.strip()]
	current_m = [line.strip() for line in (doc.blocked_methods or "").splitlines() if line.strip()]
	new_m = [m for m in DEFAULT_BLOCKED_METHODS if m not in seeded_m]
	if new_m:
		doc.blocked_methods = "\n".join(current_m + [m for m in new_m if m not in current_m])
		doc.seeded_blocked_methods = "\n".join(seeded_m + new_m)
		changed = True

	changed |= _seed_playbooks(doc)

	if not (doc.allowed_redirect_uris or "").strip():
		doc.allowed_redirect_uris = "\n".join(DEFAULT_REDIRECT_URIS)
		changed = True

	if changed:
		doc.flags.ignore_permissions = True
		doc.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")


def _seed_doctypes(doc, table, seeded_field, defaults) -> bool:
	"""Add each existing default DocType to `table` once, recording it in `seeded_field`."""
	seeded = [line.strip() for line in (doc.get(seeded_field) or "").splitlines() if line.strip()]
	present = {row.document_type for row in doc.get(table) or []}
	newly_seeded = []
	for dt in defaults:
		if dt in seeded or dt in newly_seeded or not frappe.db.exists("DocType", dt):
			continue
		if dt not in present:
			doc.append(table, {"document_type": dt})
			present.add(dt)
		newly_seeded.append(dt)
	if newly_seeded:
		doc.set(seeded_field, "\n".join(seeded + newly_seeded))
	return bool(newly_seeded)


def _seed_playbooks(doc) -> bool:
	"""Insert each default MCP Playbook once, recorded in `seeded_playbooks`; an existing playbook
	with the same name (edited or created by the admin) is left alone."""
	seeded = [line.strip() for line in (doc.seeded_playbooks or "").splitlines() if line.strip()]
	new = [p for p in DEFAULT_PLAYBOOKS if p["playbook_name"] not in seeded]
	if not new:
		return False
	for playbook in new:
		if not frappe.db.exists("MCP Playbook", playbook["playbook_name"]):
			pb = frappe.get_doc({"doctype": "MCP Playbook", **playbook})
			pb.flags.ignore_links = True  # required_doctype may belong to an app not installed (yet)
			pb.insert(ignore_permissions=True)
	doc.seeded_playbooks = "\n".join(seeded + [p["playbook_name"] for p in new])
	return True
