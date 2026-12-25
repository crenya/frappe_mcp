"""Read-only stock answer: what to reorder, from reorder levels, projected stock and recent usage.

Sites hold far more Bin rows than one call may scan, so candidates are narrowed first: bins with
negative projected stock, bins with an Item Reorder level, and (with `cover_days`) bins that had
outflows in the look-back window. Everything runs as the session user through `frappe.get_list`.
"""

import frappe
from frappe import _
from frappe.utils import add_days, flt

from frappe_mcp.business_tools import MAX_SCANNED, _as_of, query
from frappe_mcp.guards import (
	ToolError,
	add_reference_filters,
	check_doctype,
	clamp_limit,
	readable_permlevels,
)
from frappe_mcp.utils import jsonable, schema, sql_function
from frappe_mcp.write_tools import READ_ANNOTATIONS

REORDER_REASONS = ("below_reorder_level", "low_cover", "negative_projected")


def reorder_note(result):
	"""What the lines to reorder are made of, in one line. Today and the dashboard both show it."""
	parts = []
	if n := result["by_reason"]["below_reorder_level"]:
		parts.append(_("{0} below their reorder level").format(n))
	if n := result["by_reason"]["negative_projected"]:
		parts.append(_("{0} below zero with no reorder level set").format(n))
	return ", ".join(parts) or None


def reorder_suggestion(bin_row, level, reorder_qty, avg_daily_out, cover_days):
	"""(suggested_qty, reason) for one bin, mirroring ERPNext's auto re-order where a level is set."""
	projected = flt(bin_row.get("projected_qty"))
	if level and projected < level:
		return max(flt(reorder_qty), level - projected), "below_reorder_level"
	if cover_days and avg_daily_out:
		target = avg_daily_out * cover_days
		if projected < target:
			return target - projected, "low_cover"
	if projected < 0:
		return -projected, "negative_projected"
	return 0, None


def days_of_cover(bin_row, avg_daily_out):
	if not avg_daily_out:
		return None
	return round(max(flt(bin_row.get("projected_qty")), 0) / avg_daily_out, 1)


def _warehouse_filter(company, warehouse):
	if warehouse:
		return [["warehouse", "descendants of (inclusive)", warehouse]]
	if company:
		names = [
			w.name for w in query("Warehouse", [["company", "=", company], ["is_group", "=", 0]], ["name"])
		]
		return [["warehouse", "in", names or [""]]]
	return []


def _reorder_levels(warehouses):
	"""{(item, warehouse): Item Reorder row} for items with a reorder level, as the user may read Item."""
	meta = check_doctype("Item")
	field = meta.get_field("reorder_levels")
	permlevels = readable_permlevels(meta)  # None: all levels
	if not field or (permlevels is not None and (field.permlevel or 0) not in permlevels):
		return {}
	filters = [["Item Reorder", "warehouse_reorder_level", ">", 0], ["disabled", "=", 0]]
	filters += [["Item Reorder", *f] for f in warehouses]
	rows = frappe.get_list(
		"Item",
		filters=add_reference_filters(meta, filters),
		fields=[
			"name as item_code",
			"`tabItem Reorder`.warehouse as warehouse",
			"`tabItem Reorder`.warehouse_reorder_level as level",
			"`tabItem Reorder`.warehouse_reorder_qty as reorder_qty",
			"`tabItem Reorder`.material_request_type as material_request_type",
		],
		limit_page_length=MAX_SCANNED,
	)
	return {(r.item_code, r.warehouse): r for r in rows}


def _outflows(company, warehouses, as_of, lookback_days):
	"""{(item, warehouse): qty out} over the look-back window (cancelled entries and stock
	reconciliations excluded)."""
	meta = check_doctype("Stock Ledger Entry")
	filters = [
		["is_cancelled", "=", 0],
		["actual_qty", "<", 0],
		["voucher_type", "!=", "Stock Reconciliation"],
		["posting_date", ">", add_days(as_of, -lookback_days)],
		["posting_date", "<=", as_of],
		*warehouses,
	]
	if company:
		filters.append(["company", "=", company])
	rows = frappe.get_list(
		"Stock Ledger Entry",
		filters=add_reference_filters(meta, filters),
		fields=["item_code", "warehouse", sql_function("sum", "actual_qty", "qty")],
		group_by="item_code, warehouse",
		limit_page_length=MAX_SCANNED,
	)
	return {(r.item_code, r.warehouse): -flt(r.qty) for r in rows}


def _bins(warehouses, items):
	fields = [
		"item_code",
		"warehouse",
		"actual_qty",
		"projected_qty",
		"reserved_qty",
		"ordered_qty",
		"indented_qty",
		"stock_uom",
	]
	rows = query("Bin", [["projected_qty", "<", 0], *warehouses], fields)
	seen = {(r.item_code, r.warehouse) for r in rows}
	items = sorted(items)
	for start in range(0, len(items), 500):
		for r in query("Bin", [["item_code", "in", items[start : start + 500]], *warehouses], fields):
			if (r.item_code, r.warehouse) not in seen:
				seen.add((r.item_code, r.warehouse))
				rows.append(r)
	return rows


def stock_reorder(
	*,
	company=None,
	warehouse=None,
	item_group=None,
	as_of=None,
	lookback_days=None,
	cover_days=None,
	limit=None,
):
	as_of = _as_of(as_of)
	limit = clamp_limit(limit)
	try:
		lookback_days = 90 if lookback_days in (None, "") else int(lookback_days)
		cover_days = int(cover_days) if cover_days not in (None, "") else None
	except (TypeError, ValueError):
		raise ToolError(_("lookback_days and cover_days must be integers"))
	if not 7 <= lookback_days <= 730:
		raise ToolError(_("lookback_days must be between 7 and 730"))
	if cover_days is not None and not 1 <= cover_days <= 365:
		raise ToolError(_("cover_days must be between 1 and 365"))

	warehouses = _warehouse_filter(company, warehouse)
	levels = _reorder_levels(warehouses)
	try:
		outflows = _outflows(company, warehouses, as_of, lookback_days)
		usage_note = None
	except (ToolError, frappe.PermissionError):
		outflows, usage_note = (
			{},
			_("Stock Ledger Entry is not readable: usage and days of cover are omitted"),
		)

	candidates = {item for item, _w in levels}
	if cover_days:
		candidates |= {item for item, _w in outflows}
	bins = _bins(warehouses, candidates)

	codes = sorted({b.item_code for b in bins})
	item_filters = [["is_stock_item", "=", 1], ["disabled", "=", 0]]
	if item_group:
		item_filters.append(["item_group", "descendants of (inclusive)", item_group])
	items = {}
	for start in range(0, len(codes), 500):
		for it in query(
			"Item",
			[["name", "in", codes[start : start + 500]], *item_filters],
			["name", "item_name", "item_group", "lead_time_days", "last_purchase_rate"],
		):
			items[it.name] = it

	rows = []
	for b in bins:
		item = items.get(b.item_code)
		if not item:
			continue
		key = (b.item_code, b.warehouse)
		level = levels.get(key)
		avg = None if usage_note else round(outflows.get(key, 0) / lookback_days, 3)
		qty, reason = reorder_suggestion(
			b, flt(level.level) if level else 0, level.reorder_qty if level else 0, avg, cover_days
		)
		if not reason:
			continue
		cover = days_of_cover(b, avg)
		rate = flt(item.get("last_purchase_rate"))
		rows.append(
			{
				**b,
				"item_name": item.get("item_name"),
				"item_group": item.get("item_group"),
				"reorder_level": level.level if level else None,
				"reorder_qty": level.reorder_qty if level else None,
				"material_request_type": (level.material_request_type if level else None) or "Purchase",
				"avg_daily_out": avg,
				"days_of_cover": cover,
				"lead_time_days": item.get("lead_time_days"),
				"runs_out_within_lead_time": bool(
					cover is not None and item.get("lead_time_days") and cover < item.lead_time_days
				),
				"suggested_qty": round(qty, 3),
				"last_purchase_rate": rate or None,
				"estimated_value": round(qty * rate, 2) if rate else None,
				"reason": reason,
			}
		)
	rows.sort(
		key=lambda r: (
			flt(r["projected_qty"]) >= 0,
			r["days_of_cover"] if r["days_of_cover"] is not None else float("inf"),
			-(r["estimated_value"] or 0),
		)
	)
	by_type = {}
	for r in rows:
		t = by_type.setdefault(r["material_request_type"], {"lines": 0, "estimated_value": 0.0})
		t["lines"] += 1
		t["estimated_value"] = round(t["estimated_value"] + (r["estimated_value"] or 0), 2)
	return jsonable(
		{
			"as_of": as_of,
			"lookback_days": lookback_days,
			"cover_days": cover_days,
			"rows": rows[:limit],
			"line_count": len(rows),
			"by_reason": {
				reason: sum(1 for r in rows if r["reason"] == reason) for reason in REORDER_REASONS
			},
			"below_zero": sum(1 for r in rows if flt(r["projected_qty"]) < 0),
			"by_material_request_type": by_type,
			"items_with_reorder_levels": len({i for i, _w in levels}),
			"truncated": len(bins) >= MAX_SCANNED or len(levels) >= MAX_SCANNED,
			"note": usage_note
			or _(
				"projected_qty already counts open purchase orders and material requests. Usage is outflow "
				"per warehouse, so transfers out count as usage of the source warehouse. estimated_value "
				"uses the item's last purchase rate."
			),
		}
	)


STOCK_TOOLS = {
	"stock_reorder": {
		"func": stock_reorder,
		"requires": ["Bin", "Item", "Stock Ledger Entry"],
		"annotations": READ_ANNOTATIONS,
		"title": "Stock Reorder",
		"description": (
			"What to reorder, per item and warehouse: lines whose projected stock is below the item's "
			"reorder level (suggested qty as ERPNext's auto re-order would), negative, or, with cover_days, "
			"below that many days of average usage over lookback_days. Shows days of cover, lead time, "
			"material request type and estimated value; most urgent first."
		),
		"inputSchema": schema(
			{
				"company": {"type": "string"},
				"warehouse": {"type": "string", "description": "Warehouse, including child warehouses"},
				"item_group": {"type": "string", "description": "Item group, including sub-groups"},
				"as_of": {"type": "string", "description": "YYYY-MM-DD, default today"},
				"lookback_days": {
					"type": "integer",
					"minimum": 7,
					"maximum": 730,
					"description": "Usage window, default 90",
				},
				"cover_days": {
					"type": "integer",
					"minimum": 1,
					"maximum": 365,
					"description": "Also flag lines with fewer days of cover than this",
				},
				"limit": {
					"type": "integer",
					"minimum": 1,
					"description": "Max rows (capped by MCP Settings)",
				},
			}
		),
	},
}
