"""Why the tax on a document is what it is, traced through its own tax rows.

explain_tax: "why is GST 18% here?", "why IGST and not CGST + SGST?", "why is this item not taxed?", "why
does the tax not match my calculation?". Every tax row of a Sales or Purchase document is computed from
its charge type (on the net total, on a previous row, a fixed amount, per quantity) and rate, item by
item: an Item Tax Template on an item changes the rate for that item only, a price that includes the tax
is split back to the net amount first, and a discount reduces the amount the tax is computed on. With
India Compliance installed the place of supply decides between CGST + SGST (same state as the company's
GSTIN) and IGST (another state, SEZ, export).

Everything is read as the session user.
"""

import json

import frappe
from frappe import _
from frappe.utils import flt

from frappe_mcp.guards import ToolError, check_doctype
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.valuation_tools import _n, _q
from frappe_mcp.write_tools import READ_ANNOTATIONS

SALES = ("Quotation", "Sales Order", "Delivery Note", "Sales Invoice", "POS Invoice")
PURCHASE = ("Supplier Quotation", "Purchase Order", "Purchase Receipt", "Purchase Invoice")
VOUCHER_TYPES = SALES + PURCHASE
PARTY = {
	"Quotation": "party_name",
	"Sales Order": "customer",
	"Delivery Note": "customer",
	"Sales Invoice": "customer",
	"POS Invoice": "customer",
	"Supplier Quotation": "supplier",
	"Purchase Order": "supplier",
	"Purchase Receipt": "supplier",
	"Purchase Invoice": "supplier",
}
MAX_ITEMS = 50
# a row and the sum of its items closer than this agree
TOLERANCE = 0.05


def _item_rates(doc):
	"""{(tax row name, item row name or item code): (rate, amount)} as ERPNext stored the item-wise split.

	v16 keeps it in the item_wise_tax_details table (by row names); v15 as JSON on each tax row (by item code).
	"""
	split = {}
	if doc.meta.get_field("item_wise_tax_details"):
		for row in doc.get("item_wise_tax_details") or []:
			split[(row.tax_row, row.item_row)] = (flt(row.rate), flt(row.amount))
		return split, "row"
	for tax in doc.get("taxes") or []:
		try:
			detail = json.loads(tax.get("item_wise_tax_detail") or "{}")
		except (TypeError, ValueError):
			continue
		for key, value in (detail or {}).items():
			if isinstance(value, list | tuple):
				split[(tax.name, key)] = (flt(value[0]), flt(value[1]) if len(value) > 1 else 0.0)
			else:
				split[(tax.name, key)] = (flt(value), 0.0)
	return split, "code"


def _how(tax, rows_by_idx, net_total, currency):
	rate = flt(tax.rate)
	if tax.charge_type == "On Net Total":
		return _("{0}% of the net total {1} {2}").format(_q(rate), currency, _n(net_total))
	if tax.charge_type in ("On Previous Row Amount", "On Previous Row Total"):
		prev = rows_by_idx.get(int(flt(tax.row_id)))
		if prev:
			base = prev.tax_amount if tax.charge_type == "On Previous Row Amount" else prev.total
			what = (
				_("the tax of row {0}")
				if tax.charge_type == "On Previous Row Amount"
				else _("the total after row {0}")
			)
			return _("{0}% of {1} ({2})").format(_q(rate), what.format(prev.idx), _n(base))
		return _("{0}% of row {1}").format(_q(rate), tax.row_id)
	if tax.charge_type == "On Item Quantity":
		return _("{0} per unit of quantity").format(_n(rate))
	return _("a fixed amount")


def _gst_accounts(company):
	"""{account: (tax type, account type)} from GST Settings."""
	if not frappe.db.exists("DocType", "GST Account"):
		return {}
	rows = frappe.get_all(
		"GST Account",
		filters={"parenttype": "GST Settings", "company": company},
		fields=["account_type", "cgst_account", "sgst_account", "igst_account", "cess_account"],
	)
	accounts = {}
	for r in rows:
		for kind in ("cgst", "sgst", "igst", "cess"):
			if r.get(f"{kind}_account"):
				accounts[r.get(f"{kind}_account")] = (kind, r.account_type)
	return accounts


def _inter_state(doc):
	try:
		from india_compliance.gst_india.overrides.transaction import is_inter_state_supply

		return bool(is_inter_state_supply(doc))
	except Exception:
		if doc.get("gst_category") == "SEZ":
			return True
		gstin = doc.get("company_gstin") if doc.doctype in SALES else doc.get("supplier_gstin")
		if not doc.get("place_of_supply") or not gstin:
			return None
		return doc.place_of_supply[:2] != gstin[:2]


def _gst(doc, taxes, notes, causes):
	"""India: which GST the document should carry and what it carries."""
	accounts = _gst_accounts(doc.company)
	used = {}
	for t in taxes:
		kind = accounts.get(t.account_head, (None, None))[0]
		if kind:
			used.setdefault(kind, []).append(t.idx)
	inter = _inter_state(doc)
	party_gstin = doc.get("billing_address_gstin") if doc.doctype in SALES else doc.get("supplier_gstin")
	info = {
		"company_gstin": doc.get("company_gstin"),
		"party_gstin": party_gstin,
		"gst_category": doc.get("gst_category"),
		"place_of_supply": doc.get("place_of_supply"),
		"inter_state": inter,
		"reverse_charge": bool(doc.get("is_reverse_charge")),
		"export_with_gst": bool(doc.get("is_export_with_gst"))
		if doc.meta.get_field("is_export_with_gst")
		else None,
		"gst_rows": used,
	}
	source = doc.get("company_gstin") if doc.doctype in SALES else doc.get("supplier_gstin")
	if doc.get("place_of_supply") and source and inter is not None:
		notes.append(
			_("Place of supply {0}, {1} GSTIN state {2}: {3}, so the GST is {4}.").format(
				doc.place_of_supply,
				_("company") if doc.doctype in SALES else _("supplier"),
				source[:2],
				_("another state") if inter else _("the same state"),
				_("IGST") if inter else _("CGST + SGST"),
			)
		)
	if doc.get("gst_category") == "SEZ" or (inter and doc.get("gst_category") == "Overseas"):
		notes.append(
			_(
				"GST category {0}: the supply is treated as inter-state (IGST), or without GST under a LUT."
			).format(doc.gst_category)
		)
	if inter is True and ("cgst" in used or "sgst" in used):
		causes.append(
			{
				"cause": "cgst_sgst_on_inter_state",
				"detail": _(
					"The supply is to another state ({0}) but rows {1} are CGST / SGST. The tax template is the "
					"in-state one: pick the out-of-state template (Tax Category for out-of-state), or correct the "
					"party's address state, which sets the place of supply."
				).format(
					doc.place_of_supply,
					", ".join(str(i) for i in used.get("cgst", []) + used.get("sgst", [])),
				),
			}
		)
	if inter is False and "igst" in used:
		causes.append(
			{
				"cause": "igst_on_intra_state",
				"detail": _(
					"The supply is within the same state ({0}) but row(s) {1} are IGST. Pick the in-state template "
					"(CGST + SGST), or correct the party's address state if the place of supply is wrong."
				).format(doc.place_of_supply, ", ".join(str(i) for i in used["igst"])),
			}
		)
	if doc.get("is_reverse_charge"):
		causes.append(
			{
				"cause": "reverse_charge",
				"detail": _(
					"Reverse charge is on: the buyer pays this GST to the government, so it is not part of what is "
					"paid to the supplier."
				),
			}
		)
	# exports / SEZ under a LUT and purchases from unregistered suppliers carry no GST
	no_gst_expected = doc.get("gst_category") in ("SEZ", "Overseas") or (
		doc.doctype in PURCHASE and doc.get("gst_category") == "Unregistered"
	)
	if not taxes and not no_gst_expected:
		causes.append(
			{
				"cause": "no_gst",
				"detail": _(
					"No GST row: no Sales/Purchase Taxes and Charges Template was applied. Check the Tax Category "
					"of the party and address, and the item's Item Tax Template / HSN."
				),
			}
		)
	return info


def explain_tax(*, voucher_type, voucher_no):
	if voucher_type not in VOUCHER_TYPES:
		raise ToolError(_("voucher_type must be one of: {0}").format(", ".join(VOUCHER_TYPES)))
	check_doctype(voucher_type)
	if not frappe.db.exists(voucher_type, voucher_no):
		raise ToolError(_("{0} {1} not found").format(voucher_type, voucher_no))
	if not frappe.has_permission(voucher_type, "read", voucher_no):
		raise ToolError(_("No permission to read {0} {1}").format(voucher_type, voucher_no))
	doc = frappe.get_doc(voucher_type, voucher_no)
	currency = doc.get("currency")
	company_currency = frappe.get_cached_value("Company", doc.company, "default_currency")
	conversion = flt(doc.get("conversion_rate")) or 1.0
	taxes = list(doc.get("taxes") or [])
	rows_by_idx = {t.idx: t for t in taxes}
	split, keyed = _item_rates(doc)
	net_total = flt(doc.get("net_total"))

	items = list(doc.get("items") or [])
	key_of = (lambda i: i.name) if keyed == "row" else (lambda i: i.item_code or i.item_name)
	item_net, item_template, item_code = {}, {}, {}
	for i in items:
		k = key_of(i)
		item_net[k] = item_net.get(k, 0.0) + flt(i.net_amount)
		item_template.setdefault(k, i.get("item_tax_template"))
		item_code.setdefault(k, i.item_code or i.item_name)

	steps, notes, causes = [], [], []
	steps.append(
		_("{0} {1}: items {2} {3}, net total before tax {2} {4}.").format(
			voucher_type, voucher_no, currency, _n(doc.get("total")), _n(net_total)
		)
	)
	if flt(doc.get("discount_amount")):
		steps.append(
			_("Additional discount {0} {1} on the {2}.").format(
				currency, _n(doc.discount_amount), doc.get("apply_discount_on") or _("Grand Total")
			)
		)

	rows, own_rate, included, included_rate = [], {}, [], {}
	for t in taxes:
		row_items, item_sum, groups = [], 0.0, {}
		for k in item_net:
			if (t.name, k) not in split:
				continue
			rate, amount = split[(t.name, k)]
			item_sum += amount
			row_items.append({"item_code": item_code[k], "rate": rate, "tax": round(amount, 2)})
			g = groups.setdefault((rate, item_template[k]), {"net": 0.0, "count": 0})
			g["net"] += item_net[k]
			g["count"] += 1
			if t.charge_type == "On Net Total" and abs(rate - flt(t.rate)) > 1e-6:
				own = own_rate.setdefault(item_template[k] or "", {"items": set(), "rates": {}})
				own["items"].add(item_code[k])
				own["rates"][t.description or t.account_head] = rate
			if t.get("included_in_print_rate"):
				included_rate[k] = included_rate.get(k, 0.0) + rate
		if t.get("included_in_print_rate"):
			included.append(t.idx)
		after_discount = flt(t.get("tax_amount_after_discount_amount"))
		how = _how(t, rows_by_idx, net_total, currency)
		if (
			t.charge_type == "On Net Total"
			and groups
			and any(abs(r - flt(t.rate)) > 1e-6 for r, _t in groups)
		):
			how = "; ".join(
				_("{0}% on {1} {2}").format(_q(rate), currency, _n(g["net"]))
				+ (f" ({template})" if template else "")
				for (rate, template), g in sorted(groups.items(), key=lambda x: -x[0][0])
			)
		row = {
			"row": t.idx,
			"description": t.description,
			"account": t.account_head,
			"charge_type": t.charge_type,
			"rate": flt(t.rate),
			"row_id": t.get("row_id"),
			"tax_amount": flt(t.tax_amount),
			"tax_amount_after_discount": after_discount,
			"total_after_row": flt(t.total),
			"included_in_price": bool(t.get("included_in_print_rate")),
			"how": how,
			"items": row_items[:MAX_ITEMS],
		}
		if t.get("category"):
			row["category"] = t.category
			row["add_deduct"] = t.get("add_deduct_tax")
		rows.append(row)

		line = _("Row {0} {1}: {2} = {3} {4}").format(
			t.idx, t.description or t.account_head, how, currency, _n(after_discount or t.tax_amount)
		)
		if abs(after_discount - flt(t.tax_amount)) > 0.005 and after_discount:
			line += _(" ({0} before the discount)").format(_n(t.tax_amount))
		if t.get("included_in_print_rate"):
			line += _("; the item prices already include it")
		if t.get("category") == "Valuation":
			line += _("; Valuation only, not part of the invoice total")
		elif t.get("add_deduct_tax") == "Deduct":
			line += _("; deducted")
		steps.append(line + ".")

		base_amount = flt(t.get("base_tax_amount_after_discount_amount")) or flt(t.get("base_tax_amount"))
		if (
			row_items
			and t.charge_type == "On Net Total"
			and abs(round(item_sum, 2) - base_amount) > max(TOLERANCE, 0.01 * len(row_items))
		):
			causes.append(
				{
					"cause": "row_differs_from_items",
					"detail": _(
						"Row {0} shows {1} {2} but its items add up to {1} {3}: the row was edited by hand or rounded "
						"(Accounts Settings > Round Tax Amount Row-wise)."
					).format(t.idx, company_currency, _n(base_amount), _n(item_sum)),
				}
			)

	if own_rate:
		causes.append(
			{
				"cause": "item_tax_template",
				"detail": _(
					"The rate comes from each item's Item Tax Template, not from the tax row: {0}."
				).format(
					"; ".join(
						_("{0} ({1} items): {2}").format(
							template or _("no template"),
							len(g["items"]),
							", ".join(f"{name} {_q(rate)}%" for name, rate in g["rates"].items()),
						)
						for template, g in own_rate.items()
					)
				),
				"templates": [
					{
						"item_tax_template": template or None,
						"items": sorted(g["items"])[:MAX_ITEMS],
						"rates": g["rates"],
					}
					for template, g in own_rate.items()
				],
			}
		)
	if included:
		combined = {round(r, 6) for r in included_rate.values()}
		detail = _(
			"Row(s) {0} are included in the item price: the price is split as price / (1 + tax rate), so the net "
			"amount is lower than the price typed and the tax comes out of it."
		).format(", ".join(str(i) for i in included))
		if len(combined) == 1 and not flt(doc.get("discount_amount")):
			rate = combined.pop()
			detail += " " + _("Here: {0} / (1 + {1}%) = {2}.").format(
				_n(doc.get("total")), _q(rate), _n(flt(doc.get("total")) / (1 + rate / 100))
			)
		causes.append({"cause": "price_includes_tax", "detail": detail})

	untaxed = []
	if taxes:
		taxed = {k[1] for k, v in split.items() if flt(v[0])}
		for k in item_net:
			if k not in taxed:
				untaxed.append({"item_code": item_code[k], "item_tax_template": item_template[k]})
		if untaxed and split:
			causes.append(
				{
					"cause": "item_not_taxed",
					"detail": _(
						"No tax on: {0}. Their Item Tax Template sets 0% (exempt, nil or zero-rated)."
					).format(
						", ".join(
							u["item_code"]
							+ (f" ({u['item_tax_template']})" if u["item_tax_template"] else "")
							for u in untaxed[:MAX_ITEMS]
						)
					),
					"items": untaxed[:MAX_ITEMS],
				}
			)

	steps.append(
		_("Taxes {0} {1}; grand total {0} {2}.").format(
			currency, _n(doc.get("total_taxes_and_charges")), _n(doc.get("grand_total"))
		)
	)
	if flt(doc.get("rounding_adjustment")):
		steps.append(
			_("Rounded to {0} {1} (rounding {2}).").format(
				currency, _n(doc.get("rounded_total")), _n(doc.rounding_adjustment)
			)
		)

	gst = None
	if doc.meta.get_field("place_of_supply"):
		gst = _gst(doc, taxes, notes, causes)
	elif not taxes:
		causes.append(
			{
				"cause": "no_taxes",
				"detail": _(
					"No tax row: no Taxes and Charges Template was applied. ERPNext picks it from the Tax Rule or the "
					"Tax Category of the party / address, or the default template; set one and the taxes fill in."
				),
			}
		)

	party_field = PARTY[voucher_type]
	return jsonable(
		{
			"voucher_type": voucher_type,
			"voucher_no": voucher_no,
			"party": doc.get(party_field),
			"currency": currency,
			"company_currency": company_currency,
			"conversion_rate": conversion,
			"taxes_and_charges_template": doc.get("taxes_and_charges"),
			"tax_category": doc.get("tax_category"),
			"total": flt(doc.get("total")),
			"net_total": net_total,
			"discount": {
				"amount": flt(doc.get("discount_amount")),
				"percentage": flt(doc.get("additional_discount_percentage")),
				"apply_on": doc.get("apply_discount_on"),
			},
			"total_taxes": flt(doc.get("total_taxes_and_charges")),
			"grand_total": flt(doc.get("grand_total")),
			"rounded_total": flt(doc.get("rounded_total")),
			"rounding_adjustment": flt(doc.get("rounding_adjustment")),
			"tax_rows": rows,
			"item_split_currency": company_currency,
			"gst": gst,
			"steps": steps,
			"notes": notes,
			"causes": causes,
			"check_in_erpnext": {
				"document": f"/app/{frappe.scrub(voucher_type).replace('_', '-')}/{voucher_no}",
				"template": (
					f"/app/{'sales' if voucher_type in SALES else 'purchase'}-taxes-and-charges-template/"
					f"{doc.get('taxes_and_charges')}"
					if doc.get("taxes_and_charges")
					else None
				),
			},
			"rule": _(
				"Each tax row is computed item by item from its charge type and rate: on the net total (after "
				"discounts), on a previous row, a fixed amount or per quantity. An Item Tax Template on an item "
				"replaces the row's rate for that item. A tax included in the price is taken out of the price first."
			),
		}
	)


TAX_TOOLS = {
	"explain_tax": {
		"func": explain_tax,
		"requires": ["Sales Taxes and Charges"],
		"annotations": READ_ANNOTATIONS,
		"title": "Explain Tax",
		"description": (
			'Why the tax on a sales or purchase document is what it is ("why 18%?", "why IGST and not CGST + SGST?", '
			'"why is this item not taxed?", "why does the tax not match my calculation?", VAT, GST): every tax row '
			"with its charge type, rate, the amount it is computed on and the result, the item-wise split, items "
			"with their own Item Tax Template rate, a price that includes the tax, the discount and rounding; with "
			"India Compliance the place of supply vs the company GSTIN state (CGST + SGST or IGST), SEZ / export, "
			"reverse charge, and a template that does not match. Answer with the steps as a short calculation in "
			"the user's language, the causes, and the check_in_erpnext link."
		),
		"inputSchema": schema(
			{
				"voucher_type": {"type": "string", "enum": list(VOUCHER_TYPES)},
				"voucher_no": {"type": "string", "description": "The document ID, e.g. ACC-SINV-2026-00042"},
			},
			required=["voucher_type", "voucher_no"],
		),
	},
}
