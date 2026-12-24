"""The crenyaMCP chat inside the ERPNext desk.

The chat UI is a separate web bundle (public/crenyamcp_web/) shown on /crenyamcp, which the desk
launcher (public/js/crenyamcp_launcher.js) frames in a side panel. This module decides who gets it
and adds the launcher to desk pages. The browser talks to Crenya AI with the user's own sign-in;
nothing here holds an AI key or calls a model.
"""

import re

import frappe

from frappe_mcp.settings import get_settings

PAGE_PATH = "/crenyamcp"
LAUNCHER = "/assets/frappe_mcp/js/crenyamcp_launcher.js"
# apps with an integration of their own, where no launcher belongs (same exception as Flow's)
WITHOUT_LAUNCHER = {"raven"}
# Flow's launcher script tag, matched by its bundled asset name (flow_launcher.bundle.<hash>.js)
FLOW_SCRIPT = re.compile(r"<script\b[^>]*flow_launcher[^>]*>\s*</script>", re.IGNORECASE)


def frappe_major():
	try:
		return int(str(frappe.__version__).split(".")[0])
	except (ValueError, AttributeError):
		return 0


def access(user=None):
	"""(allowed, reason): whether desk chat is on and this user may use it.

	reason is "" when allowed, else "off", "login", "mcp" (the MCP access rules refuse the user) or
	"role" (not in Desk Chat Roles)."""
	from frappe_mcp import api

	user = user or frappe.session.user
	settings = get_settings()
	if not settings.get("desk_chat"):
		return False, "off"
	if user == "Guest":
		return False, "login"
	try:
		api._check_access(settings, user)
	except api._Denied:
		return False, "mcp"
	roles = {row.role for row in settings.get("desk_chat_roles") or [] if row.role}
	if roles and not roles & set(frappe.get_roles(user)):
		return False, "role"
	return True, ""


def get_roots():
	"""First path segments of desk pages. v16 uses what Flow does: the apps screen routes plus Studio."""
	roots = {"app"}
	if frappe_major() >= 16:
		roots |= {"desk", "studio"}
		for app in frappe.get_hooks("add_to_apps_screen") or []:
			route = (app.get("route") or "").strip("/").split("/")[0]
			if route:
				roots.add(route)
	return roots - WITHOUT_LAUNCHER


def add_to_page(response, request):
	"""`after_request` hook: with desk chat on, adds our launcher to desk pages of allowed users and,
	unless MCP Settings keep Flow, takes Flow's launcher out of them. Never breaks a page."""
	try:
		_add_to_page(response, request)
	except Exception:
		frappe.logger("frappe_mcp").error("desk chat launcher failed", exc_info=True)


def _add_to_page(response, request):
	if response is not None and request is not None and request.path.rstrip("/") == PAGE_PATH:
		# the chat page is framed only by the desk it is served from
		response.headers["X-Frame-Options"] = "SAMEORIGIN"
		response.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
		return

	if (
		response is None
		or request is None
		or request.method != "GET"
		or response.status_code != 200
		or response.mimetype != "text/html"
		or not get_settings().get("desk_chat")
		or [*request.path.split("/"), ""][1] not in get_roots()
	):
		return

	html = response.get_data(as_text=True)
	keep_flow = bool(get_settings().get("keep_flow"))
	# the desk is also served to Guests (login redirects happen in the client), so strip Flow for
	# everyone while the chat is on, but add ours only for those who may use it
	stripped = html if keep_flow else FLOW_SCRIPT.sub("", html)
	allowed, _reason = access()
	if allowed and LAUNCHER not in stripped:
		head, body_end, tail = stripped.rpartition("</body>")
		if not body_end:
			return
		version = _version()
		flow = " data-keep-flow" if keep_flow else ""
		script = f'<script src="{LAUNCHER}?v={version}" defer data-crenyamcp-launcher{flow}></script>'
		stripped = head + script + body_end + tail
	if stripped != html:
		response.set_data(stripped)


def _version():
	import frappe_mcp

	return frappe_mcp.__version__
