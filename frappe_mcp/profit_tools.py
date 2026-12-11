"""Why the Gross Profit of a Sales Invoice is what it is, with ERPNext's own figures.

explain_gross_profit: "why does this invoice show a loss?", "why is gross profit 100%?", "where does the buying
amount come from?". The figures come from ERPNext's Gross Profit report run for the one invoice; for every item
this tool says where its buying amount came from, as the report decides it:
- a stock item delivered by this invoice (Update Stock) or by a Delivery Note: the value that left the
  warehouse in the stock ledger (the warehouse's valuation, not the purchase rate);
- a stock item delivered later by a Delivery Note made from the invoice: that note's value;
- through a Sales Order: the average incoming rate of its Delivery Notes;
- otherwise: the average valuation rate of the item on the invoice date;
- a non-stock item (service) with a cost center or project: the last Purchase Invoice rate for the same cost
  center / project, else 0 (100% profit);
- a product bundle: the sum of its packed items.
Then the causes: sold below cost, a zero cost, a stock repost not finished, a return.
"""

import frappe
from frappe import _
from frappe.utils import flt

from frappe_mcp.guards import ToolError, check_doctype
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.valuation_tools import _n, _q
from frappe_mcp.write_tools import READ_ANNOTATIONS

OPEN_REPOSTS = ("Queued", "In Progress", "Failed")
MAX_ITEMS = 50


def _url(path, **query):
	from urllib.parse import urlencode

	query = {k: v for k, v in query.items() if v not in (None, "")}
	return f"{path}?{urlencode(query)}" if query else path


def _source(gp, row, is_stock):
	"""(source code, words) for where the report took this row's buying amount from."""
	bundles = (getattr(gp, "product_bundles", None) or {}).get("Sales Invoice", {}).get(row.parent, {})
	if bundles and bundles.get(row.item_code):
		return "product_bundle", _("the packed items of the product bundle")
	if not is_stock and (row.project or row.cost_center):
		where = (row.project and _("project {0}").format(row.project)) or _("cost center {0}").format(
			row.cost_center
		)
		return "last_purchase_rate", _("the last Purchase Invoice rate of this item for {0}").format(where)
	if row.update_stock and row.is_return:
		return "stock_ledger", _("the value that came back into {0} with this return (stock ledger)").format(
			row.warehouse
		)
	if row.update_stock:
		return "stock_ledger", _("the value that left {0} with this invoice (stock ledger)").format(
			row.warehouse
		)
	if row.dn_detail:
		return "stock_ledger", _("the value that left {0} with Delivery Note {1} (stock ledger)").format(
			row.warehouse, row.delivery_note
		)
	if row.item_row and (getattr(gp, "delivery_notes", None) or {}).get(row.item_row):
		return "delivery_note", _("the value of the Delivery Note made from this invoice")
	if row.sales_order and row.so_detail:
		return "sales_order", _("the average incoming rate of the Delivery Notes of Sales Order {0}").format(
			row.sales_order
		)
	return "average_valuation", _("the average valuation rate of the item on {0}").format(row.posting_date)


def _open_reposts(company, items, date):
	if not frappe.db.exists("DocType", "Repost Item Valuation"):
		return []
	return frappe.get_all(
		"Repost Item Valuation",
		filters={
			"company": company,
			"status": ["in", OPEN_REPOSTS],
			"docstatus": 1,
			"item_code": ["in", list(items)],
			"posting_date": ["<=", date],
		},
		fields=["name", "status", "posting_date", "item_code"],
		limit=10,
	) + frappe.get_all(
		"Repost Item Valuation",
		filters={
			"company": company,
			"status": ["in", OPEN_REPOSTS],
			"docstatus": 1,
			"based_on": "Transaction",
			"posting_date": ["<=", date],
		},
		fields=["name", "status", "posting_date", "voucher_type", "voucher_no"],
		limit=10,
	)


def explain_gross_profit(*, sales_invoice):
	check_doctype("Sales Invoice")
	if not frappe.db.exists("Sales Invoice", sales_invoice):
		raise ToolError(_("Sales Invoice {0} not found").format(sales_invoice))
	if not frappe.has_permission("Sales Invoice", "read", sales_invoice):
		raise ToolError(_("No permission to read Sales Invoice {0}").format(sales_invoice))
	if not frappe.get_cached_doc("Report", "Gross Profit").is_permitted():
		raise ToolError(_("Your role cannot run the Gross Profit report"))
	inv = frappe.db.get_value(
		"Sales Invoice",
		sales_invoice,
		["docstatus", "company", "posting_date", "customer", "is_return", "return_against", "update_stock"],
		as_dict=True,
	)
	if inv.docstatus != 1:
		raise ToolError(
			_("Sales Invoice {0} is not submitted: it has no gross profit yet").format(sales_invoice)
		)

	from erpnext.accounts.report.gross_profit.gross_profit import GrossProfitGenerator

	currency = frappe.get_cached_value("Company", inv.company, "default_currency")
	filters = frappe._dict(
		company=inv.company,
		from_date=inv.posting_date,
		to_date=inv.posting_date,
		sales_invoice=sales_invoice,
		group_by="Invoice",
		currency=currency,
		include_returned_invoices=1 if inv.is_return else 0,
	)
	gp = GrossProfitGenerator(filters)
	rows = [r for r in gp.si_list if flt(r.get("indent")) == 1 and r.get("parent_invoice") == sales_invoice]
	head = next(
		(r for r in gp.si_list if flt(r.get("indent")) == 0 and r.get("invoice_or_item") == sales_invoice),
		None,
	)
	if not rows:
		rows = [r for r in gp.si_list if r.get("parent") == sales_invoice and r.get("item_code")]

	codes = {r.item_code for r in rows if r.item_code}
	stock_items = (
		set(frappe.get_all("Item", filters={"name": ["in", list(codes)], "is_stock_item": 1}, pluck="name"))
		if codes
		else set()
	)

	items, steps, causes = [], [], []
	loss, zero = [], []
	for r in rows[:MAX_ITEMS]:
		is_stock = r.item_code in stock_items
		code, words = _source(gp, r, is_stock)
		selling, buying = flt(r.base_amount), flt(r.buying_amount)
		profit = round(selling - buying, 2)
		item = {
			"item_code": r.item_code,
			"item_name": r.item_name,
			"warehouse": r.warehouse,
			"qty": flt(r.qty),
			"selling_rate": flt(r.base_rate),
			"selling_amount": round(selling, 2),
			"buying_rate": round(flt(r.buying_rate), 2),
			"buying_amount": round(buying, 2),
			"gross_profit": profit,
			"gross_profit_percent": round(flt(r.gross_profit_percent), 2),
			"cost_source": code,
			"cost_from": words,
			"is_stock_item": is_stock,
		}
		if code == "stock_ledger" and is_stock:
			item["trace_cost_with"] = {
				"tool": "explain_stock_rate",
				"voucher_type": "Delivery Note" if r.dn_detail and not r.update_stock else "Sales Invoice",
				"voucher_no": r.delivery_note if r.dn_detail and not r.update_stock else sales_invoice,
				"item_code": r.item_code,
				"warehouse": r.warehouse,
			}
		items.append(item)
		steps.append(
			_("{0}: sold {1} x {2} = {3}; cost {1} x {4} = {5}, from {6}; profit {7} ({8}%).").format(
				r.item_code,
				_q(r.qty),
				_n(r.base_rate),
				_n(selling),
				_n(r.buying_rate),
				_n(buying),
				words,
				_n(profit),
				_n(r.gross_profit_percent),
			)
		)
		if abs(buying) < 0.005 and abs(selling) > 0.005:
			zero.append(item)
		elif profit < -0.005 and not inv.is_return:
			loss.append(item)

	total_selling = round(sum(i["selling_amount"] for i in items), 2)
	total_buying = round(sum(i["buying_amount"] for i in items), 2)
	if head:
		total_selling, total_buying = round(flt(head.base_amount), 2), round(flt(head.buying_amount), 2)
	total_profit = round(total_selling - total_buying, 2)
	steps.append(
		_("Invoice: sold {0} {1}, cost {0} {2}, gross profit {0} {3} ({4}%).").format(
			currency,
			_n(total_selling),
			_n(total_buying),
			_n(total_profit),
			_n(total_profit / total_selling * 100 if total_selling else 0),
		)
	)

	if loss:
		causes.append(
			{
				"cause": "sold_below_cost",
				"detail": _(
					"Sold below what the stock cost the business: {0}. The cost is the warehouse's valuation when "
					"the goods went out, not the last purchase rate; trace it with explain_stock_rate."
				).format(
					"; ".join(
						f"{i['item_code']} sold at {_n(i['selling_rate'])}, cost {_n(i['buying_rate'])}"
						for i in loss
					)
				),
				"items": [i["item_code"] for i in loss],
			}
		)
	unbought = sorted({i["item_code"] for i in zero if i["cost_source"] == "last_purchase_rate"})
	no_center = sorted(
		{i["item_code"] for i in zero if not i["is_stock_item"] and i["cost_source"] != "last_purchase_rate"}
	)
	no_value = sorted({i["item_code"] for i in zero if i["is_stock_item"]})
	if unbought:
		causes.append(
			{
				"cause": "zero_cost",
				"detail": _(
					"Not stock items, so their cost is the last Purchase Invoice rate for the same cost center / "
					"project, and none was found: cost 0, profit 100%: {0}. Book their purchases under that cost "
					"center (or project) for a cost to show."
				).format(", ".join(unbought)),
				"items": unbought,
			}
		)
	if no_center:
		causes.append(
			{
				"cause": "zero_cost",
				"detail": _(
					"Not stock items and no cost center or project, so they carry no cost: {0}."
				).format(", ".join(no_center)),
				"items": no_center,
			}
		)
	if no_value:
		causes.append(
			{
				"cause": "zero_cost",
				"detail": _(
					"Went out at 0 cost: the warehouse had no value for them at that time (stock received later, a "
					"zero valuation rate, or a repost that has not run): {0}."
				).format(", ".join(no_value)),
				"items": no_value,
			}
		)

	reposts = _open_reposts(inv.company, codes, inv.posting_date) if codes else []
	if reposts:
		causes.append(
			{
				"cause": "repost_pending",
				"detail": _(
					"{0} stock repost(s) dated on or before this invoice are not finished ({1}): until they run, "
					"the cost of these items can still change."
				).format(len(reposts), ", ".join(f"{r.name} {r.status}" for r in reposts[:5])),
			}
		)
	if inv.is_return:
		causes.append(
			{
				"cause": "return",
				"detail": _(
					"This is a return (credit note){0}: the report subtracts it from the original invoice's line; a "
					'return without an original invoice shows only with "Include Returned Invoices (Stand-alone)".'
				).format(_(" against {0}").format(inv.return_against) if inv.return_against else ""),
			}
		)

	return jsonable(
		{
			"sales_invoice": sales_invoice,
			"customer": inv.customer,
			"posting_date": str(inv.posting_date),
			"currency": currency,
			"selling_amount": total_selling,
			"buying_amount": total_buying,
			"gross_profit": total_profit,
			"items": items,
			"steps": steps,
			"causes": causes,
			"check_in_erpnext": {
				"gross_profit": _url(
					"/app/query-report/Gross Profit",
					company=inv.company,
					from_date=str(inv.posting_date),
					to_date=str(inv.posting_date),
					sales_invoice=sales_invoice,
					group_by="Invoice",
				),
				"stock_ledger": _url(
					"/app/query-report/Stock Ledger",
					company=inv.company,
					from_date=str(inv.posting_date),
					to_date=str(inv.posting_date),
					voucher_no=sales_invoice,
				),
			},
			"rule": _(
				"Gross profit is the selling amount (net, in company currency) minus the buying amount, item by "
				"item, on the invoice date. The buying amount of a stock item is what the stock cost the business "
				"when it went out (the warehouse valuation), not the purchase rate; a service's is its last "
				"purchase rate for the same cost center or project. It differs from Profit and Loss, which books "
				"the cost of goods on the Delivery Note date from the General Ledger."
			),
		}
	)


PROFIT_TOOLS = {
	"explain_gross_profit": {
		"func": explain_gross_profit,
		"requires": ["Sales Invoice"],
		"annotations": READ_ANNOTATIONS,
		"title": "Explain Gross Profit",
		"description": (
			'Why a Sales Invoice shows this gross profit ("why a loss?", "why 100% profit?", "where does the buying '
			'amount / cost come from?", "why does Gross Profit not match Profit and Loss?"), with the Gross Profit '
			"report's own figures: per item the selling amount, the buying amount and where it came from (the "
			"stock ledger value that left the warehouse, the Delivery Note, the average valuation rate, a service's "
			"last purchase rate for the same cost center, a product bundle), the profit and %; then the causes: "
			"sold below cost, zero cost, a stock repost not finished, a return; trace_cost_with names the stock "
			"movement behind a stock item's cost. Answer with the steps in the user's language, the causes "
			"and the check_in_erpnext link."
		),
		"inputSchema": schema(
			{"sales_invoice": {"type": "string", "description": "The Sales Invoice ID"}},
			required=["sales_invoice"],
		),
	},
}
