"""Why an error appeared: the exact rule in the code that raised it, in any installed app.

`explain_error` takes the message the user saw ("Row 3: Rate cannot be greater than ...", in the
user's language too) and finds where it comes from: the translatable message strings of every
installed app (Frappe, ERPNext, compliance, partner and custom apps), the site's Server Scripts and
Client Scripts. Each match carries a stable rule id (app:file:function:line), the message template,
and, for System Managers, the lines around it with anything that looks like a secret masked.

Only Python and JavaScript files inside each app's own package are read (never site config, .env or
anything outside apps/<app>/<app>/), with a size cap per file. The strings of an app are indexed once
per app version and kept in the cache, so a lookup is a few milliseconds.
"""

import hashlib
import json
import os
import re

import frappe
from frappe import _

from frappe_mcp.guards import ToolError, is_blocked
from frappe_mcp.utils import schema

INDEX_PREFIX = "frappe_mcp:error_index:"
INDEX_SECONDS = 7 * 24 * 3600
RESULT_PREFIX = "frappe_mcp:error_lookup:"
RESULT_SECONDS = 24 * 3600
MAX_FILE_BYTES = 512 * 1024
MAX_MATCHES = 5
SNIPPET_BEFORE = 14
SNIPPET_AFTER = 3
RATE_LIMIT_PER_HOUR = 60
SKIP_DIRS = {"node_modules", "dist", "public/dist", "translations", "locale", "__pycache__", ".git", "tests"}
# _("text"), __("text"), _(\n "long " "text"): a translatable literal, possibly split over lines
_LITERAL = r"""(?:"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')"""
_CALL = re.compile(r"(?<![A-Za-z0-9_.])_{1,2}\(\s*((?:" + _LITERAL + r"\s*)+)[,)]")
_PART = re.compile(_LITERAL)
_STRING = re.compile(r"""(?<![A-Za-z0-9_])_{1,2}\(\s*(["'])((?:\\.|(?!\1).){8,400}?)\1""")
MIN_COVERAGE = 0.45
_RAISES = re.compile(r"throw|msgprint|raise|show_alert|validated\s*=\s*false")
_PLACEHOLDER = re.compile(r"\{\d*\}|\{[a-z_]+\}|%\(?[a-z_]*\)?[sd]")
_TAG = re.compile(r"<[^>]+>")
_SECRET = re.compile(
	r"""(?ix)
	((?:api[_-]?key|secret|token|passw(?:or)?d|pwd|auth|bearer|private[_-]?key|access[_-]?key)\w*
	\s*[:=]\s*)(["']?)[^\s"',)]{4,}\2
	|\b[A-Za-z0-9+/]{40,}={0,2}\b
	|\b[0-9a-f]{32,}\b
	"""
)


def _norm(text):
	return re.sub(r"\s+", " ", _TAG.sub(" ", str(text or ""))).strip()


def _pieces(template):
	"""The literal parts of a message template, between its placeholders."""
	return [p.strip(" .:,") for p in _PLACEHOLDER.split(template) if len(p.strip(" .:,")) >= 3]


def _app_root(app):
	"""The app's own package folder, apps/<app>/<app> in this bench, resolved; files are only read inside
	it (never sites/, config files or anything outside the app)."""
	from frappe.utils import get_bench_path

	path = os.path.join(get_bench_path(), "apps", app, app)
	return os.path.realpath(path) if os.path.isdir(path) else None


def _build_index(app):
	root = _app_root(app)
	entries = []
	if not root:
		return entries
	for folder, dirs, files in os.walk(root, followlinks=False):
		rel_folder = os.path.relpath(folder, root)
		dirs[:] = [
			d
			for d in dirs
			if d not in SKIP_DIRS and os.path.join(rel_folder, d).lstrip("./") not in SKIP_DIRS
		]
		for name in files:
			if not name.endswith((".py", ".js")) or name.endswith(".min.js") or name.startswith("test_"):
				continue
			path = os.path.join(folder, name)
			try:
				if os.path.islink(path) or os.path.getsize(path) > MAX_FILE_BYTES:
					continue
				with open(path, encoding="utf-8", errors="replace") as f:
					content = f.read()
				if "_(" not in content:
					continue
				rel = os.path.relpath(path, root)
				for m in _CALL.finditer(content):
					text = "".join(p[1:-1] for p in _PART.findall(m.group(1)))
					text = text.replace("\\'", "'").replace('\\"', '"')
					if 12 <= len(text) <= 500 and " " in text and _pieces(text):
						entries.append((text, rel, content.count("\n", 0, m.start()) + 1))
			except OSError:
				continue
	return entries


def _index(app):
	version = getattr(frappe.get_module(app), "__version__", "")
	key = f"{INDEX_PREFIX}{app}:{version}"
	cached = frappe.cache.get_value(key, expires=True)
	if cached is not None:
		return json.loads(cached)
	entries = _build_index(app)
	frappe.cache.set_value(key, json.dumps(entries), expires_in_sec=INDEX_SECONDS)
	return entries


def clear_error_index():
	frappe.cache.delete_keys(INDEX_PREFIX)
	frappe.cache.delete_keys(RESULT_PREFIX)


def warm_error_index():
	"""Build every app's index ahead of the first lookup (run in the background after migrate), so the
	first error a user asks about is answered as fast as the rest."""
	for app in frappe.get_installed_apps():
		try:
			_index(app)
		except Exception:
			frappe.log_error(title=f"frappe_mcp: error index of {app} could not be built")


def _score(template, message_lower):
	"""How much of the message this template explains: its literal parts must all appear, in order,
	and cover most of the message (the rest being the values filled in)."""
	pieces = _pieces(template)
	if not pieces:
		return 0
	pos = 0
	for p in pieces:
		pos = message_lower.find(p.lower(), pos)
		if pos < 0:
			return 0
		pos += len(p)
	covered = sum(len(p) for p in pieces)
	starts = message_lower.lstrip(" #0123456789.:").startswith(pieces[0].lower().lstrip(" #0123456789.:"))
	if covered / max(len(message_lower), 1) >= MIN_COVERAGE or covered >= 25 or (starts and covered >= 12):
		return covered
	return 0


def _source_templates(message):
	"""The English templates a message may come from: itself, or the source of a translation of it in
	the user's (or the site's) language."""
	out = [message]
	langs = {frappe.local.lang, frappe.db.get_default("lang")} - {None, "", "en"}
	if langs:
		from frappe.translate import get_all_translations

		lower = message.lower()
		for lang in langs:
			for source, translated in (get_all_translations(lang) or {}).items():
				if isinstance(translated, str) and _score(translated, lower) > 0:
					out.append(source)
	return out


def _function_at(lines, lineno):
	for i in range(lineno - 1, -1, -1):
		m = re.match(r"\s*(?:async\s+)?def\s+(\w+)|\s*(\w+)\s*[:(]\s*function|\s*function\s+(\w+)", lines[i])
		if m:
			return next(g for g in m.groups() if g)
	return None


def _redact(text):
	return _SECRET.sub(lambda m: (m.group(1) or "") + "•••" if m.group(1) else "•••", text)


def _locate(app, rel, lineno, with_code):
	root = _app_root(app)
	path = os.path.realpath(os.path.join(root, rel)) if root else None
	if not path or not path.startswith(root + os.sep) or not os.path.isfile(path):
		return None, None
	with open(path, encoding="utf-8", errors="replace") as f:
		lines = f.read().splitlines()
	func = _function_at(lines, lineno)
	code = None
	if with_code:
		start, end = max(0, lineno - 1 - SNIPPET_BEFORE), min(len(lines), lineno + SNIPPET_AFTER)
		code = _redact("\n".join(f"{i + 1}: {lines[i]}" for i in range(start, end)))
	return func, code


def _scripts(message_lower, with_code):
	out = []
	for doctype, fields in (
		("Server Script", ["name", "script_type", "reference_doctype", "doctype_event", "script"]),
		("Client Script", ["name", "dt as reference_doctype", "view", "script"]),
	):
		if is_blocked(doctype) or not frappe.db.exists("DocType", doctype):
			continue
		filters = {"disabled": 0} if doctype == "Server Script" else {"enabled": 1}
		for s in frappe.get_all(doctype, filters=filters, fields=fields):
			script_lines = (s.script or "").splitlines()
			for lineno, line in enumerate(script_lines, 1):
				near = " ".join(script_lines[max(0, lineno - 3) : lineno + 1])
				if not _RAISES.search(near):
					continue  # only messages the script shows or raises, not every string in it
				for m in (
					_STRING.finditer(line) if "_(" in line else re.finditer(r"""(["'])(.{8,300}?)\1""", line)
				):
					if _score(m.group(2), message_lower):
						entry = {
							"rule_id": f"{doctype}:{s.name}:{lineno}",
							"source": doctype,
							"name": s.name,
							"doctype": s.reference_doctype,
							"event": s.get("doctype_event") or s.get("view"),
							"line": lineno,
							"message_template": m.group(2),
						}
						if with_code:
							lines = s.script.splitlines()
							start = max(0, lineno - 1 - SNIPPET_BEFORE)
							entry["code"] = _redact(
								"\n".join(
									f"{i + 1}: {lines[i]}"
									for i in range(start, min(len(lines), lineno + SNIPPET_AFTER))
								)
							)
						out.append(entry)
						break
	return out


def _rate_limit():
	key = f"frappe_mcp:error_rate:{frappe.session.user}"
	count = frappe.cache.incrby(key, 1)
	if count == 1:
		frappe.cache.expire(key, 3600)
	if count > RATE_LIMIT_PER_HOUR:
		raise ToolError(_("Too many error lookups this hour; try again later"))


def explain_error(message, doctype=None):
	message = _norm(message)
	if len(message) < 8:
		raise ToolError(_("Give the full error message the user saw"))
	with_code = "System Manager" in frappe.get_roles()
	key = RESULT_PREFIX + hashlib.md5(f"{message}#{frappe.local.lang}#{int(with_code)}".encode()).hexdigest()
	cached = frappe.cache.get_value(key, expires=True)
	if cached is not None:
		return json.loads(cached)
	_rate_limit()

	templates = _source_templates(message)
	lowers = [t.lower() for t in templates]
	hits = []
	for app in frappe.get_installed_apps():
		for text, rel, lineno in _index(app):
			score = max(_score(text, low) for low in lowers)
			if score:
				hits.append((score, app, rel, lineno, text))
	hits.sort(key=lambda h: (-h[0], h[1] != "frappe", h[1], h[2], h[3]))
	matches = []
	for _hit_score, app, rel, lineno, text in hits[:MAX_MATCHES]:
		func, code = _locate(app, rel, lineno, with_code)
		entry = {
			"rule_id": f"{app}:{rel}:{func or '-'}:{lineno}",
			"source": "app",
			"app": app,
			"file": rel,
			"function": func,
			"line": lineno,
			"message_template": text,
		}
		if code:
			entry["code"] = code
		matches.append(entry)
	matches[:0] = _scripts(message.lower(), with_code)  # the site's own scripts first: they are local rules

	out = {
		"message": message,
		"matches": matches[: MAX_MATCHES + 3],
		"note": _(
			"Each match is a place that raises this message; the first is the best fit. Explain the "
			"condition around it in plain words and what to change on this site (a setting, a field, the "
			"document, a role); a Server or Client Script is the site's own rule. code is shown to System "
			"Managers only, with secrets masked."
		)
		if matches
		else _(
			"No installed app or site script has this message: it may come from outside (a browser, a "
			"proxy, an integration) or be worded differently. Ask for the exact text or a screenshot."
		),
	}
	if doctype:
		out["doctype"] = doctype
	frappe.cache.set_value(key, json.dumps(out), expires_in_sec=RESULT_SECONDS)
	return out


ERROR_TOOLS = {
	"explain_error": {
		"func": explain_error,
		"annotations": {"readOnlyHint": True, "openWorldHint": False},
		"title": "Explain Error",
		"description": (
			"Where an error message comes from ('why won't this save?', 'what does this error mean?', a "
			"message in the user's language): the rule in the code of any installed app (Frappe, ERPNext, "
			"compliance, partner and custom apps) or the site's Server and Client Scripts that raises it. "
			"Each match has a stable rule id (app:file:function:line), the message template and, for "
			"System Managers, the code around it with secrets masked."
		),
		"inputSchema": schema(
			{
				"message": {"type": "string", "description": "The error message exactly as shown"},
				"doctype": {
					"type": "string",
					"description": "Optional: the DocType of the form it appeared on",
				},
			},
			["message"],
		),
	},
}
