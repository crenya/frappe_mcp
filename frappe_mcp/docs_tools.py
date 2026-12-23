"""The official Frappe documentation (docs.frappe.io), searched and read for a user's question.

docs.frappe.io publishes, for every space (ERPNext, Frappe HR, CRM, Helpdesk, Framework, ...), an
index of its pages (`<space>/llms.txt`) and the Markdown source of every page (the page URL with
`.md`). `frappe_docs` searches the indexes of the spaces for the apps installed on this site and
returns the best matching pages with the text of the best one, or reads a page given by its URL.
Indexes are kept a day and pages a week, so a question costs at most a few requests. Only
docs.frappe.io is ever fetched; nothing about the site or the user is sent.
"""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import frappe
from frappe import _

from frappe_mcp.guards import ToolError
from frappe_mcp.utils import schema

DOCS_HOST = "docs.frappe.io"
DOCS_ROOT = f"https://{DOCS_HOST}/"
# installed app -> its space on docs.frappe.io
APP_SPACES = {
	"frappe": "framework",
	"erpnext": "erpnext",
	"hrms": "hr",
	"crm": "crm",
	"helpdesk": "helpdesk",
	"lms": "learning",
	"lending": "lending",
	"education": "education",
	"insights": "insights",
	"builder": "builder",
	"raven": "raven",
	"drive": "drive",
	"wiki": "wiki",
}
# spaces that may be asked for by name even when no installed app maps to them
SPACES = sorted(set(APP_SPACES.values()) | {"cloud"})
INDEX_CACHE_SECONDS = 24 * 3600
PAGE_CACHE_SECONDS = 7 * 24 * 3600
TIMEOUT_SECONDS = 10
MAX_RESULTS = 8
MAX_PAGE_CHARS = 30000
USER_AGENT = "frappe_mcp docs search"
STOPWORDS = {
	"a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does", "for", "from", "how", "i",
	"in", "is", "it", "my", "of", "on", "or", "the", "to", "what", "when", "where", "which", "why",
	"with", "erpnext", "frappe",
}  # fmt: skip

_HEADER = re.compile(r"^(\s*)- \*\*(.+?)\*\*\s*$")
_ENTRY = re.compile(r"^(\s*)- \[(.+?)\]\(<?(https://docs\.frappe\.io/[^)\s>]+)>?\)(?::\s*(.*))?\s*$")
_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_DOC_LINK = re.compile(r"\]\((/[a-z][^)\s]*)\)")
MAX_RELATED = 20


class DocsUnavailable(Exception):
	pass


def _get(url):
	import requests

	try:
		r = requests.get(url, timeout=TIMEOUT_SECONDS, headers={"User-Agent": USER_AGENT})
	except requests.RequestException as e:
		raise DocsUnavailable(str(e)) from e
	if urlparse(r.url).hostname != DOCS_HOST:
		raise DocsUnavailable("redirected away from the docs")
	if r.status_code == 404:
		return None
	if r.status_code != 200:
		raise DocsUnavailable(f"HTTP {r.status_code}")
	r.encoding = "utf-8"
	return r.text


def parse_index(text, space):
	"""The pages an llms.txt index lists: title, url (without .md), description and section path."""
	entries, stack, seen = [], [], set()
	for line in (text or "").splitlines():
		header = _HEADER.match(line)
		entry = _ENTRY.match(line) if not header else None
		if not (header or entry):
			continue
		depth = len((header or entry).group(1).expandtabs(2)) // 2
		while stack and stack[-1][0] >= depth:
			stack.pop()
		if header:
			stack.append((depth, header.group(2).strip()))
			continue
		title, url, description = entry.group(2).strip(), entry.group(3), (entry.group(4) or "").strip()
		url = url[:-3] if url.endswith(".md") else url
		if url not in seen:
			seen.add(url)
			entries.append(
				{
					"title": title,
					"url": url,
					"description": description,
					"section": " > ".join(s for _d, s in stack),
					"space": space,
				}
			)
		stack.append((depth, title))
	return entries


def _spaces(space=None):
	if space:
		if space not in SPACES:
			raise ToolError(_("Unknown docs space {0}. Known: {1}").format(space, ", ".join(SPACES)))
		return [space]
	installed = frappe.get_installed_apps()
	return [APP_SPACES[app] for app in installed if app in APP_SPACES]


def _indexes(spaces):
	"""Entries of each space's index, from the cache or fetched (in parallel) when missing."""
	out, missing = {}, []
	for space in spaces:
		cached = frappe.cache.get_value(f"frappe_mcp:docs_index:{space}", expires=True)
		if cached is not None:
			out[space] = json.loads(cached)
		else:
			missing.append(space)
	if missing:
		with ThreadPoolExecutor(max_workers=min(6, len(missing))) as pool:
			fetched = list(pool.map(_fetch_index, missing))
		failed = []
		for space, result in zip(missing, fetched, strict=True):
			if isinstance(result, Exception):
				failed.append(space)
				continue
			entries = parse_index(result, space)
			frappe.cache.set_value(
				f"frappe_mcp:docs_index:{space}", json.dumps(entries), expires_in_sec=INDEX_CACHE_SECONDS
			)
			out[space] = entries
		if failed and not out:
			raise ToolError(
				_(
					"The official docs at docs.frappe.io could not be reached from this site. "
					"Try again later, or open {0} in a browser."
				).format(DOCS_ROOT)
			)
	return out


def _fetch_index(space):
	try:
		return _get(f"{DOCS_ROOT}{space}/llms.txt") or ""
	except DocsUnavailable as e:
		return e


def _words(text):
	out = []
	text = re.sub(r"\b([a-z])-(?=[a-z])", r"\1", (text or "").lower())  # e-invoice, e-way
	for w in re.findall(r"[a-z0-9]+", text):
		if len(w) < 2 or w in STOPWORDS:
			continue
		out.append(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
	return out


def _score(entry, terms, phrase):
	title = set(_words(entry["title"]))
	slug = set(_words(entry["url"].rsplit("/", 1)[-1].replace("_", "-")))
	desc = set(_words(entry["description"]))
	section = set(_words(entry["section"]))
	score, hits = 0.0, 0
	for t in terms:
		hit = 0
		if t in title:
			hit = 4
		elif t in slug:
			hit = 3
		elif t in desc:
			hit = 1.5
		elif t in section:
			hit = 1
		if hit:
			hits += 1
			score += hit
	if not hits:
		return 0
	score *= hits / len(terms)  # pages that match every word come first
	if phrase and phrase in entry["title"].lower():
		score += 5
	if title == set(terms):
		score += 8  # the page named exactly what was asked
	return score - 0.3 * len(title - set(terms))  # then the shorter, more specific titles


def search_docs(query, space=None):
	spaces = _spaces(space)
	terms = list(dict.fromkeys(_words(query)))
	if not terms:
		raise ToolError(_("Give a few words to search the docs for, in English"))
	phrase = " ".join(re.findall(r"[a-z0-9]+", query.lower()))
	entries = [e for es in _indexes(spaces).values() for e in es]
	ranked = sorted(((s, e) for e in entries if (s := _score(e, terms, phrase)) > 0), key=lambda x: -x[0])
	return [e for _s, e in ranked[:MAX_RESULTS]]


def _front_matter(text):
	meta = {}
	if text.startswith("---"):
		end = text.find("\n---", 3)
		if end != -1:
			for line in text[3:end].splitlines():
				key, sep, value = line.partition(":")
				if sep:
					meta[key.strip()] = value.strip().strip("\"'")
			text = text[end + 4 :]
	return meta, text.strip()


def _page_url(url):
	url = (url or "").strip()
	parsed = urlparse(url)
	if parsed.scheme != "https" or parsed.hostname != DOCS_HOST or parsed.username or parsed.port:
		raise ToolError(_("Only pages on {0} can be read").format(DOCS_ROOT))
	path = parsed.path.rstrip("/")
	if path.endswith(".md"):
		path = path[:-3]
	if not path:
		raise ToolError(_("Give the URL of a page, e.g. {0}erpnext/payment-entry").format(DOCS_ROOT))
	return f"https://{DOCS_HOST}{path}"


def read_page(url, max_chars=MAX_PAGE_CHARS):
	url = _page_url(url)
	key = f"frappe_mcp:docs_page:{url}"
	text = frappe.cache.get_value(key, expires=True)
	if text is None:
		try:
			text = _get(url + ".md")
		except DocsUnavailable:
			raise ToolError(
				_("The page {0} could not be read from docs.frappe.io right now; try again later").format(url)
			) from None
		if text is None:
			raise ToolError(_("There is no page at {0}").format(url))
		frappe.cache.set_value(key, text, expires_in_sec=PAGE_CACHE_SECONDS)
	meta, body = _front_matter(text)
	# a screenshot is kept as what it shows, so the page can be explained without it
	body = _IMAGE.sub(lambda m: f"(screenshot: {m.group(1).strip()})" if m.group(1).strip() else "", body)
	body = _DOC_LINK.sub(lambda m: f"]({DOCS_ROOT.rstrip('/')}{m.group(1)})", body)
	body = re.sub(r"\n{3,}", "\n\n", body)
	title = re.sub(r"\s*\|[^|]*Documentation$", "", (meta.get("title") or "").replace("\\n", " ")).strip()
	out = {
		"title": title or url.rsplit("/", 1)[-1],
		"url": meta.get("url") or url,
		"updated": meta.get("updated"),
		"content": body[:max_chars],
	}
	if len(body) > max_chars:
		out["truncated"] = True
	related = []
	for m in re.finditer(r"\[([^\]]+)\]\((https://docs\.frappe\.io/[^)\s#]+)", body):
		link = m.group(2).removesuffix(".md")
		if link != out["url"] and link not in {r["url"] for r in related}:
			related.append({"title": m.group(1).strip(), "url": link})
	if related:
		out["related"] = related[:MAX_RELATED]  # pages this one points to, for the next question
	return out


def frappe_docs(query=None, url=None, space=None):
	"""Search the official docs for the installed apps, or read one page."""
	if url:
		page = read_page(url)
		return {"page": page, "source": page["url"]}
	if not (query or "").strip():
		raise ToolError(_("Give a query to search the docs, or the url of a page to read"))
	matches = search_docs(query, space)
	out = {
		"query": query,
		"spaces": sorted({m["space"] for m in matches}) or _spaces(space),
		"matches": matches,
	}
	if matches:
		try:
			out["page"] = read_page(matches[0]["url"])
		except ToolError as e:
			out["page_error"] = str(e)
	else:
		out["note"] = _(
			"No page of the official docs matches these words; try other words (the docs are in English)"
		)
	return out


DOCS_TOOLS = {
	"frappe_docs": {
		"func": frappe_docs,
		"annotations": {"readOnlyHint": True, "openWorldHint": True},
		"title": "Official Frappe Docs",
		"description": (
			"Search and read the official documentation at docs.frappe.io for the apps installed on this "
			"site (ERPNext, Frappe HR, CRM, Helpdesk, Learning, Lending, Education, Insights, Builder, "
			"Raven, Drive, Wiki and the Frappe Framework; Frappe Cloud on request). With query it returns "
			"the best matching pages (title, link, section, summary) and the text of the best one; with url "
			"it returns the text of that page, with screenshots given as what they show and the pages it "
			"links to. Each page carries its link and when it was last updated. "
			"Only docs.frappe.io is read, and nothing about the site is sent."
		),
		"inputSchema": schema(
			{
				"query": {
					"type": "string",
					"description": "What to look up, in English, e.g. 'payment terms', 'perpetual inventory', 'leave encashment'",
				},
				"url": {
					"type": "string",
					"description": "A docs.frappe.io page to read, e.g. https://docs.frappe.io/erpnext/payment-entry",
				},
				"space": {
					"type": "string",
					"enum": SPACES,
					"description": "Optional: search only this part of the docs (e.g. 'erpnext', 'hr', 'framework', 'cloud')",
				},
			}
		),
	},
}
