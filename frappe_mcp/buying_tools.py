"""Read-only Procurement answers: compare supplier quotations, and the three-way match of a
Purchase Invoice against its Purchase Orders and Purchase Receipts."""

import frappe
from frappe import _
from frappe.utils import flt

from frappe_mcp.guards import (
	ToolError,
	add_reference_filters,
	check_doctype,
	check_document_references,
	get_fieldtype,
	readable_permlevels,
)
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import READ_ANNOTATIONS

SQ_ITEM = "Supplier Quotation Item"
MAX_QUOTE_LINES = 2000


def compare_supplier_quotations(
	*, request_for_quotation=None, material_request=None, item_code=None, include_drafts=False
):
	if not (request_for_quotation or material_request or item_code):
		raise ToolError(_("Give request_for_quotation, material_request or item_code"))
	meta = check_doctype("Supplier Quotation")
	# child rows inherit the parent's readable permlevels
	get_fieldtype(frappe.get_meta(SQ_ITEM), "base_rate", readable_permlevels(meta))

	filters = [["docstatus", "in", [0, 1] if include_drafts else [1]]]
	for field, value in (
		("request_for_quotation", request_for_quotation),
		("material_request", material_request),
		("item_code", item_code),
	):
		if value:
			filters.append([SQ_ITEM, field, "=", value])

	item_fields = [
		"item_code",
		"item_name",
		"qty",
		"uom",
		"rate",
		"base_rate",
		"lead_time_days",
		"base_amount",
	]
	rows = frappe.get_list(
		"Supplier Quotation",
		filters=add_reference_filters(meta, filters),
		fields=[
			"name",
			"supplier",
			"transaction_date",
			"valid_till",
			"currency",
			"status",
			"docstatus",
			*[f"`tab{SQ_ITEM}`.`{f}` as {f}" for f in item_fields],
		],
		order_by="transaction_date desc",
		limit_page_length=MAX_QUOTE_LINES + 1,
	)
	truncated = len(rows) > MAX_QUOTE_LINES
	rows = rows[:MAX_QUOTE_LINES]

	items, suppliers = {}, {}
	for row in rows:
		if item_code and row.item_code != item_code:
			continue  # other lines of a quotation that also quotes the item
		item = items.setdefault(
			row.item_code, {"item_code": row.item_code, "item_name": row.item_name, "quotes": []}
		)
		item["quotes"].append(
			{
				"supplier": row.supplier,
				"supplier_quotation": row.name,
				"date": row.transaction_date,
				"valid_till": row.valid_till,
				"currency": row.currency,
				"rate": flt(row.rate),
				"base_rate": flt(row.base_rate),
				"qty": flt(row.qty),
				"uom": row.uom,
				"lead_time_days": row.lead_time_days,
				"draft": row.docstatus == 0,
			}
		)
		total = suppliers.setdefault(
			(row.supplier, row.name),
			{"supplier": row.supplier, "supplier_quotation": row.name, "base_total": 0.0, "items_quoted": 0},
		)
		total["base_total"] += flt(row.base_amount)
		total["items_quoted"] += 1

	for item in items.values():
		item["quotes"].sort(key=lambda q: (q["base_rate"], q["lead_time_days"] or 0))
		rates = [q["base_rate"] for q in item["quotes"] if q["base_rate"]]
		if rates:
			item["best_supplier"] = item["quotes"][0]["supplier"]
			item["spread_percent"] = (
				round((max(rates) - min(rates)) / min(rates) * 100, 2) if min(rates) else None
			)

	return jsonable(
		{
			"items": list(items.values()),
			"supplier_totals": sorted(
				suppliers.values(), key=lambda s: (-s["items_quoted"], s["base_total"])
			),
			"quote_lines": len(rows),
			"truncated": truncated,
			"note": _(
				"Ranked by base_rate (company currency), then lead time. Totals only compare like for "
				"like when suppliers quoted the same items and quantities."
			),
		}
	)


def _linked_row(parent_doctype, parent, child_doctype, row_name, fields):
	"""A child row of a document the user may read, else None."""
	if not (parent and row_name):
		return None
	if not frappe.has_permission(parent_doctype, "read", parent):
		raise ToolError(_("No permission to read {0} {1}").format(parent_doctype, parent))
	return frappe.db.get_value(child_doctype, {"name": row_name, "parent": parent}, fields, as_dict=True)


def three_way_match(*, purchase_invoice, rate_tolerance_percent=None, qty_tolerance=None):
	meta = check_doctype("Purchase Invoice")
	if not isinstance(purchase_invoice, str) or not frappe.db.exists("Purchase Invoice", purchase_invoice):
		raise ToolError(_("Purchase Invoice {0} not found").format(purchase_invoice))
	pi = frappe.get_doc("Purchase Invoice", purchase_invoice)
	if not pi.has_permission("read"):
		raise ToolError(_("No permission to read Purchase Invoice {0}").format(purchase_invoice))
	check_document_references(meta, pi)
	rate_tol = flt(rate_tolerance_percent)
	qty_tol = flt(qty_tolerance)

	lines, issues_total = [], 0
	for item in pi.items:
		issues = []
		line = {
			"idx": item.idx,
			"item_code": item.item_code,
			"invoice_qty": flt(item.qty),
			"invoice_rate": flt(item.rate),
			"purchase_order": item.purchase_order,
			"purchase_receipt": item.purchase_receipt,
		}
		po_row = _linked_row(
			"Purchase Order",
			item.purchase_order,
			"Purchase Order Item",
			item.po_detail,
			["qty", "rate", "received_qty", "billed_amt", "amount"],
		)
		if not po_row:
			issues.append("no_purchase_order")
		else:
			line.update(order_qty=flt(po_row.qty), order_rate=flt(po_row.rate))
			if abs(flt(item.rate) - flt(po_row.rate)) > flt(po_row.rate) * rate_tol / 100 + 0.005:
				issues.append("rate_differs_from_order")
			if flt(item.qty) > flt(po_row.qty) + qty_tol:
				issues.append("billed_more_than_ordered")

		if pi.update_stock:
			line["received_qty"] = flt(item.qty)  # this invoice is the receipt
		else:
			pr_row = _linked_row(
				"Purchase Receipt",
				item.purchase_receipt,
				"Purchase Receipt Item",
				item.pr_detail,
				["qty", "rate"],
			)
			if pr_row:
				line["received_qty"] = flt(pr_row.qty)
			elif po_row:
				line["received_qty"] = flt(po_row.received_qty)
				line["received_qty_source"] = "purchase order (all receipts)"
			else:
				issues.append("no_receipt")
			if "received_qty" in line and flt(item.qty) > line["received_qty"] + qty_tol:
				issues.append("billed_more_than_received")

		line["issues"] = issues
		line["status"] = "matched" if not issues else "check"
		issues_total += bool(issues)
		lines.append(line)

	return jsonable(
		{
			"purchase_invoice": pi.name,
			"supplier": pi.supplier,
			"bill_no": pi.get("bill_no"),
			"currency": pi.currency,
			"grand_total": flt(pi.grand_total),
			"docstatus": pi.docstatus,
			"status": "matched" if not issues_total else "mismatch",
			"lines_with_issues": issues_total,
			"lines": lines,
		}
	)


BUYING_TOOLS = {
	"compare_supplier_quotations": {
		"func": compare_supplier_quotations,
		"requires": ["Supplier Quotation"],
		"annotations": READ_ANNOTATIONS,
		"title": "Compare Supplier Quotations",
		"description": (
			"Compare supplier quotations per item for a Request for Quotation, Material Request or item: "
			"each supplier's rate (also in company currency), lead time and validity, cheapest first, with "
			"the price spread and per-quotation totals. Submitted quotations only unless include_drafts."
		),
		"inputSchema": schema(
			{
				"request_for_quotation": {"type": "string"},
				"material_request": {"type": "string"},
				"item_code": {"type": "string"},
				"include_drafts": {"type": "boolean"},
			}
		),
	},
	"three_way_match": {
		"func": three_way_match,
		"requires": ["Purchase Invoice"],
		"annotations": READ_ANNOTATIONS,
		"title": "Three-Way Match",
		"description": (
			"Check a Purchase Invoice line by line against its Purchase Order (rate, ordered qty) and "
			"Purchase Receipt (received qty). Each line gets status matched/check with issues such as "
			"rate_differs_from_order, billed_more_than_received, no_purchase_order, no_receipt."
		),
		"inputSchema": schema(
			{
				"purchase_invoice": {"type": "string"},
				"rate_tolerance_percent": {"type": "integer", "minimum": 0, "description": "Default 0"},
				"qty_tolerance": {"type": "integer", "minimum": 0, "description": "Default 0"},
			},
			["purchase_invoice"],
		),
	},
}
