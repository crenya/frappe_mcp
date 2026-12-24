"""Master data from documents: find what a bill or order refers to, and set up what is missing properly.

`match_masters` checks a document's party and every line against existing records in one call.
`master_setup_options` gives what this site needs to create an Item, Supplier or Customer correctly
(mandatory fields, groups, naming, the expense accounts and asset categories to choose from, tax
rules of the company's country), so the assistant asks the right questions instead of letting
defaults decide. Nothing here creates anything: creation goes through create_document, with the
user's approval and MCP Settings' write rules.
"""

import frappe
from frappe import _

from frappe_mcp.guards import ToolError, is_blocked
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import READ_ANNOTATIONS

MAX_LINES = 60
MAX_CANDIDATES = 5
MAX_OPTIONS = 80
MAX_ACCOUNTS = 400

# How to tell what a purchased line is. The assistant decides; the user confirms.
ITEM_KINDS = """Decide each new item's kind from the description, the supplier's trade and the amount, and show your reason:
- stock: physical goods you keep, sell, or use up in production (raw materials, trading goods, spares kept in a store). is_stock_item 1; needs a default warehouse.
- service / expense: anything not kept in stock: labour, repairs, rent, utilities, software subscriptions, freight, professional fees, consumables charged straight to expense. is_stock_item 0; ASK the user which expense account it books to (offer the choices from master_setup_options) and set it in item_defaults for the company. Do not rely on the company default expense account.
- fixed asset: equipment, vehicles, furniture, computers, machinery used for more than a year and above the company's capitalisation limit. is_fixed_asset 1, is_stock_item 0, asset_category (ask which, from the choices). An asset purchase creates an Asset on submit when the category is set.
When it is not clear (a laptop for resale or for use? a spare kept in store or fitted now?), ask. Confirm the kind and account of every new item with the user before creating it."""

# Tax registration and item rules per company country. The company's own tax templates decide rates.
COUNTRY_RULES = {
	"India": """India (GST):
- Parties: GSTIN (15 characters; first 2 are the state code) in gstin, and gst_category (Registered Regular, Registered Composition, Unregistered, SEZ, Overseas, Deemed Export, UIN Holders, Tax Deductor, Tax Collector, Input Service Distributor). Unregistered parties have no GSTIN. Add the billing Address with state, since place of supply comes from it.
- Items: HSN code for goods, SAC for services, in gst_hsn_code; India Compliance checks its length. Rates come from Item Tax Templates or the tax template on the invoice: use the site's templates, never assume a rate.
- Intra-state supply is CGST + SGST, inter-state IGST, imports IGST; the template and place of supply decide this, not the item.""",
	"Saudi Arabia": """Saudi Arabia (VAT 15%, ZATCA):
- Parties: VAT registration number (15 digits, begins and ends with 3) in tax_id for registered businesses. B2B tax invoices need the buyer's VAT number and full national address (building number, street, district, city, 5-digit postal code); the ZATCA compliance app may add Arabic name and address fields: fill them when present.
- Items: standard rated 15%, zero rated or exempt by Item Tax Template. Use the site's templates.""",
	"United Arab Emirates": """UAE (VAT 5%):
- Parties: TRN (15 digits) in tax_id for VAT-registered suppliers and customers; emirate on the address.
- Imports and some services are reverse charge: use the site's reverse-charge template when the supplier is outside the UAE.""",
	"Oman": """Oman (VAT 5%): VATIN of registered parties in tax_id; standard 5%, zero rated or exempt by Item Tax Template.""",
	"Bahrain": """Bahrain (VAT 10%): VAT account number of registered parties in tax_id; standard 10%, zero rated or exempt by template.""",
	"Qatar": """Qatar: no VAT. Record the supplier's commercial registration if the company tracks it; no tax template on purchases unless the site has one.""",
	"Kuwait": """Kuwait: no VAT. No tax template on purchases unless the site has one.""",
	"United Kingdom": """United Kingdom (VAT 20% standard, 5% reduced, 0%): VAT number (GB + 9 digits) in tax_id for VAT-registered parties. Use the site's templates; overseas suppliers of services are usually reverse charge.""",
	"United States": """United States: sales tax is by state; no VAT. Record a supplier's EIN or SSN in tax_id when the company files 1099s. Use the site's tax templates.""",
}
EU = {
	"Austria",
	"Belgium",
	"Bulgaria",
	"Croatia",
	"Cyprus",
	"Czech Republic",
	"Denmark",
	"Estonia",
	"Finland",
	"France",
	"Germany",
	"Greece",
	"Hungary",
	"Ireland",
	"Italy",
	"Latvia",
	"Lithuania",
	"Luxembourg",
	"Malta",
	"Netherlands",
	"Poland",
	"Portugal",
	"Romania",
	"Slovakia",
	"Slovenia",
	"Spain",
	"Sweden",
}
EU_RULES = """European Union (VAT): VAT number with the country prefix in tax_id. Cross-border B2B supplies within the EU are usually reverse charge; use the site's templates for rates."""
DEFAULT_RULES = (
	"""Use the company's tax templates; ask for the party's tax registration number and put it in tax_id."""
)


def country_rules(country):
	if country in COUNTRY_RULES:
		return COUNTRY_RULES[country]
	if country in EU:
		return EU_RULES
	return DEFAULT_RULES


def _readable(doctype):
	return (
		frappe.db.exists("DocType", doctype)
		and not is_blocked(doctype)
		and frappe.has_permission(doctype, "read")
	)


def _company(company):
	if company:
		if not frappe.db.exists("Company", company):
			raise ToolError(_("Company {0} not found").format(company))
		return company
	default = frappe.defaults.get_user_default("Company")
	if default:
		return default
	companies = frappe.get_list("Company", pluck="name", limit_page_length=2)
	if len(companies) == 1:
		return companies[0]
	if not companies:
		raise ToolError(_("No company is set up on this site yet; finish the ERPNext setup first"))
	raise ToolError(_("Several companies exist: pass company"))


# ---------------------------------------------------------------- matching


# words that say nothing about which party or item it is
NOISE_WORDS = {
	"ltd",
	"llp",
	"pvt",
	"private",
	"limited",
	"inc",
	"llc",
	"co",
	"company",
	"the",
	"and",
	"for",
	"est",
	"wll",
}


def _like_patterns(text, most=3):
	"""'%word%' for the most distinctive words, longest first, so a typo in one word still matches on another."""
	words = []
	for raw in str(text).replace("%", " ").replace("_", " ").split():
		word = raw.strip(".,&()/-").lower()
		if len(word) > 2 and word not in NOISE_WORDS and word not in words:
			words.append(word)
	return [f"%{w}%" for w in sorted(words, key=len, reverse=True)[:most]]


def _similar(doctype, fields, name_fields, text):
	for pattern in _like_patterns(text):
		rows = frappe.get_list(
			doctype,
			or_filters=[[f, "like", pattern] for f in name_fields],
			fields=fields,
			limit_page_length=MAX_CANDIDATES,
		)
		if rows:
			return rows
	return []


def _match_party(party_type, party):
	if not isinstance(party, dict):
		raise ToolError(_("party must be an object like {name, tax_id}"))
	if not _readable(party_type):
		raise ToolError(_("No permission to read {0}").format(party_type))
	name_field = "supplier_name" if party_type == "Supplier" else "customer_name"
	fields = ["name", name_field, "tax_id", "disabled"]
	meta = frappe.get_meta(party_type)
	if meta.get_field("gstin"):
		fields.append("gstin")

	tax_id = (party.get("tax_id") or "").strip()
	if tax_id:
		ors = [["tax_id", "=", tax_id]] + ([["gstin", "=", tax_id]] if "gstin" in fields else [])
		rows = frappe.get_list(party_type, or_filters=ors, fields=fields, limit_page_length=MAX_CANDIDATES)
		if rows:
			return {"status": "found", "by": "tax_id", "matches": rows}

	name = (party.get("name") or "").strip()
	if name:
		rows = frappe.get_list(
			party_type, filters={name_field: name}, fields=fields, limit_page_length=MAX_CANDIDATES
		)
		if rows:
			return {"status": "found", "by": "name", "matches": rows}
		rows = _similar(party_type, fields, [name_field], name)
		if rows:
			return {"status": "similar", "by": "name", "candidates": rows}
	return {"status": "missing"}


def _item_by_child(child_doctype, filters):
	if not frappe.db.exists("DocType", child_doctype):
		return []
	return frappe.get_all(
		child_doctype, filters={**filters, "parenttype": "Item"}, pluck="parent", limit=MAX_CANDIDATES
	)


def _match_item(line, supplier=None, customer=None):
	item_fields = [
		"name",
		"item_name",
		"item_group",
		"stock_uom",
		"is_stock_item",
		"is_fixed_asset",
		"disabled",
	]
	code = (line.get("code") or "").strip()
	barcode = (line.get("barcode") or "").strip()
	names = []
	by = None
	if code:
		names = frappe.get_list("Item", filters={"name": code}, pluck="name")
		by = "item_code"
		if not names and supplier:
			names, by = (
				_item_by_child("Item Supplier", {"supplier": supplier, "supplier_part_no": code}),
				"supplier_part_no",
			)
		if not names and customer:
			names, by = (
				_item_by_child("Item Customer Detail", {"customer_name": customer, "ref_code": code}),
				"customer_ref_code",
			)
	if not names and barcode:
		names, by = _item_by_child("Item Barcode", {"barcode": barcode}), "barcode"
	if names:
		# the child-table lookups above bypass list permissions: re-read through get_list
		rows = frappe.get_list("Item", filters={"name": ["in", names]}, fields=item_fields)
		if rows:
			return {"status": "found", "by": by, "matches": rows}

	description = (line.get("description") or "").strip()
	if description:
		rows = frappe.get_list(
			"Item", filters={"item_name": description}, fields=item_fields, limit_page_length=MAX_CANDIDATES
		)
		if rows:
			return {"status": "found", "by": "item_name", "matches": rows}
		rows = _similar("Item", item_fields, ["item_name", "description"], description)
		if rows:
			return {"status": "similar", "by": "item_name", "candidates": rows}
	return {"status": "missing"}


def match_masters(*, party_type=None, party=None, items=None):
	if party_type not in (None, "Supplier", "Customer"):
		raise ToolError(_("party_type must be Supplier or Customer"))
	if items is not None and (not isinstance(items, list) or len(items) > MAX_LINES):
		raise ToolError(_("items must be a list of up to {0} lines").format(MAX_LINES))

	out = {}
	party_id = None
	if party_type and party:
		out["party"] = {"party_type": party_type, **_match_party(party_type, party)}
		found = out["party"].get("matches") or []
		party_id = found[0]["name"] if len(found) == 1 else None

	if items:
		if not _readable("Item"):
			raise ToolError(_("No permission to read Item"))
		lines = []
		for idx, line in enumerate(items, 1):
			if not isinstance(line, dict):
				raise ToolError(_("Each item line must be an object like {description, code, barcode}"))
			lines.append(
				{
					"line": idx,
					"description": line.get("description"),
					**_match_item(
						line,
						supplier=party_id if party_type == "Supplier" else None,
						customer=party_id if party_type == "Customer" else None,
					),
				}
			)
		out["items"] = lines
		missing = [line["line"] for line in lines if line["status"] == "missing"]
		similar = [line["line"] for line in lines if line["status"] == "similar"]
		out["summary"] = {
			"found": len(lines) - len(missing) - len(similar),
			"similar": similar,
			"missing": missing,
		}
	out["next"] = _(
		"For 'similar', ask the user whether a candidate is the same thing. For 'missing', call "
		"master_setup_options and agree each new record with the user before create_document."
	)
	return jsonable(out)


# ---------------------------------------------------------------- setup options


def _mandatory(doctype):
	meta = frappe.get_meta(doctype)
	return [
		{"field": df.fieldname, "label": df.label, "type": df.fieldtype, "options": df.options}
		for df in meta.fields
		if df.reqd and not df.default and df.fieldtype not in ("Table", "Table MultiSelect")
	]


def _leaf(doctype, extra=None, field="name"):
	if not _readable(doctype):
		return []
	return frappe.get_list(
		doctype,
		filters={"is_group": 0, **(extra or {})},
		pluck=field,
		order_by="name asc",
		limit_page_length=MAX_OPTIONS,
	)


def _single(doctype, field):
	"""A setting's value; None when this version or site does not have it."""
	if not frappe.db.exists("DocType", doctype) or not frappe.get_meta(doctype).has_field(field):
		return None
	return frappe.db.get_single_value(doctype, field)


def _default_warehouse(company):
	"""Stock Settings held it until v16 moved it to the Company."""
	if company and frappe.get_meta("Company").has_field("default_warehouse"):
		return frappe.db.get_value("Company", company, "default_warehouse")
	return _single("Stock Settings", "default_warehouse")


def _item_options(company, kind):
	company_doc = frappe.db.get_value(
		"Company", company, ["default_expense_account", "default_inventory_account", "country"], as_dict=True
	)
	out = {
		"naming": _single("Stock Settings", "item_naming_by"),
		"item_groups": _leaf("Item Group"),
		"default_item_group": _single("Stock Settings", "item_group"),
		"uoms": frappe.get_list("UOM", filters={"enabled": 1}, pluck="name", limit_page_length=MAX_OPTIONS)
		if _readable("UOM")
		else [],
		"default_uom": _single("Stock Settings", "stock_uom"),
		"item_tax_templates": frappe.get_list(
			"Item Tax Template",
			filters={"company": company, "disabled": 0},
			pluck="name",
			limit_page_length=MAX_OPTIONS,
		)
		if _readable("Item Tax Template")
		else [],
		"kinds": ITEM_KINDS,
	}
	if frappe.get_meta("Item").get_field("gst_hsn_code"):
		# India Compliance requires it in its own validation, not as a mandatory field
		required = bool(_single("GST Settings", "validate_hsn_code"))
		digits = _single("GST Settings", "min_hsn_digits")
		out["hsn"] = {
			"field": "gst_hsn_code",
			"required": required,
			**({"min_digits": digits} if digits else {}),
			"note": _("HSN for goods, SAC for services; it must exist in GST HSN Code."),
		}
	if kind in (None, "stock"):
		out["stock"] = {
			"set": {"is_stock_item": 1},
			"warehouses": _leaf("Warehouse", {"company": company, "disabled": 0}),
			"default_warehouse": _default_warehouse(company),
			"valuation_method": _single("Stock Settings", "valuation_method"),
		}
	if kind in (None, "service"):
		accounts = (
			frappe.get_list(
				"Account",
				filters={"company": company, "is_group": 0, "root_type": "Expense", "disabled": 0},
				fields=["name", "account_type", "parent_account"],
				order_by="name asc",
				limit_page_length=MAX_ACCOUNTS,
			)
			if _readable("Account")
			else []
		)
		out["service"] = {
			"set": {"is_stock_item": 0},
			"expense_accounts": accounts,
			"company_default_expense_account": company_doc.default_expense_account,
			"how": _(
				"Ask the user which expense account this service books to; set it as item_defaults: "
				"[{{company: '{0}', expense_account: <chosen>}}]. The company default is only a fallback."
			).format(company),
		}
	if kind in (None, "asset"):
		categories = []
		if _readable("Asset Category"):
			for name in frappe.get_list("Asset Category", pluck="name", limit_page_length=MAX_OPTIONS):
				accounts = frappe.get_all(
					"Asset Category Account",
					filters={"parent": name, "company_name": company},
					fields=["fixed_asset_account", "depreciation_expense_account"],
					limit=1,
				)
				categories.append(
					{
						"name": name,
						"accounts_for_company": bool(accounts),
						**(accounts[0] if accounts else {}),
					}
				)
		out["asset"] = {
			"set": {"is_fixed_asset": 1, "is_stock_item": 0},
			"asset_categories": categories,
			**(
				{
					"note": _(
						"No asset categories exist yet: an accountant must create one before asset items."
					)
				}
				if not categories
				else {}
			),
			"how": _(
				"Ask which asset category; a category without accounts for this company cannot be used "
				"until an accountant adds them."
			),
		}
	return out


def _party_options(doctype, company):
	is_supplier = doctype == "Supplier"
	group_doctype = "Supplier Group" if is_supplier else "Customer Group"
	meta = frappe.get_meta(doctype)
	out = {
		"naming": _single("Buying Settings", "supp_master_name")
		if is_supplier
		else _single("Selling Settings", "cust_master_name"),
		"groups": _leaf(group_doctype),
		"default_group": _single("Buying Settings", "supplier_group")
		if is_supplier
		else _single("Selling Settings", "customer_group"),
		"types": (meta.get_field("supplier_type" if is_supplier else "customer_type").options or "").split(
			"\n"
		),
		"currencies_in_use": frappe.get_list(
			"Currency", filters={"enabled": 1}, pluck="name", limit_page_length=MAX_OPTIONS
		)
		if _readable("Currency")
		else [],
		"address": _(
			"Create the billing Address too (address_line1, city, country, and state/postal code where "
			"the country needs them) with links: [{{link_doctype: '{0}', link_name: <new name>}}]."
		).format(doctype),
	}
	if not is_supplier:
		out["territories"] = _leaf("Territory")
		out["default_territory"] = _single("Selling Settings", "territory")
	gst = meta.get_field("gst_category")
	if gst:
		out["gst_category_options"] = [o for o in (gst.options or "").split("\n") if o]
	return out


def master_setup_options(*, doctype, company=None, kind=None):
	if doctype not in ("Item", "Supplier", "Customer"):
		raise ToolError(_("doctype must be Item, Supplier or Customer"))
	if kind is not None and (doctype != "Item" or kind not in ("stock", "service", "asset")):
		raise ToolError(_("kind is stock, service or asset, and only for Item"))
	if not _readable(doctype) or not frappe.has_permission(doctype, "create"):
		raise ToolError(_("No permission to create {0}").format(doctype))
	company = _company(company)
	country = frappe.db.get_value("Company", company, "country")
	options = _item_options(company, kind) if doctype == "Item" else _party_options(doctype, company)
	return jsonable(
		{
			"doctype": doctype,
			"company": company,
			"country": country,
			"mandatory": _mandatory(doctype),
			**options,
			"tax_rules": country_rules(country),
			"before_creating": _(
				"Show the user the record you will create (name, kind, group, account, tax details) and "
				"wait for their yes. Check for a duplicate first with match_masters."
			),
		}
	)


MASTER_TOOLS = {
	"match_masters": {
		"func": match_masters,
		"annotations": READ_ANNOTATIONS,
		"title": "Match Masters",
		"requires": ["Item"],
		"description": (
			"Check in one call whether a bill, invoice or order's supplier or "
			"customer and each line's item already exist (by tax ID, name, item code, supplier part number, "
			"customer item code or barcode). Each comes back found, similar (with candidates) or missing."
		),
		"inputSchema": schema(
			{
				"party_type": {"type": "string", "enum": ["Supplier", "Customer"]},
				"party": {
					"type": "object",
					"description": "{name, tax_id} as printed on the document (tax_id: VAT / GSTIN / TRN)",
				},
				"items": {
					"type": "array",
					"maxItems": MAX_LINES,
					"description": "Lines as {description, code, barcode}; code is the supplier's or customer's item code if printed",
					"items": {"type": "object"},
				},
			}
		),
	},
	"master_setup_options": {
		"func": master_setup_options,
		"annotations": READ_ANNOTATIONS,
		"title": "Master Setup Options",
		"requires": ["Item"],
		"description": (
			"What this site needs to create an Item, Supplier or Customer properly: mandatory fields, naming "
			"rule, groups, units, warehouses, item tax templates, and the tax rules of the company's country "
			"(GSTIN and HSN in India, VAT number in Saudi Arabia, TRN in the UAE, ...). For an Item, how to "
			"tell stock, service and fixed-asset items apart, the expense accounts available for a service "
			"item and the asset categories for an asset. Read only."
		),
		"inputSchema": schema(
			{
				"doctype": {"type": "string", "enum": ["Item", "Supplier", "Customer"]},
				"company": {"type": "string"},
				"kind": {
					"type": "string",
					"enum": ["stock", "service", "asset"],
					"description": "Item only: limit to one kind",
				},
			},
			["doctype"],
		),
	},
}
