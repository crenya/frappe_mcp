"""How this business runs on this site, learned from the site itself, so the assistant knows it before
the first question.

`site_profile` returns, in one compact answer: the companies, countries and currencies; the installed
apps (compliance apps named); which transactions are really used and how much (the last 90 days); how
the site was customised (custom fields, fields made mandatory here, custom DocTypes, client and
server scripts) for the DocTypes in use; the active workflows; the naming series of the busiest
transactions; and the switches that change how documents behave, with the features that are NOT
switched on and what that means. Everything is limited to what the user may read. It is cached for a
few hours per user and cleared on migrate.
"""

import hashlib
import json

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, today

from frappe_mcp.apps import _approx_rows, _readable_doctypes, _workflows
from frappe_mcp.guards import has_admin_access, is_blocked
from frappe_mcp.utils import jsonable, schema, sql_function

ACTIVITY_DAYS = 90
MAX_ACTIVE = 40
MAX_NAMING = 15
MAX_REQUIRED = 60
CACHE_PREFIX = "frappe_mcp:site_profile:v2:"
CACHE_SECONDS = 6 * 3600
# apps that bring a country's tax, e-invoicing or payroll rules
COMPLIANCE_APPS = {
	"india_compliance": "India GST, e-invoice, e-way bill",
	"ksa_compliance": "Saudi Arabia ZATCA e-invoicing",
	"ksa_vat": "Saudi Arabia VAT",
	"uae_compliance": "UAE VAT and e-invoicing",
	"oman_compliance": "Oman VAT and e-invoicing",
	"erpnext_germany": "Germany",
	"erpnext_france": "France",
	"erpnext_datev": "Germany DATEV",
	"payments": "online payment gateways",
}


def _cache_key():
	roles = ",".join(sorted(frappe.get_roles()))
	apps = ",".join(frappe.get_installed_apps())
	stamp = hashlib.md5(f"{roles}#{apps}#{today()}".encode()).hexdigest()[:10]
	return f"{CACHE_PREFIX}{frappe.session.user}:{stamp}"


def clear_profile_cache():
	frappe.cache.delete_keys(CACHE_PREFIX)


def _companies():
	return frappe.get_all(
		"Company", fields=["name", "country", "default_currency"], order_by="name asc", limit=20
	)


def _activity(readable):
	"""Submitted transactions per DocType over the last ACTIVITY_DAYS days, busiest first."""
	approx = _approx_rows()
	since = add_days(today(), -ACTIVITY_DAYS)
	candidates = [
		d
		for d in readable
		if d.is_submittable and not d.issingle and d.name not in SYSTEM_DOCTYPES and approx.get(d.name, 1) > 0
	]
	candidates.sort(key=lambda d: -approx.get(d.name, 0))
	out = []
	for d in candidates[: MAX_ACTIVE * 2]:
		count = frappe.db.count(d.name, {"docstatus": 1, "modified": [">=", since]})
		if count:
			out.append({"doctype": d.name, "module": d.module, "last_90_days": count})
	out.sort(key=lambda r: -r["last_90_days"])
	return out[:MAX_ACTIVE]


LAYOUT_TYPES = ("Section Break", "Column Break", "Tab Break", "HTML", "Fold", "Heading", "Button")
# background jobs, logs and ledgers the apps submit by themselves: not business activity
SYSTEM_DOCTYPES = {
	"Repost Item Valuation",
	"Repost Payment Ledger",
	"Repost Accounting Ledger",
	"Process Payment Reconciliation",
	"Process Deferred Accounting",
	"Process Statement Of Accounts",
	"Process Subscription",
	"Bulk Transaction Log",
	"Transaction Deletion Record",
	"Ledger Merge",
	"Leave Ledger Entry",  # HRMS writes it for every leave allocation, application and expiry
}


def _customisation(in_use, readable_names):
	"""What this site added: its own fields (not those an app installs), fields made mandatory here,
	custom DocTypes and scripts."""
	out = {}
	readable = list(readable_names) or [""]
	fields = frappe.get_all(
		"Custom Field",
		filters={"dt": ["in", readable], "fieldtype": ["not in", LAYOUT_TYPES]},
		fields=["dt", "fieldname", "label", "fieldtype", "reqd", "is_system_generated", "module"],
		order_by="dt asc, idx asc",
	)
	own, from_apps = {}, {}
	for f in fields:
		if f.is_system_generated:
			app = frappe.db.get_value("Module Def", f.module, "app_name") if f.module else None
			key = app or "other"
			from_apps[key] = from_apps.get(key, 0) + 1
		else:
			own.setdefault(f.dt, []).append(f"{f.label or f.fieldname} ({f.fieldtype})")
	if own:
		# in-use DocTypes first
		order = sorted(own, key=lambda dt: (dt not in in_use, dt))
		out["fields_added_here"] = {dt: own[dt][:15] for dt in order[:30]}
	if from_apps:
		out["fields_added_by_apps"] = from_apps

	# fields that must be filled here but not in standard ERPNext: the commonest reason a save fails
	required = [
		{"doctype": f.dt, "field": f.fieldname, "label": f.label, "custom": True}
		for f in fields
		if f.reqd and not f.is_system_generated
	]
	for p in frappe.get_all(
		"Property Setter",
		filters={"doc_type": ["in", readable], "property": "reqd", "value": "1"},
		fields=["doc_type", "field_name"],
	):
		if frappe.db.get_value("DocField", {"parent": p.doc_type, "fieldname": p.field_name}, "reqd"):
			continue  # already mandatory in the standard DocType
		df = frappe.get_meta(p.doc_type).get_field(p.field_name)
		required.append({"doctype": p.doc_type, "field": p.field_name, "label": df.label if df else None})
	if required:
		required.sort(key=lambda r: (r["doctype"] not in in_use, r["doctype"]))
		out["required_fields_not_standard"] = required[:MAX_REQUIRED]

	custom_doctypes = sorted(n for n, custom in readable_names.items() if custom)
	if custom_doctypes:
		out["custom_doctypes"] = custom_doctypes[:40]

	if not is_blocked("Client Script"):
		scripts = frappe.get_all(
			"Client Script", filters={"enabled": 1, "dt": ["in", in_use or [""]]}, pluck="dt"
		)
		if scripts:
			out["client_scripts_on"] = sorted(set(scripts))
	if not is_blocked("Server Script") and frappe.db.exists("DocType", "Server Script"):
		scripts = frappe.get_all(
			"Server Script",
			filters={"disabled": 0},
			fields=["name", "script_type", "reference_doctype", "doctype_event"],
			limit=40,
		)
		if scripts:
			if has_admin_access():
				out["server_scripts"] = scripts
			else:
				out["server_scripts_on"] = sorted(
					{s.reference_doctype for s in scripts if s.reference_doctype}
				)
	return out


def _naming(active):
	out = {}
	for row in active[:MAX_NAMING]:
		meta = frappe.get_meta(row["doctype"])
		df = meta.get_field("naming_series")
		if df and df.options:
			out[row["doctype"]] = [o for o in df.options.split("\n") if o.strip()][:4]
		elif meta.autoname:
			out[row["doctype"]] = [meta.autoname]
	return out


def _single(doctype, field):
	if not frappe.db.exists("DocType", doctype) or not frappe.get_meta(doctype).has_field(field):
		return None
	return frappe.db.get_single_value(doctype, field)


# (doctype, field, what it means when on, what it means when off); only shown when the DocType exists
SWITCHES = (
	("Stock Settings", "allow_negative_stock", "stock may go below zero", None),
	("Stock Settings", "valuation_method", "default valuation method: {value}", None),
	(
		"Stock Settings",
		"auto_insert_price_list_rate_if_missing",
		"new rates are added to the price list",
		None,
	),
	("Selling Settings", "so_required", "a Sales Order is required before invoicing: {value}", None),
	("Selling Settings", "dn_required", "a Delivery Note is required before invoicing: {value}", None),
	("Buying Settings", "po_required", "a Purchase Order is required before a bill: {value}", None),
	("Buying Settings", "pr_required", "a Purchase Receipt is required before a bill: {value}", None),
	(
		"Accounts Settings",
		"unlink_payment_on_cancellation_of_invoice",
		"cancelling an invoice unlinks its payments",
		"an invoice with payments must have them unlinked before it can be cancelled",
	),
	(
		"Accounts Settings",
		"check_supplier_invoice_uniqueness",
		"the same supplier invoice number cannot be entered twice",
		None,
	),
	(
		"Accounts Settings",
		"book_asset_depreciation_entry_automatically",
		"depreciation is booked automatically",
		None,
	),
)


def _switches():
	on, off = [], []
	for doctype, field, when_on, when_off in SWITCHES:
		value = _single(doctype, field)
		if value is None or not frappe.has_permission(doctype, "read"):
			continue
		if isinstance(value, str) and value not in ("0", "1"):
			on.append({"setting": f"{doctype}: {field}", "means": when_on.format(value=value)})
		elif str(value) in ("1", "Yes"):
			on.append({"setting": f"{doctype}: {field}", "means": when_on.format(value="yes")})
		elif when_off:
			off.append({"setting": f"{doctype}: {field}", "means": when_off})
		elif "{value}" in when_on:
			on.append({"setting": f"{doctype}: {field}", "means": when_on.format(value=value or "no")})
	return on, off


def _features_off(companies, readable_names):
	"""Features that are not set up here, so the assistant can say why something is not offered."""
	off = []
	if "Company" in readable_names and frappe.get_meta("Company").has_field("enable_perpetual_inventory"):
		for c in companies:
			if not frappe.db.get_value("Company", c.name, "enable_perpetual_inventory"):
				off.append(
					{
						"feature": f"perpetual inventory for {c.name}",
						"means": "stock movements post no accounting entries; stock value is not in the ledger",
					}
				)
	if "Item" in readable_names:
		for field, feature, means in (
			("has_batch_no", "batch tracking", "no item is tracked by batch; batch questions do not apply"),
			("has_serial_no", "serial numbers", "no item is tracked by serial number"),
		):
			if frappe.get_meta("Item").has_field(field) and not frappe.db.exists("Item", {field: 1}):
				off.append({"feature": feature, "means": means})
	if "Currency Exchange" in readable_names and len({c.default_currency for c in companies}) <= 1:
		if not frappe.db.exists("Currency Exchange"):
			off.append(
				{"feature": "foreign currency", "means": "no exchange rates are kept: likely single currency"}
			)
	return off


NATURE_DAYS = 365
MIN_INVOICES = 3


def _invoice_habit(doctype, company):
	"""How one kind of invoice is booked here: how many, how many carry tax, the usual tax template."""
	since = [["docstatus", "=", 1], ["is_return", "=", 0], ["company", "=", company]]
	since.append(["posting_date", ">=", add_days(today(), -NATURE_DAYS)])
	rows = frappe.get_list(
		doctype,
		filters=since,
		fields=[
			"taxes_and_charges",
			sql_function("count", "name", "invoices"),
			sql_function("sum", "base_total_taxes_and_charges", "tax"),
		],
		group_by="taxes_and_charges",
		limit_page_length=0,
	)
	total = sum(cint(r.invoices) for r in rows)
	if not total:
		return None
	taxed = frappe.get_list(
		doctype,
		filters=[*since, ["base_total_taxes_and_charges", "!=", 0]],
		fields=[sql_function("count", "name", "invoices")],
	)
	named = [r for r in rows if r.taxes_and_charges]
	usual = max(named, key=lambda r: cint(r.invoices)).taxes_and_charges if named else None
	return {
		"invoices": total,
		"with_tax": cint(taxed[0].invoices) if taxed else 0,
		"usual_tax_template": usual,
	}


def _tax_sentence(kind, habit):
	n, taxed = habit["invoices"], habit["with_tax"]
	if n < MIN_INVOICES:
		return None
	usual = _(" (usually {0})").format(habit["usual_tax_template"]) if habit["usual_tax_template"] else ""
	if not taxed:
		return _(
			"{0}: none of the last {1} carry tax; book new ones without tax unless the bill shows it."
		).format(kind, n)
	if taxed >= 0.9 * n and kind == _("Supplier bills"):
		return _(
			"{0}: {1} of the last {2} carry tax{3}; an unregistered supplier's bill has none, so follow that "
			"supplier's last bill."
		).format(kind, taxed, n, usual)
	if taxed >= 0.9 * n:
		return _("{0}: {1} of the last {2} carry tax{3}; add it without asking.").format(
			kind, taxed, n, usual
		)
	return _(
		"{0}: {1} of the last {2} carry tax{3}; it depends on the party, so follow their last invoice."
	).format(kind, taxed, n, usual)


def _nature(companies, readable_names):
	"""What each company does and how it books, learned from its last year, so nobody has to be asked."""
	out = []
	default = frappe.defaults.get_user_default("Company")
	for c in sorted(companies, key=lambda c: c.name != default)[:5]:
		meta = frappe.get_meta("Company")
		registered = any(
			meta.has_field(f) and frappe.db.get_value("Company", c.name, f) for f in ("gstin", "tax_id")
		)
		entry = {"company": c.name, "registered_for_tax": registered}
		lines = [
			_("Registered for tax (a tax number is set).")
			if registered
			else _("No tax number is set on the company: probably not registered for tax.")
		]
		for doctype, key, kind in (
			("Sales Invoice", "sales", _("Sales invoices")),
			("Purchase Invoice", "purchases", _("Supplier bills")),
		):
			habit = _invoice_habit(doctype, c.name) if doctype in readable_names else None
			if habit:
				entry[key] = habit
				lines.append(_tax_sentence(kind, habit))
		if "Sales Invoice" in readable_names and "Item" in readable_names:
			entry["sells"] = _sells(c.name)
			if entry["sells"]:
				lines.append(_("Sells mostly: {0}.").format(", ".join(entry["sells"])))
		entry["in_short"] = [line for line in lines if line]
		out.append(entry)
	return out


def _sells(company):
	"""The item groups that bring the most sales, largest first."""
	invoices = frappe.get_list(
		"Sales Invoice",
		filters={
			"docstatus": 1,
			"company": company,
			"posting_date": [">=", add_days(today(), -NATURE_DAYS)],
		},
		pluck="name",
		order_by="posting_date desc",
		limit_page_length=500,
	)
	if not invoices:
		return []
	rows = frappe.get_all(
		"Sales Invoice Item",
		filters={"parent": ["in", invoices], "parenttype": "Sales Invoice"},
		fields=["item_group", sql_function("sum", "base_net_amount", "amount")],
		group_by="item_group",
		limit_page_length=0,
	)
	rows.sort(key=lambda r: -flt(r.amount))
	return [r.item_group for r in rows if r.item_group and flt(r.amount) > 0][:3]


def site_profile():
	key = _cache_key()
	cached = frappe.cache.get_value(key, expires=True)
	if cached is not None:
		return json.loads(cached)

	readable = _readable_doctypes()
	readable_names = {d.name: d.custom for d in readable}
	companies = _companies() if "Company" in readable_names else []
	installed = frappe.get_installed_apps()
	active = _activity(readable)
	in_use = [r["doctype"] for r in active]
	switches_on, switches_off = _switches()

	out = jsonable(
		{
			"as_of": today(),
			"companies": companies,
			"apps": installed,
			"compliance_apps": {a: COMPLIANCE_APPS[a] for a in installed if a in COMPLIANCE_APPS},
			"business": _nature(companies, readable_names),
			"in_use": active,
			"customisation": _customisation(in_use, readable_names),
			"workflows": _workflows(in_use),
			"naming": _naming(active),
			"settings": switches_on,
			"not_set_up": switches_off + _features_off(companies, readable_names),
			"note": _(
				"business says how each company books, from its last year: follow it instead of asking. "
				"in_use counts submitted documents changed in the last {0} days, busiest first; DocTypes "
				"not listed are not used here. required_fields_not_standard are fields this site makes "
				"mandatory (custom ones or standard ones made required): ask for them before creating. "
				"not_set_up lists features that are off: say so instead of searching for them."
			).format(ACTIVITY_DAYS),
		}
	)
	frappe.cache.set_value(key, json.dumps(out), expires_in_sec=CACHE_SECONDS)
	return out


PROFILE_TOOLS = {
	"site_profile": {
		"func": site_profile,
		"annotations": {"readOnlyHint": True, "openWorldHint": False},
		"title": "Site Profile",
		"description": (
			"How this business runs on this site: companies, countries and currencies; whether each is registered "
			"for tax, how its invoices and bills are taxed and what it sells (last year); installed and "
			"compliance apps; which transactions are used and how much (last 90 days); the site's "
			"customisation of them (custom fields, fields made mandatory here, custom DocTypes, client and "
			"server scripts); active workflows; naming series; settings that change how documents behave; "
			"and features that are not set up (perpetual inventory, batches, serial numbers, foreign "
			"currency). Only what the user may read."
		),
		"inputSchema": schema({}),
	},
}
