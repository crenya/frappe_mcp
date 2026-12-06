import json
import os

import frappe
from frappe import _

import frappe_mcp
from frappe_mcp import desk_chat

no_cache = 1

BUNDLE_URL = "/assets/frappe_mcp/crenyamcp_web/"
MCP_PATH = "/api/method/frappe_mcp.api.mcp"
THEMES = {"light", "dark"}


def get_context(context):
	user = frappe.session.user
	if user == "Guest":
		frappe.local.flags.redirect_location = "/login?redirect-to=/crenyamcp"
		raise frappe.Redirect

	context.no_cache = 1
	context.title = "crenyaMCP"
	context.embed = 1 if frappe.form_dict.get("embed") in ("1", 1, "true") else 0
	allowed, reason = desk_chat.access(user)
	context.blocked = "" if allowed else _blocked_message(reason)
	if not allowed:
		return context

	theme = _theme()
	context.theme = theme
	context.js_file, context.css_file = bundle_files()
	config = boot_config(user, theme, context.embed)
	# in a JSON script tag: no "<" so the data can never close the tag
	context.config_json = json.dumps(config).replace("<", "\\u003c")
	return context


def _blocked_message(reason):
	if reason == "off":
		return _(
			"The crenyaMCP chat is not switched on for this site. Ask a System Manager to turn on Show crenyaMCP chat in the desk in MCP Settings."
		)
	return _("You are not allowed to use the crenyaMCP chat. Ask a System Manager for access.")


def _theme():
	"""light or dark from ?theme=, else the user's desk theme, else light (Automatic follows the browser in the page)."""
	theme = (frappe.form_dict.get("theme") or "").lower()
	if theme in THEMES:
		return theme
	desk_theme = (frappe.db.get_value("User", frappe.session.user, "desk_theme") or "").lower()
	return desk_theme if desk_theme in THEMES else "auto"


def site_label():
	label = frappe.db.get_single_value("Website Settings", "app_name")
	if not label:
		label = frappe.defaults.get_global_default("company") or frappe.local.site
	return label


def boot_config(user, theme, embed):
	return {
		"origin": frappe.utils.get_url(),
		"site_label": site_label(),
		"site": frappe.local.site,
		"user": user,
		"full_name": frappe.utils.get_fullname(user),
		"csrf_token": frappe.sessions.get_csrf_token(),
		"version": frappe_mcp.__version__,
		"frappe_major": desk_chat.frappe_major(),
		"theme": theme,
		"embed": bool(embed),
		"mcp_path": MCP_PATH,
	}


def bundle_files():
	"""(js, css) URLs of the web bundle in public/crenyamcp_web/. manifest.json, when present, maps
	"index.js" and "index.css" to their hashed file names (a Vite manifest is read too); else the
	plain names. css may be empty."""
	folder = frappe.get_app_path("frappe_mcp", "public", "crenyamcp_web")
	js, css = "index.js", "index.css"
	try:
		with open(os.path.join(folder, "manifest.json")) as f:
			manifest = json.load(f)
	except (OSError, ValueError):
		manifest = None
	if isinstance(manifest, dict):
		entry = manifest.get("index.html") or next(
			(v for v in manifest.values() if isinstance(v, dict) and v.get("isEntry")), None
		)
		if isinstance(entry, dict):
			js = entry.get("file") or js
			css = (entry.get("css") or [css])[0]
		else:
			js = manifest.get("index.js") or js
			css = manifest.get("index.css") or css
	version = frappe_mcp.__version__
	return (
		_url(folder, js, version),
		_url(folder, css, version),
	)


def _url(folder, name, version):
	name = os.path.basename(str(name))  # the folder only, never a path out of it
	if not os.path.isfile(os.path.join(folder, name)):
		return ""
	return f"{BUNDLE_URL}{name}?v={version}"
