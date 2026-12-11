"""Why a stock rate is what it is: one stock transaction's rate traced through the stock ledger.

"I bought cement at 350, why does the stock entry say 374?" A purchase rate and a valuation rate are
different things: a Stock Entry (and a delivery, an issue) takes the warehouse's valuation at that moment
(moving average or FIFO batches), and a receipt's valuation adds the charges booked for valuation, landed
costs and the unit conversion. This tool reads the ledger rows of the transaction, the stock just before
it and the movements that built that stock, and returns the calculation as plain steps with the real
figures. Everything is read as the session user.
"""

import json

import frappe
from frappe import _
from frappe.utils import flt, getdate, now_datetime

from frappe_mcp.guards import ToolError, check_doctype
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import READ_ANNOTATIONS

# ledger rows explained in one answer, and movements shown behind each one
MAX_LINES = 10
MAX_HISTORY = 8
SLE_FIELDS = [
	"name",
	"item_code",
	"warehouse",
	"company",
	"posting_date",
	"posting_time",
	"posting_datetime",
	"creation",
	"voucher_type",
	"voucher_no",
	"voucher_detail_no",
	"actual_qty",
	"qty_after_transaction",
	"incoming_rate",
	"outgoing_rate",
	"valuation_rate",
	"stock_value",
	"stock_value_difference",
	"stock_queue",
	"serial_and_batch_bundle",
]
PURCHASE_ITEM = {"Purchase Receipt": "Purchase Receipt Item", "Purchase Invoice": "Purchase Invoice Item"}
VALUATION_CATEGORIES = ("Valuation", "Valuation and Total")


def _n(value, places=2):
	"""A money figure or rate as people write it: 74,800.00, 374.00, 133.3333 (extra decimals only when used)."""
	text = f"{flt(value, places):,.{places}f}"
	if places > 2:
		whole, _dot, decimals = text.partition(".")
		text = f"{whole}.{decimals.rstrip('0').ljust(2, '0')}"
	return text


def _q(value):
	"""A quantity: 100, 12.5."""
	value = flt(value, 3)
	return f"{value:,.0f}" if value == int(value) else f"{value:,.3f}".rstrip("0")


def _valuation_method(item_code):
	method = frappe.db.get_value("Item", item_code, "valuation_method")
	if method:
		return method, "Item"
	return frappe.db.get_single_value("Stock Settings", "valuation_method") or "FIFO", "Stock Settings"


def _ledger(filters, order_by, limit):
	return frappe.get_list(
		"Stock Ledger Entry",
		filters=[["is_cancelled", "=", 0], *filters],
		fields=SLE_FIELDS,
		order_by=order_by,
		limit_page_length=limit,
	)


def _before(sle):
	"""The ledger row just before `sle` for the same item and warehouse, or None (no stock before)."""
	same = [["item_code", "=", sle.item_code], ["warehouse", "=", sle.warehouse]]
	tied = _ledger(
		[*same, ["posting_datetime", "=", sle.posting_datetime], ["creation", "<", sle.creation]],
		"creation desc",
		1,
	)
	if tied:
		return tied[0]
	rows = _ledger(
		[*same, ["posting_datetime", "<", sle.posting_datetime]], "posting_datetime desc, creation desc", 1
	)
	return rows[0] if rows else None


def _history(sle):
	"""The movements that built the stock before `sle`, newest first."""
	same = [["item_code", "=", sle.item_code], ["warehouse", "=", sle.warehouse]]
	rows = _ledger(
		[*same, ["posting_datetime", "<=", sle.posting_datetime]],
		"posting_datetime desc, creation desc",
		MAX_HISTORY + 1,
	)
	rows = [
		r
		for r in rows
		if r.name != sle.name
		and not (r.posting_datetime == sle.posting_datetime and r.creation > sle.creation)
	]
	return [
		{
			"date": str(r.posting_date),
			"voucher_type": r.voucher_type,
			"voucher_no": r.voucher_no,
			"qty": flt(r.actual_qty),
			"rate": flt(r.incoming_rate if flt(r.actual_qty) > 0 else _out_rate(r), 4),
			"balance_qty": flt(r.qty_after_transaction),
			"valuation_rate_after": flt(r.valuation_rate, 4),
		}
		for r in rows[:MAX_HISTORY]
	]


def _out_rate(sle):
	qty = flt(sle.actual_qty)
	return abs(flt(sle.stock_value_difference) / qty) if qty else 0.0


def _queue(sle):
	try:
		queue = json.loads(sle.stock_queue or "[]")
	except (TypeError, ValueError):
		return []
	if not isinstance(queue, list):
		return []  # stored as "null" on some rows
	return [[flt(q[0]), flt(q[1])] for q in queue if isinstance(q, list | tuple) and len(q) >= 2]


def _fifo_slices(queue, qty):
	"""The batches an outgoing qty takes under FIFO, oldest first: [[qty, rate], ...]."""
	slices, left = [], qty
	for q, rate in queue:
		if left <= 0:
			break
		take = min(q, left)
		if take > 0:
			slices.append([take, rate])
			left -= take
	return slices


def _purchase_source(voucher_type, voucher_no, detail, sle):
	"""How a purchase line's valuation rate is built: purchase rate, valuation charges, landed cost, UOM."""
	child = PURCHASE_ITEM[voucher_type]
	row = frappe.db.get_value(
		child,
		detail,
		[
			"item_code",
			"qty",
			"uom",
			"stock_uom",
			"conversion_factor",
			"stock_qty",
			"rate",
			"net_rate",
			"base_net_rate",
			"item_tax_amount",
			"landed_cost_voucher_amount",
			"rm_supp_cost",
			"valuation_rate",
			*(["amount_difference_with_purchase_invoice"] if voucher_type == "Purchase Receipt" else []),
		],
		as_dict=True,
	)
	if not row:
		return None, []
	stock_qty = flt(row.stock_qty) or flt(row.qty) * flt(row.conversion_factor or 1)
	per = (lambda amount: flt(amount) / stock_qty) if stock_qty else (lambda amount: 0.0)
	conversion = flt(row.conversion_factor) or 1
	parts = {
		"purchase_rate": flt(row.rate, 4),
		"uom": row.uom,
		"stock_uom": row.stock_uom,
		"conversion_factor": conversion,
		"net_rate_per_stock_unit": flt(flt(row.base_net_rate) / conversion, 4),
		"valuation_charges_per_unit": flt(per(row.item_tax_amount), 4),
		"landed_cost_per_unit": flt(per(row.landed_cost_voucher_amount), 4),
		"subcontract_cost_per_unit": flt(per(row.rm_supp_cost), 4),
		"invoice_rate_difference_per_unit": flt(per(row.get("amount_difference_with_purchase_invoice")), 4),
		"valuation_rate": flt(row.valuation_rate, 4),
	}
	steps = [
		_("Purchase rate on {0} {1}: {2} per {3}.").format(voucher_type, voucher_no, _n(row.rate), row.uom),
	]
	if conversion != 1 or (row.uom and row.uom != row.stock_uom):
		steps.append(
			_("1 {0} = {1} {2}, so per {2} the net purchase rate is {3}.").format(
				row.uom, _n(conversion, 4), row.stock_uom, _n(parts["net_rate_per_stock_unit"], 4)
			)
		)
	elif abs(flt(row.base_net_rate) - flt(row.rate)) > 0.005:
		steps.append(
			_("After discounts and in company currency the net rate is {0}.").format(_n(row.base_net_rate, 4))
		)
	charges = []
	try:
		charges = frappe.get_all(
			"Purchase Taxes and Charges",
			filters={
				"parent": voucher_no,
				"parenttype": voucher_type,
				"category": ["in", VALUATION_CATEGORIES],
			},
			fields=[
				"description",
				"account_head",
				"category",
				"add_deduct_tax",
				"base_tax_amount_after_discount_amount",
			],
			order_by="idx asc",
		)
	except Exception:
		charges = []
	if parts["valuation_charges_per_unit"]:
		named = ", ".join(
			f"{c.description or c.account_head} {_n(c.base_tax_amount_after_discount_amount)} ({c.category})"
			for c in charges
		)
		steps.append(
			_("Charges booked for valuation add {0} per {1}{2}.").format(
				_n(parts["valuation_charges_per_unit"], 4), row.stock_uom, f": {named}" if named else ""
			)
		)
	if parts["landed_cost_per_unit"]:
		vouchers = _landed_cost_vouchers(voucher_type, voucher_no)
		steps.append(
			_("Landed Cost Voucher{0} add {1} per {2}{3}.").format(
				"s" if len(vouchers) > 1 else "",
				_n(parts["landed_cost_per_unit"], 4),
				row.stock_uom,
				f" ({', '.join(vouchers)})" if vouchers else "",
			)
		)
	if parts["subcontract_cost_per_unit"]:
		steps.append(
			_("Supplied raw materials add {0} per unit.").format(_n(parts["subcontract_cost_per_unit"], 4))
		)
	if parts["invoice_rate_difference_per_unit"]:
		steps.append(
			_("The Purchase Invoice was billed at a different rate; that adds {0} per unit.").format(
				_n(parts["invoice_rate_difference_per_unit"], 4)
			)
		)
	steps.append(
		_(
			"So this receipt comes into stock at {0} per {1} (its valuation rate), not at the purchase rate alone."
		).format(_n(sle.incoming_rate or row.valuation_rate, 4), row.stock_uom)
		if abs(flt(sle.incoming_rate or row.valuation_rate) - flt(row.rate)) > 0.005
		else _("It comes into stock at that same rate: {0} per {1}.").format(
			_n(row.valuation_rate, 4), row.stock_uom
		)
	)
	parts["valuation_charges"] = [
		{
			"description": c.description,
			"account": c.account_head,
			"category": c.category,
			"amount": flt(c.base_tax_amount_after_discount_amount),
		}
		for c in charges
	]
	return parts, steps


def _landed_cost_vouchers(voucher_type, voucher_no):
	try:
		return frappe.get_list(
			"Landed Cost Voucher",
			filters=[
				["docstatus", "=", 1],
				["Landed Cost Purchase Receipt", "receipt_document_type", "=", voucher_type],
				["Landed Cost Purchase Receipt", "receipt_document", "=", voucher_no],
			],
			pluck="name",
			limit_page_length=10,
		)
	except frappe.PermissionError:
		frappe.clear_last_message()
		return []


def _stock_entry_source(voucher_no, detail, sle):
	row = frappe.db.get_value(
		"Stock Entry Detail",
		detail,
		[
			"s_warehouse",
			"t_warehouse",
			"basic_rate",
			"additional_cost",
			"transfer_qty",
			"valuation_rate",
			"set_basic_rate_manually",
		],
		as_dict=True,
	)
	if not row:
		return None, []
	parts = {
		"from_warehouse": row.s_warehouse,
		"to_warehouse": row.t_warehouse,
		"basic_rate": flt(row.basic_rate, 4),
		"additional_cost_per_unit": flt(flt(row.additional_cost) / flt(row.transfer_qty), 4)
		if flt(row.transfer_qty)
		else 0.0,
		"valuation_rate": flt(row.valuation_rate, 4),
		"rate_set_by_hand": bool(row.set_basic_rate_manually),
	}
	steps = []
	if flt(sle.actual_qty) > 0 and row.s_warehouse:
		steps.append(
			_(
				"This line comes from {0}: it brings the cost it had there, {1} per unit (the basic rate)."
			).format(row.s_warehouse, _n(row.basic_rate, 4))
		)
		if parts["additional_cost_per_unit"]:
			steps.append(
				_("Additional costs on the Stock Entry add {0} per unit.").format(
					_n(parts["additional_cost_per_unit"], 4)
				)
			)
	elif flt(sle.actual_qty) > 0 and row.set_basic_rate_manually:
		steps.append(_("The rate {0} was entered by hand on the Stock Entry.").format(_n(row.basic_rate, 4)))
	return parts, steps


def _explain_line(sle, method):
	qty = flt(sle.actual_qty)
	before = _before(sle)
	b_qty = flt(before.qty_after_transaction) if before else 0.0
	b_value = flt(before.stock_value) if before else 0.0
	b_rate = flt(before.valuation_rate) if before else 0.0
	uom = frappe.db.get_value("Item", sle.item_code, "stock_uom") or ""
	line = {
		"item_code": sle.item_code,
		"item_name": frappe.db.get_value("Item", sle.item_code, "item_name"),
		"warehouse": sle.warehouse,
		"voucher_type": sle.voucher_type,
		"voucher_no": sle.voucher_no,
		"posting": f"{sle.posting_date} {sle.posting_time}",
		"qty": qty,
		"stock_uom": uom,
		"direction": "in" if qty > 0 else "out",
		"before": {"qty": b_qty, "valuation_rate": flt(b_rate, 4), "stock_value": flt(b_value, 2)},
		"after": {
			"qty": flt(sle.qty_after_transaction),
			"valuation_rate": flt(sle.valuation_rate, 4),
			"stock_value": flt(sle.stock_value, 2),
		},
	}
	steps = [
		_("Before this entry, {0} had {1} {2} of {3} worth {4}, an average of {5} each.").format(
			sle.warehouse, _q(b_qty), uom, sle.item_code, _n(b_value), _n(b_rate, 4)
		)
		if before and b_qty
		else _("Before this entry, {0} had no stock of {1}.").format(sle.warehouse, sle.item_code)
	]
	source, source_steps = None, []
	if sle.voucher_type in PURCHASE_ITEM and sle.voucher_detail_no:
		source, source_steps = _purchase_source(sle.voucher_type, sle.voucher_no, sle.voucher_detail_no, sle)
	elif sle.voucher_type == "Stock Entry" and sle.voucher_detail_no:
		source, source_steps = _stock_entry_source(sle.voucher_no, sle.voucher_detail_no, sle)

	if qty > 0:
		rate = flt(sle.incoming_rate) or (flt(sle.stock_value_difference) / qty)
		line["rate_used"] = flt(rate, 4)
		steps.extend(source_steps)
		steps.append(
			_("This entry adds {0} {1} at {2} = {3}.").format(
				_q(qty), uom, _n(rate, 4), _n(sle.stock_value_difference)
			)
		)
		if method == "Moving Average" and flt(sle.qty_after_transaction):
			steps.append(
				_("Moving average: ({0} + {1}) ÷ {2} {3} = {4} per {3}.").format(
					_n(b_value),
					_n(sle.stock_value_difference),
					_q(sle.qty_after_transaction),
					uom,
					_n(sle.valuation_rate, 4),
				)
			)
		else:
			steps.append(
				_("Now {0} {1} worth {2}: valuation rate {3} ({4}).").format(
					_q(sle.qty_after_transaction),
					uom,
					_n(sle.stock_value),
					_n(sle.valuation_rate, 4),
					method,
				)
			)
	elif qty < 0:
		rate = _out_rate(sle)
		line["rate_used"] = flt(rate, 4)
		if method == "FIFO" and before:
			slices = _fifo_slices(_queue(before), abs(qty))
			if slices:
				line["fifo_batches_used"] = [{"qty": flt(q, 3), "rate": flt(r, 4)} for q, r in slices]
				steps.append(
					_("FIFO takes the oldest stock first: {0} = {1}, {2} per {3}.").format(
						" + ".join(f"{_q(q)} x {_n(r, 4)}" for q, r in slices),
						_n(abs(flt(sle.stock_value_difference))),
						_n(rate, 4),
						uom,
					)
				)
		else:
			steps.append(
				_(
					"It takes {0} {1} out at the warehouse's average cost at that moment, {2} per {1} ({3}); a "
					"stock movement never uses a purchase rate of its own."
				).format(_q(abs(qty)), uom, _n(rate, 4), method)
			)
			history = _history(sle)
			line["movements_before"] = history
			came_in = [m for m in history if m["qty"] > 0][:4]
			if came_in:
				steps.append(
					_("That average was built by the stock that came in before: {0}.").format(
						"; ".join(
							f"+{_q(m['qty'])} at {_n(m['rate'], 4)} ({m['voucher_type']} {m['voucher_no']}, {m['date']})"
							for m in reversed(came_in)
						)
					)
				)
		if sle.voucher_type == "Stock Entry" and source and source.get("to_warehouse"):
			steps.append(
				_("The same {0} per {1} goes with the stock into {2}.").format(
					_n(rate, 4), uom, source["to_warehouse"]
				)
			)
		steps.append(
			_("Left: {0} {1} worth {2}, valuation rate {3}.").format(
				_q(sle.qty_after_transaction), uom, _n(sle.stock_value), _n(sle.valuation_rate, 4)
			)
		)
	else:
		line["rate_used"] = flt(sle.valuation_rate, 4)
		steps.append(
			_(
				"The quantity did not change; the stock was revalued to {0} (for example by a Stock Reconciliation)."
			).format(_n(sle.valuation_rate, 4))
		)
	if sle.serial_and_batch_bundle:
		steps.append(
			_("This line has serial or batch numbers; a batch valued on its own keeps its own rate.")
		)
	line["source"] = source
	line["steps"] = steps
	if "movements_before" not in line:
		line["movements_before"] = _history(sle)
	return line


def explain_stock_rate(*, voucher_type=None, voucher_no=None, item_code=None, warehouse=None, as_of=None):
	check_doctype("Stock Ledger Entry")
	if voucher_no and not voucher_type:
		raise ToolError(_("Give voucher_type with voucher_no (e.g. Stock Entry, Purchase Receipt)"))
	if not voucher_no and not item_code:
		raise ToolError(_("Give a voucher (voucher_type and voucher_no) or an item_code"))
	filters = []
	if voucher_no:
		meta = check_doctype(voucher_type)
		if not frappe.db.exists(meta.name, voucher_no):
			raise ToolError(_("{0} {1} not found").format(meta.name, voucher_no))
		if not frappe.has_permission(meta.name, "read", voucher_no):
			raise ToolError(_("No permission to read {0} {1}").format(meta.name, voucher_no))
		filters += [["voucher_type", "=", meta.name], ["voucher_no", "=", voucher_no]]
	if item_code:
		filters.append(["item_code", "=", item_code])
	if warehouse:
		filters.append(["warehouse", "=", warehouse])
	if voucher_no:
		rows = _ledger(filters, "creation asc", MAX_LINES)
	else:
		end = f"{getdate(as_of)} 23:59:59" if as_of else now_datetime()
		rows = _ledger(
			[*filters, ["posting_datetime", "<=", end]], "posting_datetime desc, creation desc", 50
		)
		latest = {}
		for r in rows:  # the latest row of each warehouse: its current valuation
			latest.setdefault(r.warehouse, r)
		rows = list(latest.values())[:MAX_LINES]
	if not rows:
		raise ToolError(
			_(
				"No stock ledger rows found for this; the document may be a draft, cancelled, or not move stock"
			)
		)
	lines = []
	for sle in rows:
		method, method_from = _valuation_method(sle.item_code)
		line = _explain_line(sle, method)
		line["valuation_method"] = method
		line["valuation_method_from"] = method_from
		lines.append(line)
	first = rows[0]
	report = (
		f"/app/query-report/Stock Ledger?company={first.company}&from_date={first.posting_date}"
		f"&to_date={first.posting_date}&item_code={first.item_code}&warehouse={first.warehouse}"
	)
	return jsonable(
		{
			"voucher_type": voucher_type,
			"voucher_no": voucher_no,
			"lines": lines,
			"rule": _(
				"A purchase rate is what the supplier charged. A valuation rate is what the stock costs the "
				"business: purchase rate plus charges booked for valuation and landed costs, per stock unit, "
				"averaged with the stock already there (Moving Average) or kept in batches (FIFO). Every stock "
				"movement (Stock Entry, delivery, issue) uses the valuation rate at that moment."
			),
			"check_in_erpnext": report,
		}
	)


VALUATION_TOOLS = {
	"explain_stock_rate": {
		"func": explain_stock_rate,
		"requires": ["Stock Ledger Entry"],
		"annotations": READ_ANNOTATIONS,
		"title": "Explain Stock Rate",
		"description": (
			"Why a stock rate or valuation is what it is, from the stock ledger with the real figures: 'I bought at "
			"350, why does the Stock Entry show 374?', 'why is the valuation rate different from the purchase "
			"rate?', 'why did the item cost change?', 'where does this rate come from?'. Give a voucher "
			"(voucher_type and voucher_no: Stock Entry, Purchase Receipt, Purchase Invoice, Delivery Note, Stock "
			"Reconciliation...) or an item_code (and warehouse) for its current valuation. Returns per ledger line "
			"the stock before, what the entry added or took out, the valuation method, the purchase side (rate, "
			"UOM conversion, charges booked for valuation, landed cost vouchers, invoice rate difference), the FIFO "
			"batches used, the movements that built the stock before, and plain steps with the numbers. Answer "
			"with those steps as a short calculation the user can follow, in their language, and give the "
			"check_in_erpnext link (Stock Ledger report). Use it for any question about a stock rate or "
			"valuation that differs from what the user expected; do not explain from general knowledge alone."
		),
		"inputSchema": schema(
			{
				"voucher_type": {
					"type": "string",
					"description": "Stock Entry, Purchase Receipt, Purchase Invoice, Delivery Note...",
				},
				"voucher_no": {"type": "string", "description": "The document's ID, e.g. MAT-STE-2026-00012"},
				"item_code": {
					"type": "string",
					"description": "Only this item (or, without a voucher, its current valuation)",
				},
				"warehouse": {"type": "string", "description": "Only this warehouse"},
				"as_of": {"type": "string", "description": "Without a voucher: YYYY-MM-DD, default now"},
			}
		),
	},
}
