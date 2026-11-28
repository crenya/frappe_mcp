"""global_search: find any record by a name or words in it, in one call, like the desk's search bar.

Built on Frappe's global search index, which checks only DocType-level read. So every hit is checked
again here: the DocType must not be blocked and the user must be able to read that very record (user
permissions, "only if owner" and the rest); hits that fail are dropped silently. Files and system
DocTypes are left out. Masters (customers, suppliers, people, items) come first, since a name usually
means one of them, then documents, in search-rank order within each group.
"""

import frappe
from frappe import _

from frappe_mcp.guards import ToolError, is_blocked
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import READ_ANNOTATIONS

MAX_RESULTS = 30
SKIPPED = {"File", "DocType", "Report", "Module Def", "Page", "Web Page", "Help Article", "Comment"}
MASTERS = [
	"Customer",
	"Supplier",
	"Employee",
	"Item",
	"Lead",
	"CRM Lead",
	"CRM Deal",
	"CRM Organization",
	"Contact",
	"Project",
	"Account",
	"Warehouse",
]
SNIPPET = 160


def _readable(doctype, name):
	if doctype in SKIPPED or is_blocked(doctype):
		return False
	try:
		return frappe.has_permission(doctype, "read", name)
	except Exception:
		return False


def global_search(*, text, doctype=None, limit=None):
	from frappe.utils.global_search import search

	query = (text or "").strip()
	if len(query) < 2:
		raise ToolError(_("text needs at least 2 characters"))
	if doctype and (doctype in SKIPPED or is_blocked(doctype)):
		raise ToolError(_("{0} is not searchable here").format(doctype))
	want = min(int(limit or 20), MAX_RESULTS)

	hits = search(query, start=0, limit=want * 4, doctype=doctype or "")
	results = []
	for hit in hits:
		if len(results) >= want:
			break
		if not _readable(hit.get("doctype"), hit.get("name")):
			continue
		content = " ".join(str(hit.get("content") or "").split())
		results.append(
			{
				"doctype": hit["doctype"],
				"name": hit["name"],
				"snippet": content[:SNIPPET] + ("…" if len(content) > SNIPPET else ""),
			}
		)
	order = {dt: i for i, dt in enumerate(MASTERS)}
	results.sort(key=lambda r: order.get(r["doctype"], len(MASTERS)))
	return jsonable(
		{
			"text": query,
			"results": results,
			"note": None
			if results
			else _("Nothing found. Try one distinctive word, or search_documents with a like filter."),
		}
	)


SEARCH_TOOLS = {
	"global_search": {
		"func": global_search,
		"annotations": READ_ANNOTATIONS,
		"title": "Global Search",
		"description": (
			"Find records by a name or words in them across ERPNext in one call, like the search bar: "
			"customers, suppliers, employees, items, invoices, orders, payments, leads, tasks. Use it first "
			'when the user names something without saying what it is ("Mark & Check", "the Sithara order"); '
			"results list masters first, then documents, each with a snippet. Only records the user may read."
		),
		"inputSchema": schema(
			{
				"text": {"type": "string", "description": "A name, number or words, e.g. 'mark check'"},
				"doctype": {"type": "string", "description": "Only this DocType, e.g. 'Purchase Invoice'"},
				"limit": {"type": "integer", "minimum": 1, "maximum": MAX_RESULTS},
			},
			["text"],
		),
	},
}
