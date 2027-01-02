"""Who cannot use the assistant on this site, and which roles would let them in. Shown in MCP Settings, so that
the administrator sees it before those people meet a refusal."""

import frappe

# every desk user holds these without them being listed on the user (frappe.permissions.AUTOMATIC_ROLES)
EVERYONE = {"All", "Desk User"}
MAX_NAMES = 50


def users_without_access(settings):
	"""{"count", "users": [{"user", "full_name", "roles"}], "add_roles": [...]} of enabled desk users that
	Allowed Roles leaves out; None when it leaves out nobody."""
	allowed = {row.role for row in settings.get("allowed_roles") or [] if row.role}
	if not allowed or allowed & EVERYONE:
		return None
	users = frappe.get_all(
		"User",
		filters={"enabled": 1, "user_type": "System User", "name": ["not in", ["Administrator", "Guest"]]},
		fields=["name", "full_name"],
		order_by="full_name asc",
		limit_page_length=0,
	)
	roles = {}
	for row in frappe.get_all(
		"Has Role", filters={"parenttype": "User"}, fields=["parent", "role"], limit_page_length=0
	):
		roles.setdefault(row.parent, set()).add(row.role)
	out = [u for u in users if not roles.get(u.name, set()) & allowed]
	if not out:
		return None
	return {
		"count": len(out),
		"total": len(users),
		"users": [
			{"user": u.name, "full_name": u.full_name, "roles": sorted(roles.get(u.name, set()))}
			for u in out[:MAX_NAMES]
		],
		"add_roles": _fewest_roles([roles.get(u.name, set()) for u in out]),
	}


def _fewest_roles(role_sets):
	"""A short list of roles that covers every user who has one: the role most of them share first, and of
	equals the plain "… User" role."""
	left = [s for s in role_sets if s]
	picked = []
	while left:
		counts = {}
		for s in left:
			for role in s:
				counts[role] = counts.get(role, 0) + 1
		best = min(counts, key=lambda r: (-counts[r], r == "System Manager", not r.endswith(" User"), r))
		picked.append(best)
		left = [s for s in left if best not in s]
	return picked
