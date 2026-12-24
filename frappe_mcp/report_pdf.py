"""Statements of accounts, outstanding receivables and payables, and any other report as a PDF or an
Excel file, in three styles (standard, professional, premium), with or without the company's letter head.

ERPNext prints its reports in the browser, so an assistant could not hand them over as a file. This module
reads the same ERPNext report code the desk runs (General Ledger with party filters as Process Statement Of
Accounts does, Accounts Receivable, Accounts Payable, or any Query / Script report the user may run), turns
the result into one set of rows and totals, and renders that set as a PDF (wkhtmltopdf through Frappe's
get_pdf) or as an xlsx. Both files come from the same rows, so their numbers are identical to the report's.
Permissions are the signed-in user's: the party, the report and the ledger it reads. Nothing is stored.
"""

import base64
import io
import json
import re
from collections import Counter
from urllib.parse import urlencode

import frappe
from frappe import _
from frappe.utils import (
	cint,
	flt,
	fmt_money,
	format_datetime,
	formatdate,
	get_datetime,
	getdate,
	now_datetime,
	today,
)

from frappe_mcp.business_tools import AGING_BUCKETS, aging_bucket
from frappe_mcp.dashboard_tools import _company_for
from frappe_mcp.guards import ToolError, check_doctype, has_payroll_access
from frappe_mcp.settings import get_settings
from frappe_mcp.utils import jsonable, parse_json_container, schema
from frappe_mcp.write_tools import READ_ANNOTATIONS

KINDS = ("statement", "receivables", "payables", "report")
STYLES = ("standard", "professional", "premium")
FORMATS = ("pdf", "xlsx")
ORIENTATIONS = ("Portrait", "Landscape")
MAX_ROWS = 2000
NEUTRAL_ACCENT = "#1f2937"
PROFESSIONAL_ACCENT = "#334155"
TEMPLATES = "frappe_mcp/templates/report_pdf/"
BUCKET_LABELS = {
	"not_due": "Not due",
	"1_30": "1-30",
	"31_60": "31-60",
	"61_90": "61-90",
	"over_90": "90+",
}
NUMERIC = ("Currency", "Float", "Int", "Percent")
PAYROLL_VOUCHERS = ("Salary Slip", "Payroll Entry")
SOURCE_DOCTYPES = {
	"General Ledger": "GL Entry",
	"Accounts Receivable": "Sales Invoice",
	"Accounts Payable": "Purchase Invoice",
}


# ---------------------------------------------------------------- arguments


def _letter_head_choice(value):
	"""True (company default, then site default), False (none) or a Letter Head name."""
	if value is None or value == "":
		return True
	if isinstance(value, bool):
		return value
	text = str(value).strip()
	if text.lower() in ("1", "true", "yes"):
		return True
	if text.lower() in ("0", "false", "no", "none"):
		return False
	return text


def _accent(value):
	if not value:
		return None
	text = str(value).strip().lstrip("#")
	if re.fullmatch(r"[0-9a-fA-F]{3}", text):
		text = "".join(c * 2 for c in text)
	if not re.fullmatch(r"[0-9a-fA-F]{6}", text):
		raise ToolError(_("accent must be a hex colour such as #1f2937"))
	return "#" + text.lower()


def _party(doctype, name):
	check_doctype(doctype)
	if not name or not isinstance(name, str) or not frappe.db.exists(doctype, name):
		raise ToolError(_("{0} {1} not found").format(doctype, name))
	if not frappe.has_permission(doctype, "read", doc=name):
		raise ToolError(_("No permission to read {0} {1}").format(doctype, name))
	return name


def _party_type(value):
	"""A Party Type of this site (Customer, Supplier, Employee, Shareholder, custom ones) and its account type."""
	if not value or not isinstance(value, str):
		raise ToolError(_("party_type is required"))
	name = (
		frappe.db.get_value("Party Type", {"name": value}, "name")
		if frappe.db.exists("DocType", "Party Type")
		else None
	)
	if not name:
		available = (
			frappe.get_all("Party Type", pluck="name") if frappe.db.exists("DocType", "Party Type") else []
		)
		raise ToolError(_("party_type must be one of: {0}").format(", ".join(available) or _("none defined")))
	return name, frappe.db.get_value("Party Type", name, "account_type")


def _source_report(name):
	"""The ERPNext report that feeds a kind; the user must be allowed to run it and read what it reads."""
	if not frappe.db.exists("Report", name):
		raise ToolError(_("This site has no {0} report").format(name))
	check_doctype(SOURCE_DOCTYPES[name])
	if not frappe.get_doc("Report", name).is_permitted():
		raise ToolError(_("No permission to run the {0} report").format(name))


def resolve(
	kind=None,
	style=None,
	format=None,
	letter_head=None,
	accent=None,
	orientation=None,
	customer=None,
	supplier=None,
	company=None,
	from_date=None,
	to_date=None,
	report_name=None,
	filters=None,
	party_type=None,
	party=None,
	preset=None,
):
	"""Checked, defaulted arguments for one file."""
	if kind not in KINDS:
		raise ToolError(_("kind must be one of: {0}").format(", ".join(KINDS)))
	style = style or "professional"
	if style not in STYLES:
		raise ToolError(_("style must be one of: {0}").format(", ".join(STYLES)))
	format = (format or "pdf").lower()
	if format not in FORMATS:
		raise ToolError(_("format must be one of: {0}").format(", ".join(FORMATS)))
	if orientation:
		orientation = str(orientation).capitalize()
		if orientation not in ORIENTATIONS:
			raise ToolError(_("orientation must be Portrait or Landscape"))
	spec = frappe._dict(
		kind=kind,
		style=style,
		format=format,
		orientation=orientation,
		accent=_accent(accent),
		letter_head_choice=_letter_head_choice(letter_head),
		given_filters=None,
	)
	spec.company = _company_for(company)

	try:
		spec.to_date = getdate(to_date or today())
		spec.from_date = getdate(from_date) if from_date else None
	except Exception:
		raise ToolError(_("Dates must be YYYY-MM-DD"))

	if kind == "report":
		_resolve_report(spec, report_name, filters, preset)
		return spec

	# customer / supplier are shorthands for party_type + party
	if customer and not party:
		party_type, party = party_type or "Customer", customer
	if supplier and not party:
		party_type, party = party_type or "Supplier", supplier
	if kind == "statement":
		if not party:
			raise ToolError(
				_("A statement is for one party: pass party_type and party (or customer / supplier)")
			)
		spec.party_type, spec.account_type = _party_type(party_type)
		spec.party = _party(spec.party_type, party)
		spec.source = "General Ledger"
		_guard_payroll_rows(spec)
	elif kind == "receivables":
		spec.party_type, spec.account_type = "Customer", "Receivable"
		if (party_type and party_type != "Customer") or supplier:
			raise ToolError(_("receivables are customers' balances: pass customer, or nothing for all"))
		spec.party = _party("Customer", party) if party else None
		spec.source = "Accounts Receivable"
	else:
		spec.party_type, spec.account_type = "Supplier", "Payable"
		if (party_type and party_type != "Supplier") or customer:
			raise ToolError(_("payables are suppliers' balances: pass supplier, or nothing for all"))
		spec.party = _party("Supplier", party) if party else None
		spec.source = "Accounts Payable"
	_source_report(spec.source)

	if kind == "statement":
		if not spec.from_date:
			spec.from_date = _year_start(spec.to_date, spec.company)
		if spec.from_date > spec.to_date:
			raise ToolError(_("from_date is after to_date"))
	return spec


def _guard_payroll_rows(spec):
	"""An Employee statement carries payable salary in the General Ledger: without payroll access it is
	refused when the employee has salary postings, the same way Salary Slip itself is."""
	if spec.party_type != "Employee" or has_payroll_access():
		return
	posted = frappe.db.exists(
		"GL Entry",
		{
			"party_type": "Employee",
			"party": spec.party,
			"company": spec.company,
			"is_cancelled": 0,
			"voucher_type": ["in", list(PAYROLL_VOUCHERS)],
		},
	)
	if posted:
		check_doctype("Salary Slip")  # raises the standard "not available" message


def _year_start(to_date, company):
	try:
		from erpnext.accounts.utils import get_fiscal_year

		return getdate(get_fiscal_year(to_date, company=company)[1])
	except Exception:
		return getdate(f"{to_date.year}-01-01")


# ---------------------------------------------------------------- formatting


def _precision(currency):
	units = frappe.db.get_value("Currency", currency, "fraction_units", cache=True) if currency else None
	if units and cint(units) > 1:
		return len(str(cint(units))) - 1
	return cint(frappe.db.get_default("currency_precision")) or 2


def _cell(text="", raw=None, ft="Data", sub=None):
	return {"v": text, "raw": raw, "ft": ft, "sub": sub}


class _Fmt:
	"""Formats the numbers and dates of one file."""

	def __init__(self, currency):
		self.currency = currency
		self.precision = _precision(currency)

	def money(self, value, blank_zero=False):
		if value is None or (blank_zero and not flt(value, self.precision)):
			return ""
		return fmt_money(flt(value), self.precision)

	def amount(self, value, blank_zero=False):
		return _cell(self.money(value, blank_zero), None if value is None else flt(value), "Currency")

	def date(self, value):
		return _cell(formatdate(value) if value else "", getdate(value) if value else None, "Date")


def _name_of(doctype, name, field):
	return frappe.db.get_value(doctype, name, field) or name


def _lines(address):
	parts = [
		address.address_line1,
		address.address_line2,
		", ".join(p for p in (address.city, address.state, address.pincode) if p),
		address.country,
	]
	return [p for p in parts if p]


def _tax_rows(meta, doc, fields=("tax_id", "gstin")):
	rows = []
	for fieldname in fields:
		if meta.has_field(fieldname) and doc.get(fieldname):
			rows.append({"label": _(meta.get_label(fieldname)), "value": doc.get(fieldname)})
	return rows


def _address_name(doctype, name, preferred=None):
	"""The address to print for a party or the company, when the user may read addresses."""
	if not frappe.db.exists("DocType", "Address") or not frappe.has_permission("Address", "read"):
		return None
	address = preferred
	if not address:
		links = frappe.get_all(
			"Dynamic Link",
			filters={"link_doctype": doctype, "link_name": name, "parenttype": "Address"},
			pluck="parent",
		)
		if links:
			pick = frappe.get_all(
				"Address",
				filters={"name": ["in", links], "disabled": 0},
				fields=["name"],
				order_by="is_primary_address desc, is_your_company_address desc, modified desc",
				limit=1,
			)
			address = pick[0].name if pick else None
	return address if address and frappe.db.exists("Address", address) else None


def _address_for(doctype, name, preferred=None):
	"""(lines, tax rows) of a party's or the company's address, when the user may read it."""
	address = _address_name(doctype, name, preferred)
	if not address:
		return [], []
	doc = frappe.get_doc("Address", address)
	return _lines(doc), _tax_rows(frappe.get_meta("Address"), doc)


def _company_block(company):
	doc = frappe.get_doc("Company", company)
	meta = frappe.get_meta("Company")
	lines, tax = _address_for("Company", company)
	contact = []
	for fieldname in ("phone_no", "email", "website"):
		if meta.has_field(fieldname) and doc.get(fieldname):
			contact.append(doc.get(fieldname))
	own = _tax_rows(meta, doc, ("tax_id",))
	seen = {t["value"] for t in own}
	tax = own + [t for t in tax if t["value"] not in seen]
	return {
		"name": doc.company_name or company,
		"lines": lines,
		"contact": contact,
		"tax": tax,
		"logo": _data_uri(doc.get("company_logo")) if meta.has_field("company_logo") else None,
	}


def _party_block(party_type, party):
	doc = frappe.get_doc(party_type, party)
	name_field = "customer_name" if party_type == "Customer" else "supplier_name"
	meta = frappe.get_meta(party_type)
	preferred = doc.get("customer_primary_address") or doc.get("supplier_primary_address")
	lines, addr_tax = _address_for(party_type, party, preferred)
	tax = _tax_rows(meta, doc, ("tax_id",))
	seen = {t["value"] for t in tax}
	return {
		"label": _(party_type),
		"name": doc.get(name_field) or party,
		"id": party if party != doc.get(name_field) else None,
		"lines": lines,
		"tax": tax + [t for t in addr_tax if t["value"] not in seen],
	}


# ---------------------------------------------------------------- letter head


def _data_uri(url):
	"""A file of this site as a data: URI, so the PDF never needs to fetch it over the network."""
	if not url or not isinstance(url, str) or (url.startswith(("data:", "http")) and "/files/" not in url):
		return url if isinstance(url, str) and url.startswith("data:") else None
	try:
		import mimetypes
		from urllib.parse import urlparse

		from frappe.core.doctype.file.utils import find_file_by_url

		path = urlparse(url).path
		mime = mimetypes.guess_type(path)[0]
		file = find_file_by_url(path)
		if not file or not mime or not mime.startswith("image/"):
			return None
		return f"data:{mime};base64," + base64.b64encode(file.get_content()).decode()
	except Exception:
		return None


def _clean_html(html):
	"""A letter head's HTML without scripts, with this site's images inlined."""
	from bs4 import BeautifulSoup

	soup = BeautifulSoup(html or "", "html.parser")
	for tag in soup.find_all(["script", "iframe", "object", "embed"]):
		tag.decompose()
	for tag in soup.find_all(True):
		for attr in [a for a in tag.attrs if a.lower().startswith("on")]:
			del tag.attrs[attr]
	for img in soup.find_all("img"):
		uri = _data_uri(img.get("src"))
		if uri:
			img["src"] = uri
		elif _is_own_url(img.get("src")):
			img.decompose()  # a file of this site that is not on disk: no broken-image box
	return str(soup)


def _is_own_url(src):
	"""An image address that can only be a file of this site (or is empty)."""
	src = str(src or "").strip()
	if not src or (src.startswith("/") and not src.startswith("//")):
		return True
	return src.startswith(frappe.utils.get_url().rstrip("/") + "/")


def _has_content(html):
	if not html:
		return False
	if "<img" in html.lower():
		return True
	return bool(re.sub(r"<[^>]*>|&nbsp;|\s", "", html))


class _ReportDoc(frappe._dict):
	"""What a letter head's template sees as `doc`. A report has a company but no number, customer or
	billing address: those are blank, where Frappe would print None or the braces themselves."""

	def __getattr__(self, key):
		if key.startswith("__"):
			raise AttributeError(key)
		return self.get(key, "")


def _is_template(html):
	return "{{" in (html or "") or "{%" in (html or "")


def _fill_letter_head(head, company):
	"""Letter heads are Jinja templates (ERPNext v16's own ones read the company's logo, address and
	contacts). Frappe hands them over unfilled and fills them when it prints a document; so do we."""
	if not _is_template(head.get("content")) and not _is_template(head.get("footer")):
		return
	doc = _ReportDoc(
		company=company,
		company_name=frappe.db.get_value("Company", company, "company_name") or company,
		company_address=_address_name("Company", company) or "",
	)
	for part in ("content", "footer"):
		if _is_template(head.get(part)):
			# the same template, written by a System Manager, that Frappe itself renders on every print
			head[part] = frappe.render_template(head[part], {"doc": doc})  # nosemgrep


def _letter_head(spec):
	"""{name, content, footer, image} for the letter head to print on, or None."""
	choice = spec.letter_head_choice
	if choice is False:
		return None
	name = None
	if choice is True:
		name = frappe.db.get_value("Company", spec.company, "default_letter_head")
		if name and frappe.db.get_value("Letter Head", name, "disabled"):
			name = None
	else:
		if not frappe.db.exists("Letter Head", {"name": choice, "disabled": 0}):
			raise ToolError(_("Letter Head {0} not found").format(choice))
		name = choice
	from frappe.www.printview import get_letter_head

	head = get_letter_head(frappe._dict(), 0, letterhead=name)
	if not head:
		return None
	if not name:
		name = frappe.db.get_value("Letter Head", {"is_default": 1, "disabled": 0}, "name")
	is_template = _is_template(head.get("content")) or _is_template(head.get("footer"))
	messages = len(frappe.local.message_log)
	try:
		_fill_letter_head(head, spec.company)
	except Exception:
		# one made for invoices only (it reads items, totals ...): the report is worth more than its header
		del frappe.local.message_log[messages:]
		spec.letter_head_note = _(
			"Letter Head {0} could not be filled in for a report, so it was left out. It uses fields that only a document such as an invoice has."
		).format(name)
		return None
	if not _has_content(head.get("content")) and not _has_content(head.get("footer")):
		return None
	if head.get("custom_css") and _has_content(head.get("content")):
		head["content"] += f"<style>{head['custom_css']}</style>"
	return {
		"name": name,
		"is_template": is_template,
		"content": _clean_html(head.get("content")) if _has_content(head.get("content")) else "",
		"footer": _clean_html(head.get("footer")) if _has_content(head.get("footer")) else "",
	}


def _hex_to_rgb(color):
	return tuple(int(color[i : i + 2], 16) for i in (1, 3, 5))


def _dark_enough(rgb):
	"""The colour, darkened until white text on it is readable."""
	r, g, b = rgb
	while 0.299 * r + 0.587 * g + 0.114 * b > 140:
		r, g, b = int(r * 0.85), int(g * 0.85), int(b * 0.85)
	return f"#{r:02x}{g:02x}{b:02x}"


def _dominant_colour(head):
	"""The most common saturated colour of the letter head's first image, or None."""
	try:
		from bs4 import BeautifulSoup
		from PIL import Image

		img = BeautifulSoup(head["content"], "html.parser").find("img")
		src = img.get("src") if img else None
		if not src or not src.startswith("data:"):
			return None
		picture = Image.open(io.BytesIO(base64.b64decode(src.split(",", 1)[1]))).convert("RGB")
		picture.thumbnail((64, 64))
		counts = Counter(
			(r // 24 * 24, g // 24 * 24, b // 24 * 24)
			for r, g, b in picture.getdata()
			if max(r, g, b) - min(r, g, b) > 40 and max(r, g, b) > 60
		)
		if not counts:
			return None
		return _dark_enough(counts.most_common(1)[0][0])
	except Exception:
		return None


def _bank_details(company):
	if not frappe.db.exists("DocType", "Bank Account") or not frappe.has_permission("Bank Account", "read"):
		return None
	rows = frappe.get_all(
		"Bank Account",
		filters={"company": company, "is_company_account": 1, "is_default": 1, "disabled": 0},
		fields=["account_name", "bank", "bank_account_no", "iban", "branch_code"],
		limit=1,
	)
	if not rows:
		return None
	meta = frappe.get_meta("Bank Account")
	out = [
		{"label": _(meta.get_label(f)), "value": rows[0].get(f)}
		for f in ("account_name", "bank", "bank_account_no", "iban", "branch_code")
		if rows[0].get(f)
	]
	return out or None


# ---------------------------------------------------------------- data: statement


def _gl_filters(spec, party_name, currency):
	return frappe._dict(
		company=spec.company,
		finance_book=None,
		account=None,
		cost_center=[],
		show_remarks=1,
		from_date=spec.from_date,
		to_date=spec.to_date,
		party_type=spec.party_type,
		party=[spec.party],
		party_name=[party_name] if party_name else None,
		presentation_currency=currency,
		categorize_by="Categorize by Voucher (Consolidated)",
		currency=None,
		project=[],
		show_opening_entries=0,
		include_default_book_entries=0,
		tax_id=frappe.db.get_value(spec.party_type, spec.party, "tax_id"),
		show_net_values_in_party_account=0,
	)


def _company_currency(company):
	return frappe.get_cached_value("Company", company, "default_currency")


def _month_key(value):
	d = getdate(value)
	return (d.year, d.month)


def _statement_data(spec):
	from erpnext import get_company_currency
	from erpnext.accounts.party import get_party_account_currency
	from erpnext.accounts.report.general_ledger.general_ledger import execute

	name_field = "customer_name" if spec.party_type == "Customer" else "supplier_name"
	party_name = frappe.db.get_value(spec.party_type, spec.party, name_field)
	currency = get_party_account_currency(spec.party_type, spec.party, spec.company) or get_company_currency(
		spec.company
	)
	_columns, res = execute(_gl_filters(spec, party_name, currency))
	res = [r for r in res if r]
	if len(res) < 3:
		raise ToolError(_no_entries(spec))
	opening, total, closing = res[0], res[-2], res[-1]
	entries = [r for r in res[1:-2] if r.get("posting_date")]
	if not entries and not flt(closing.get("balance")) and not flt(opening.get("balance")):
		raise ToolError(_no_entries(spec))

	f = _Fmt(currency)
	columns = [
		{"label": _("Date"), "align": "left", "ft": "Date", "width": 11},
		{"label": _("Voucher"), "align": "left", "ft": "Data", "width": 22},
		{"label": _("Details"), "align": "left", "ft": "Data", "width": 34, "wrap": True},
		{"label": _("Debit"), "align": "right", "ft": "Currency", "width": 15},
		{"label": _("Credit"), "align": "right", "ft": "Currency", "width": 15},
		{"label": _("Balance"), "align": "right", "ft": "Currency", "width": 16},
	]

	def blank_row(kind, label, debit, credit, balance, sub=None):
		return {
			"kind": kind,
			"span": 3,
			"cells": [
				_cell(label),
				_cell(""),
				_cell(sub or ""),
				f.amount(debit),
				f.amount(credit),
				f.amount(balance),
			],
		}

	rows = [blank_row("opening", _("Opening balance"), None, None, opening.get("balance"))]
	months = {_month_key(r["posting_date"]) for r in entries}
	run_debit = run_credit = 0.0
	balance = flt(opening.get("balance"))  # running: opening plus the cumulative debit minus credit
	current = None
	for r in entries:
		key = _month_key(r["posting_date"])
		if len(months) > 1 and current is not None and key != current:
			rows.append(_month_row(f, current, run_debit, run_credit, balance))
			run_debit = run_credit = 0.0
		current = key
		run_debit += flt(r.get("debit"))
		run_credit += flt(r.get("credit"))
		balance += flt(r.get("debit")) - flt(r.get("credit"))
		details = r.get("remarks") or ""
		if details.strip().lower() in ("no remarks", "-"):
			details = ""
		if r.get("bill_no"):
			details = (details + " " if details else "") + _("Bill no {0}").format(r["bill_no"])
		rows.append(
			{
				"kind": "row",
				"cells": [
					f.date(r["posting_date"]),
					_cell(f"{r.get('voucher_no') or ''}", sub=r.get("voucher_type") or ""),
					_cell(details, ft="Text"),
					f.amount(r.get("debit"), blank_zero=True),
					f.amount(r.get("credit"), blank_zero=True),
					f.amount(balance),
				],
			}
		)
	if len(months) > 1 and current is not None:
		rows.append(_month_row(f, current, run_debit, run_credit, balance))
	rows.append(blank_row("total", _("Total"), total.get("debit"), total.get("credit"), total.get("balance")))
	rows.append(
		blank_row(
			"closing",
			_("Closing balance"),
			closing.get("debit"),
			closing.get("credit"),
			closing.get("balance"),
		)
	)

	closing_balance = flt(closing.get("balance"))
	owed = (
		_("Dr: the party owes the company") if closing_balance >= 0 else _("Cr: the company owes the party")
	)
	boxes = [
		{
			"label": _("Opening balance"),
			"value": f.money(opening.get("balance")),
			"raw": opening.get("balance"),
		},
		{"label": _("Debits"), "value": f.money(total.get("debit")), "raw": total.get("debit")},
		{"label": _("Credits"), "value": f.money(total.get("credit")), "raw": total.get("credit")},
		{
			"label": _("Closing balance"),
			"value": f.money(closing_balance),
			"raw": closing_balance,
			"note": owed,
		},
	]
	data = {
		"title": _("Statement of Account"),
		"short": _("Statement"),
		"currency": currency,
		"fmt": f,
		"party": _party_block(spec.party_type, spec.party),
		"period": _("{0} to {1}").format(formatdate(spec.from_date), formatdate(spec.to_date)),
		"as_of": spec.to_date,
		"columns": columns,
		"rows": rows,
		"boxes": boxes,
		"figures": {
			"opening": flt(opening.get("balance")),
			"debit": flt(total.get("debit")),
			"credit": flt(total.get("credit")),
			"closing": closing_balance,
			"entries": len(entries),
		},
		"amount_due": closing_balance if spec.party_type == "Customer" and closing_balance > 0 else None,
		"basis": _(
			"General Ledger report for {0} {1} in {2}, {3} to {4}: submitted entries only, "
			"balance is debit minus credit, opening balance is the balance before {3}."
		).format(
			spec.party_type, spec.party, spec.company, formatdate(spec.from_date), formatdate(spec.to_date)
		),
	}
	data["ageing"] = _party_ageing(spec, f)
	return data


def _month_row(f, key, debit, credit, balance):
	label = formatdate(f"{key[0]}-{key[1]:02d}-01", "MMM yyyy")
	return {
		"kind": "sub",
		"span": 3,
		"cells": [
			_cell(_("{0} total").format(label)),
			_cell(""),
			_cell(""),
			f.amount(debit),
			f.amount(credit),
			f.amount(balance),
		],
	}


def _no_entries(spec):
	return _("{0} has no entries in the General Ledger from {1} to {2}").format(
		spec.party, spec.from_date, spec.to_date
	)


# ---------------------------------------------------------------- data: receivables and payables


def _ageing_rows(spec, party=None):
	"""The ERPNext Accounts Receivable / Payable report's rows, for one party or all."""
	if spec.party_type == "Customer":
		from erpnext.accounts.report.accounts_receivable.accounts_receivable import execute
	else:
		from erpnext.accounts.report.accounts_payable.accounts_payable import execute
	filters = frappe._dict(
		company=spec.company,
		report_date=spec.to_date,
		ageing_based_on="Due Date",
		calculate_ageing_with="Report Date",
		range1=30,
		range2=60,
		range3=90,
		range4=120,
		party_type=spec.party_type,
	)
	if party:
		filters.party = [party]
	result = execute(filters)
	return [r for r in (result[1] if len(result) > 1 else []) if isinstance(r, dict)]


def _buckets(rows):
	totals = {key: 0.0 for key, _low, _high in AGING_BUCKETS}
	for r in rows:
		totals[aging_bucket(cint(r.get("age")))] += flt(r.get("outstanding"))
	return totals


def _ageing_strip(totals, f):
	total = sum(totals.values())
	return {
		"labels": [_(BUCKET_LABELS[k]) for k in totals],
		"keys": list(totals),
		"amounts": [f.money(v) for v in totals.values()],
		"raw": list(totals.values()),
		"shares": [round(100 * v / total) if total > 0 and v > 0 else 0 for v in totals.values()],
		"total": f.money(total),
		"total_raw": total,
	}


def _party_ageing(spec, f):
	"""The ageing strip of a statement's party at its to_date, or None when nothing is open."""
	try:
		rows = _ageing_rows(spec, spec.party)
	except Exception:
		frappe.log_error(title="frappe_mcp report_pdf ageing")
		return None
	if not rows:
		return None
	totals = _buckets(rows)
	return _ageing_strip(totals, f) if any(flt(v) for v in totals.values()) else None


def _outstanding_data(spec):
	currency = _company_currency(spec.company)
	f = _Fmt(currency)
	rows_in = _ageing_rows(spec, spec.party)
	if not rows_in:
		raise ToolError(
			_("There is nothing outstanding {0} as of {1}").format(
				_("for {0}").format(spec.party) if spec.party else _("in {0}").format(spec.company),
				spec.to_date,
			)
		)
	kind_label = _("Receivables") if spec.party_type == "Customer" else _("Payables")
	total = sum(flt(r.get("outstanding")) for r in rows_in)
	totals = _buckets(rows_in)
	overdue = sum(v for k, v in totals.items() if k != "not_due")
	truncated = None
	if spec.party:
		columns, rows = _invoice_rows(rows_in, f)
		boxes_extra = {"label": _("Open items"), "value": str(len(rows_in)), "raw": len(rows_in)}
	else:
		columns, rows, count, truncated = _summary_rows(spec, rows_in, f, totals, total)
		boxes_extra = {
			"label": _("Customers") if spec.party_type == "Customer" else _("Suppliers"),
			"value": str(count),
			"raw": count,
		}
	share = f"{round(100 * overdue / total)}% of total" if total > 0 and 0 < overdue <= total else None
	boxes = [
		{"label": _("Total outstanding"), "value": f.money(total), "raw": total},
		{"label": _("Overdue"), "value": f.money(overdue), "raw": overdue, "note": share},
		{"label": _("Not yet due"), "value": f.money(totals["not_due"]), "raw": totals["not_due"]},
		boxes_extra,
	]
	data = {
		"title": _("Outstanding Receivables") if spec.party_type == "Customer" else _("Outstanding Payables"),
		"short": kind_label,
		"currency": currency,
		"fmt": f,
		"party": _party_block(spec.party_type, spec.party) if spec.party else None,
		"scope": None if spec.party else _("All {0}").format(_(spec.party_type + "s").lower()),
		"period": _("As of {0}").format(formatdate(spec.to_date)),
		"as_of": spec.to_date,
		"columns": columns,
		"rows": rows,
		"boxes": boxes,
		"ageing": _ageing_strip(totals, f),
		"truncated": truncated,
		"figures": {
			"outstanding": total,
			"overdue": overdue,
			**{k: v for k, v in totals.items()},
			"rows": len(rows_in),
			"invoices": sum(
				flt(r.get("outstanding"))
				for r in rows_in
				if r.get("voucher_type") in ("Sales Invoice", "Purchase Invoice")
				and flt(r.get("outstanding")) > 0
			),
		},
		"amount_due": total if spec.party and spec.party_type == "Customer" and total > 0 else None,
		"basis": _(
			"{0} report as of {1}, {2} in {3}: submitted documents only, aged by due date "
			"(overdue = days past the due date, not due = due on or after {1}), credit notes and "
			"unallocated payments netted as in the ERPNext report, amounts in {4}."
		).format(
			spec.source,
			formatdate(spec.to_date),
			spec.party or _("all parties"),
			spec.company,
			currency,
		),
	}
	return data


def _sort_date(r):
	return (r.get("due_date") or r.get("posting_date") or getdate("9999-12-31"), str(r.get("voucher_no")))


def _invoice_rows(rows_in, f):
	columns = [
		{"label": _("Voucher"), "align": "left", "ft": "Data", "width": 24},
		{"label": _("Date"), "align": "left", "ft": "Date", "width": 12},
		{"label": _("Due date"), "align": "left", "ft": "Date", "width": 12},
		{"label": _("Days overdue"), "align": "right", "ft": "Int", "width": 11},
		{"label": _("Invoiced"), "align": "right", "ft": "Currency", "width": 15},
		{"label": _("Paid / credited"), "align": "right", "ft": "Currency", "width": 15},
		{"label": _("Outstanding"), "align": "right", "ft": "Currency", "width": 16},
	]
	rows = []
	for r in sorted(rows_in, key=_sort_date):
		age = cint(r.get("age"))
		settled = flt(r.get("paid")) + flt(r.get("credit_note"))
		rows.append(
			{
				"kind": "row",
				"cells": [
					_cell(str(r.get("voucher_no") or ""), sub=r.get("voucher_type")),
					f.date(r.get("posting_date")),
					f.date(r.get("due_date")),
					_cell(str(age) if age > 0 else _("Not due"), age if age > 0 else None, "Int"),
					f.amount(r.get("invoiced"), blank_zero=True),
					f.amount(settled, blank_zero=True),
					f.amount(r.get("outstanding")),
				],
			}
		)
	rows.append(
		{
			"kind": "total",
			"cells": [
				_cell(_("Total")),
				_cell(""),
				_cell(""),
				_cell(""),
				f.amount(sum(flt(r.get("invoiced")) for r in rows_in)),
				f.amount(sum(flt(r.get("paid")) + flt(r.get("credit_note")) for r in rows_in)),
				f.amount(sum(flt(r.get("outstanding")) for r in rows_in)),
			],
		}
	)
	return columns, rows


def _summary_rows(spec, rows_in, f, totals, total):
	"""One row per party with the ageing buckets: the Accounts Receivable Summary layout."""
	parties = {}
	for r in rows_in:
		p = parties.setdefault(
			r.get("party"),
			{
				"name": r.get("customer_name") or r.get("supplier_name"),
				**{k: 0.0 for k in totals},
				"out": 0.0,
			},
		)
		amount = flt(r.get("outstanding"))
		p[aging_bucket(cint(r.get("age")))] += amount
		p["out"] += amount
	label = _("Customer") if spec.party_type == "Customer" else _("Supplier")
	columns = [{"label": label, "align": "left", "ft": "Data", "width": 30, "wrap": True}]
	columns += [
		{"label": _(BUCKET_LABELS[k]), "align": "right", "ft": "Currency", "width": 14} for k in totals
	]
	columns.append({"label": _("Outstanding"), "align": "right", "ft": "Currency", "width": 16})
	ordered = sorted(parties.items(), key=lambda kv: (-kv[1]["out"], str(kv[0])))
	truncated = None
	if len(ordered) > MAX_ROWS:
		truncated = _("Showing the {0} largest of {1}; the totals include all.").format(
			MAX_ROWS, len(ordered)
		)
		ordered = ordered[:MAX_ROWS]
	rows = []
	for party, p in ordered:
		name = p["name"] or party
		rows.append(
			{
				"kind": "row",
				"cells": [
					_cell(name, sub=party if party != name else None),
					*[f.amount(p[k], blank_zero=True) for k in totals],
					f.amount(p["out"]),
				],
			}
		)
	rows.append(
		{
			"kind": "total",
			"cells": [_cell(_("Total")), *[f.amount(totals[k]) for k in totals], f.amount(total)],
		}
	)
	return columns, rows, len(parties), truncated


# ---------------------------------------------------------------- reports: presets, lookup, filters


def _period(spec):
	start = spec.from_date or _year_start(spec.to_date, spec.company)
	return {"company": spec.company, "from_date": str(start), "to_date": str(spec.to_date)}


def _with(**extra):
	return lambda spec: {**_period(spec), **extra}


def _ageing_defaults(spec):
	return {"company": spec.company, "report_date": str(spec.to_date)}


def _analytics(tree, doc_type):
	return _with(tree_type=tree, doc_type=doc_type, value_quantity="Value", range="Monthly")


def _month_year(spec):
	return {
		"company": spec.company,
		"filter_based_on": "Month",
		"month": spec.to_date.month,
		"year": spec.to_date.year,
	}


# preset key: (Report name, side, defaults). The reports are ERPNext's and HRMS's own; a preset is only
# offered when its Report exists on the site, and Payroll only to users with payroll access.
PRESETS = {
	"purchase_register": ("Purchase Register", "Purchase", _period),
	"supplier_ledger_summary": ("Supplier Ledger Summary", "Purchase", _with(party_type="Supplier")),
	"purchase_order_analysis": ("Purchase Order Analysis", "Purchase", _period),
	"purchase_analytics": ("Purchase Analytics", "Purchase", _analytics("Supplier", "Purchase Invoice")),
	"item_wise_purchase_register": ("Item-wise Purchase Register", "Purchase", _period),
	"accounts_payable_summary": ("Accounts Payable Summary", "Purchase", _ageing_defaults),
	"sales_register": ("Sales Register", "Sales", _period),
	"customer_ledger_summary": ("Customer Ledger Summary", "Sales", _with(party_type="Customer")),
	"sales_order_analysis": ("Sales Order Analysis", "Sales", _period),
	"item_wise_sales_register": ("Item-wise Sales Register", "Sales", _period),
	"gross_profit": ("Gross Profit", "Sales", _with(group_by="Invoice")),
	"accounts_receivable_summary": ("Accounts Receivable Summary", "Sales", _ageing_defaults),
	"employee_leave_balance": ("Employee Leave Balance", "HR", _period),
	"monthly_attendance_sheet": ("Monthly Attendance Sheet", "HR", _month_year),
	"employee_advance_summary": ("Employee Advance Summary", "HR", _period),
	"employee_birthday": (
		"Employee Birthday",
		"HR",
		lambda spec: {"company": spec.company, "month": spec.to_date.strftime("%b")},
	),
	"salary_register": ("Salary Register", "Payroll", _period),
}


def available_presets():
	"""{side: [{preset, report, module}]} for the presets whose Report exists and the user may be offered."""
	out = {}
	for key, (report, side, _defaults) in PRESETS.items():
		row = frappe.db.get_value("Report", report, ["module", "disabled"], as_dict=True)
		if not row or row.disabled:
			continue
		if side == "Payroll" and not has_payroll_access():
			continue
		out.setdefault(side, []).append({"preset": key, "report": report, "module": row.module})
	return out


def _find_report(name):
	"""The stored name of a Report, matched case-insensitively as list_reports shows them."""
	if not name or not isinstance(name, str):
		raise ToolError(_("Pass report_name or preset. Use action list to see the reports and presets."))
	wanted = name.strip().lower()
	names = frappe.get_all("Report", filters={"disabled": 0}, pluck="name")
	for n in names:
		if n.lower() == wanted:
			return n
	close = [n for n in names if wanted in n.lower()][:5]
	hint = _(" Did you mean: {0}?").format(", ".join(close)) if close else ""
	raise ToolError(_("Report {0} not found.").format(name) + hint)


def _js_filters(report):
	"""Fieldnames of the filters a Report declares: its Filters table, its form's JS, or its query's %(x)s."""
	names = [f.get("fieldname") for f in report.get("filters") or [] if f.get("fieldname")]
	js = report.javascript or ""
	if not js and report.is_standard == "Yes" and report.module:
		try:
			import os

			from frappe import scrub
			from frappe.modules import get_module_path

			path = os.path.join(
				get_module_path(report.module), "report", scrub(report.name), scrub(report.name) + ".js"
			)
			with open(path, encoding="utf-8") as fh:
				js = fh.read()
		except Exception:
			js = ""
	names += re.findall(r"fieldname\s*:\s*[\"']([A-Za-z0-9_]+)[\"']", js)
	if report.report_type == "Query Report":
		names += re.findall(r"%\((\w+)\)s", report.query or "")
	return set(names)


def _declared_defaults(spec, report):
	"""Common filters the report declares and the user did not give: company, dates, financial year."""
	declared = _js_filters(report)
	start = spec.from_date or _year_start(spec.to_date, spec.company)
	candidates = {
		"company": spec.company,
		"from_date": str(start),
		"to_date": str(spec.to_date),
		"report_date": str(spec.to_date),
		"as_on_date": str(spec.to_date),
		"period_start_date": str(start),
		"period_end_date": str(spec.to_date),
	}
	try:
		from erpnext.accounts.utils import get_fiscal_year

		fy = get_fiscal_year(spec.to_date, company=spec.company)[0]
		candidates.update(from_fiscal_year=fy, to_fiscal_year=fy, fiscal_year=fy)
	except Exception:
		pass
	return {k: v for k, v in candidates.items() if k in declared}


def _resolve_report(spec, report_name, filters, preset=None):
	from frappe_mcp.tools import _check_report_filters, _report_allowed

	preset_filters = {}
	if preset:
		if preset not in PRESETS:
			raise ToolError(_("preset must be one of: {0}").format(", ".join(PRESETS)))
		name, side, defaults = PRESETS[preset]
		if not frappe.db.exists("Report", name):
			raise ToolError(_("This site has no {0} report").format(name))
		if side == "Payroll" and not has_payroll_access():
			check_doctype("Salary Slip")  # the standard payroll refusal
		preset_filters = defaults(spec)
		spec.preset = preset
	else:
		name = _find_report(report_name)
	report = frappe.get_doc("Report", name)
	if report.disabled:
		raise ToolError(_("Report {0} is disabled").format(name))
	row = frappe._dict(name=name, ref_doctype=report.ref_doctype, prepared_report=report.prepared_report)
	if error := _report_allowed(row):
		raise ToolError(error)
	check_doctype(report.ref_doctype)
	parsed = parse_json_container(filters) if isinstance(filters, str) else filters
	if isinstance(filters, str) and parsed is None and filters.strip():
		raise ToolError(_("filters must be a JSON object"))
	given = _check_report_filters(parsed or None)
	spec.report_name = name
	spec.report_type = report.report_type
	spec.given_filters = given
	merged = dict(preset_filters)
	if report.report_type != "Report Builder":
		merged = {**_declared_defaults(spec, report), **merged}
	merged.update(given)
	spec.filters = merged
	spec.source = name


def list_available(search=None, app=None, module=None):
	"""The reports this user can run, grouped by app and module, and the presets on offer."""
	from frappe_mcp.tools import list_reports

	listed = list_reports(search=search, module=module, app=app)
	apps = {}
	for m in frappe.get_all("Module Def", fields=["name", "app_name"]):
		apps[m.name] = m.app_name or "custom"
	presets = available_presets()
	preset_of = {PRESETS[p["preset"]][0]: p["preset"] for items in presets.values() for p in items}
	grouped = {}
	for r in listed["reports"]:
		entry = {"report": r["name"], "type": r["report_type"]}
		if r["name"] in preset_of:
			entry["preset"] = preset_of[r["name"]]
		grouped.setdefault(apps.get(r.get("module"), "custom"), {}).setdefault(
			r.get("module") or "-", []
		).append(entry)
	return {
		"presets": presets,
		"reports": grouped,
		"truncated": listed["truncated"],
		"note": _(
			"Any report listed can be made with kind report and its report_name; presets are shortcuts "
			"with sensible default filters."
		),
	}


# ---------------------------------------------------------------- data: any report


def _plain_text(value):
	"""A report's text cell without markup: reports often return links and HTML-escaped names."""
	import html

	text = str(value)
	if "<" in text or "&" in text:
		text = html.unescape(frappe.utils.strip_html(text))
	return text


def _cell_for(f, column, value, row, company_currency):
	ft = column.get("fieldtype") or "Data"
	if value is None or value == "":
		return _cell("", None, ft)
	if ft == "Currency":
		cur = column.get("options")
		cur = row.get(cur) if cur and not frappe.db.exists("Currency", cur) else cur
		shown = fmt_money(flt(value), f.precision, cur if cur and cur != company_currency else None)
		return _cell(shown, flt(value), ft)
	if ft in ("Float", "Percent"):
		text = fmt_money(flt(value), None)
		text = (
			text.rstrip("0").rstrip(".")
			if "." in text and ft == "Float" and not text.endswith(".00")
			else text
		)
		return _cell(f"{text}%" if ft == "Percent" else text, flt(value), ft)
	if ft == "Int":
		return _cell(fmt_money(cint(value), 0), cint(value), ft)
	if ft == "Date":
		try:
			return _cell(formatdate(value), getdate(value), ft)
		except Exception:
			return _cell(_plain_text(value), None, "Data")
	if ft == "Datetime":
		try:
			return _cell(format_datetime(value), get_datetime(value), ft)
		except Exception:
			return _cell(_plain_text(value), None, "Data")
	if ft == "Check":
		return _cell("\u2713" if cint(value) else "", None, "Data")
	return _cell(_plain_text(value), None, "Data")


def _builder_result(spec):
	"""A Report Builder report: its saved columns, filters and sort over its DocType, as the user."""
	report = frappe.get_doc("Report", spec.report_name)
	config = json.loads(report.json or "{}")
	doctype = report.ref_doctype
	cols = [c for c in config.get("columns") or [] if isinstance(c, list | tuple) and len(c) >= 2]
	if not cols:
		cols = [["name", doctype]]
	filters = [
		list(f[:4]) for f in config.get("filters") or [] if isinstance(f, list | tuple) and len(f) >= 4
	]
	for field, value in (spec.given_filters or {}).items():
		if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str):
			filters.append([doctype, field, value[0], value[1]])
		else:
			filters.append([doctype, field, "=", value])
	fields, columns = [], []
	for i, (fieldname, dt) in enumerate(cols):
		meta = frappe.get_meta(dt)
		df = meta.get_field(fieldname)
		fieldtype = (
			df.fieldtype if df else {"creation": "Datetime", "modified": "Datetime"}.get(fieldname, "Data")
		)
		if fieldtype in ("Table", "Table MultiSelect", "Text Editor", "HTML Editor", "Markdown Editor"):
			fieldtype = "Data"
		fields.append(f"`tab{dt}`.`{fieldname}` as `c{i}`")
		columns.append(
			{
				"fieldname": f"c{i}",
				"label": _(df.label if df else fieldname.replace("_", " ").title()),
				"fieldtype": fieldtype,
				"options": df.options if df and df.fieldtype == "Currency" else None,
			}
		)
	order = None
	sort = config.get("sort_by") or ""
	if "." in sort:
		sort_dt, sort_field = sort.rsplit(".", 1)
		if frappe.get_meta(sort_dt).get_field(sort_field) or sort_field in ("name", "creation", "modified"):
			order = f"`tab{sort_dt}`.`{sort_field}` {'asc' if config.get('sort_order') == 'asc' else 'desc'}"
	rows = frappe.get_list(
		doctype,
		fields=fields,
		filters=filters,
		order_by=order,
		limit_page_length=MAX_ROWS + 1,
	)
	return {
		"columns": columns,
		"result": rows,
		"add_total_row": cint(config.get("add_total_row")),
		"truncated_at": MAX_ROWS if len(rows) > MAX_ROWS else None,
	}


def _width(fieldtype, px):
	"""Relative width of a report column: its own width hint, kept between sensible limits."""
	floors = {"Currency": 12, "Float": 9, "Int": 7, "Percent": 8, "Date": 11, "Datetime": 15}
	floor = floors.get(fieldtype, 24 if fieldtype in ("Text", "Small Text", "Long Text") else 14)
	return max(floor, min(34, round(px / 6) if px else 16))


def _report_data(spec):
	from frappe.desk.query_report import get_column_as_dict, run

	from frappe_mcp import report_defaults

	if spec.get("report_type") == "Report Builder":
		result = _builder_result(spec)
		filters = spec.filters or {}
	else:
		filters = report_defaults.fill(spec.report_name, spec.filters or {})
		try:
			result = (
				run(
					spec.report_name,
					filters=json.dumps(filters, default=str),
					ignore_prepared_report=True,
					are_default_filters=not spec.given_filters and not spec.get("preset"),
				)
				or {}
			)
		except frappe.ValidationError as e:
			# the report's own message (a missing filter): say it so the assistant can ask the user
			raise ToolError(
				_("{0} could not run: {1}").format(spec.report_name, frappe.utils.strip_html(str(e)))
			) from None
		except (KeyError, TypeError, AttributeError):
			frappe.log_error(title=f"frappe_mcp report_pdf {spec.report_name}")
			raise ToolError(
				_(
					"{0} failed with the filters given ({1}): it needs a filter its form normally fills in. "
					"Ask the user for it (company, the period, and any other filter the report shows in ERPNext)."
				).format(spec.report_name, ", ".join(sorted(filters)) or _("none"))
			) from None
	columns = [get_column_as_dict(c) for c in result.get("columns") or []]
	names = [c.get("fieldname") for c in columns]
	rows_in = []
	for row in result.get("result") or []:
		if isinstance(row, list | tuple):
			row = dict(zip(names, row, strict=False))
		if isinstance(row, dict):
			rows_in.append(row)
	if not rows_in:
		raise ToolError(_("{0} returned no rows for these filters").format(spec.report_name))

	total_rows = len(rows_in)
	truncated = None
	if total_rows > MAX_ROWS:
		rows_in = rows_in[:MAX_ROWS]
		truncated = _("Showing the first {0} of {1} rows.").format(MAX_ROWS, total_rows)

	keep = [
		c
		for c in columns
		if c.get("fieldname")
		and not c.get("hidden")
		and any(r.get(c["fieldname"]) not in (None, "") for r in rows_in)
	]
	company_currency = _company_currency(spec.company)
	f = _Fmt(company_currency)
	out_columns = []
	for c in keep:
		ft = c.get("fieldtype") or "Data"
		out_columns.append(
			{
				"label": _(c.get("label") or c["fieldname"]),
				"align": "right" if ft in NUMERIC else "left",
				"ft": ft,
				"width": _width(ft, cint(c.get("width"))),
				"wrap": ft not in NUMERIC and ft != "Date",
			}
		)
	rows = [
		{
			"kind": "row",
			"indent": min(cint(r.get("indent")), 6),
			"cells": [_cell_for(f, c, r.get(c["fieldname"]), r, company_currency) for c in keep],
		}
		for r in rows_in
	]
	if result.get("add_total_row") and keep:
		cells = []
		for i, c in enumerate(keep):
			if c.get("fieldtype") in NUMERIC and c.get("fieldtype") != "Percent":
				cells.append(
					_cell_for(f, c, sum(flt(r.get(c["fieldname"])) for r in rows_in), {}, company_currency)
				)
			else:
				cells.append(_cell(_("Total") if i == 0 else ""))
		rows.append({"kind": "total", "cells": cells})

	boxes = []
	for item in (result.get("report_summary") or [])[:5]:
		if not isinstance(item, dict) or item.get("value") is None:
			continue
		value = item["value"]
		if item.get("datatype") == "Currency":
			text = fmt_money(flt(value), f.precision)
		elif isinstance(value, int | float):
			text = (
				fmt_money(flt(value), None).rstrip("0").rstrip(".")
				if isinstance(value, float)
				else str(value)
			)
		else:
			text = str(value)
		boxes.append({"label": item.get("label") or "", "value": text, "raw": value})

	pretty = [f"{k.replace('_', ' ').title()}: {v}" for k, v in filters.items() if v not in (None, "", [])]
	if any(c.get("fieldtype") == "Currency" for c in keep):
		currency = company_currency
	else:
		currency = None
	return {
		"title": spec.report_name,
		"short": spec.report_name,
		"currency": currency,
		"fmt": f,
		"party": None,
		"period": " | ".join(pretty[:8]),
		"as_of": spec.to_date,
		"columns": out_columns,
		"rows": rows,
		"boxes": boxes,
		"ageing": None,
		"truncated": truncated,
		"figures": {"rows": total_rows},
		"amount_due": None,
		"auto_landscape": len(out_columns) > 7,
		"basis": _(
			"{0} report with the filters shown, run as {1}: the rows are exactly the report's."
		).format(spec.report_name, frappe.session.user),
	}


# ---------------------------------------------------------------- build


def build_data(spec):
	"""The rows and totals every file is made from."""
	if spec.kind == "statement":
		data = _statement_data(spec)
	elif spec.kind in ("receivables", "payables"):
		data = _outstanding_data(spec)
	else:
		data = _report_data(spec)
	data["company"] = _company_block(spec.company)
	data["company_name"] = spec.company
	data["generated"] = format_datetime(now_datetime())
	data["orientation"] = spec.orientation or ("Landscape" if data.get("auto_landscape") else "Portrait")
	return data


def _context(spec, data):
	head = _letter_head(spec) if spec.format == "pdf" else None
	accent = spec.accent
	if spec.style == "premium" and not accent:
		accent = (_dominant_colour(head) if head else None) or NEUTRAL_ACCENT
	elif spec.style == "professional":
		accent = PROFESSIONAL_ACCENT
	ctx = dict(data)
	ctx.update(
		style=spec.style,
		accent=accent or PROFESSIONAL_ACCENT,
		letter_head=head,
		bank=_bank_details(spec.company) if spec.style == "premium" and data.get("amount_due") else None,
		kind=spec.kind,
		fonts='"Noto Sans", "Helvetica Neue", Helvetica, Arial, "DejaVu Sans", sans-serif',
		margin_top="8mm" if head else "14mm",
	)
	total = sum(c.get("width") or 14 for c in data["columns"]) or 1
	ctx["columns"] = [{**c, "pct": round(100 * (c.get("width") or 14) / total, 1)} for c in data["columns"]]
	ctx["dense"] = 2 if len(data["columns"]) > 16 else 1 if len(data["columns"]) > 9 else 0
	ctx["fmt_due"] = data["fmt"].money(data["amount_due"]) if data.get("amount_due") else ""
	ctx.pop("fmt", None)
	return ctx


def _render(template, ctx):
	return frappe.render_template(TEMPLATES + template, ctx)


def _pdf(spec, data):
	from frappe.utils.pdf import get_pdf

	ctx = _context(spec, data)
	spec.letter_head_used = ctx["letter_head"]["name"] if ctx["letter_head"] else None
	spec.accent_used = ctx["accent"]
	if (
		spec.style == "standard"
		and spec.kind in ("statement", "receivables")
		and spec.party_type == "Customer"
		# ERPNext's own statement leaves a template letter head unfilled (v15) or fills it as an invoice (v16)
		and not (ctx["letter_head"] and ctx["letter_head"]["is_template"])
	):
		if spec.party:
			return _standard_pdf(spec, ctx)
	html = _render("standard.html" if spec.style == "standard" else "modern.html", ctx)
	return get_pdf(html, _pdf_options(data["orientation"], ctx))


def _pdf_options(orientation, ctx):
	# margin-top is only honoured with a letter head: without one Frappe forces 15mm
	return {
		"orientation": orientation,
		"margin-bottom": "16mm",
		"margin-left": "13mm",
		"margin-right": "13mm",
	}


def _standard_pdf(spec, ctx):
	"""ERPNext's own Process Statement Of Accounts templates, filled in memory and never saved."""
	if not frappe.db.exists("DocType", "Process Statement Of Accounts"):
		html = _render("standard.html", ctx)
		from frappe.utils.pdf import get_pdf

		return get_pdf(html, _pdf_options(ctx["orientation"], ctx))
	from erpnext.accounts.doctype.process_statement_of_accounts.process_statement_of_accounts import (
		get_report_pdf,
	)
	from frappe.utils.pdf import get_pdf

	doc = frappe.new_doc("Process Statement Of Accounts")
	doc.update(
		{
			"company": spec.company,
			"report": "General Ledger" if spec.kind == "statement" else "Accounts Receivable",
			"from_date": spec.from_date or spec.to_date,
			"to_date": spec.to_date,
			"posting_date": spec.to_date,
			"letter_head": ctx["letter_head"]["name"] if ctx["letter_head"] else None,
			"orientation": ctx["orientation"],
			"include_ageing": 1,
			"ageing_based_on": "Due Date",
			"categorize_by": "Categorize by Voucher (Consolidated)",
		}
	)
	doc.append(
		"customers",
		{
			"customer": spec.party,
			"customer_name": frappe.db.get_value("Customer", spec.party, "customer_name"),
		},
	)
	try:
		pdf = get_report_pdf(doc)
	except OSError:
		# ERPNext's template links stylesheets by URL; when the site cannot fetch them (no reachable host,
		# a proxy in the way) the same table is made from our own plain template instead
		return get_pdf(_render("standard.html", ctx), _pdf_options(ctx["orientation"], ctx))
	if not pdf:
		raise ToolError(_no_entries(spec))
	return pdf


# ---------------------------------------------------------------- xlsx


def _xlsx(spec, data):
	"""The same rows and totals as the PDF, as a workbook: real dates, numbers with a number format."""
	from openpyxl import Workbook
	from openpyxl.styles import Alignment, Font, PatternFill
	from openpyxl.utils import get_column_letter

	head_colour = (spec.accent or NEUTRAL_ACCENT).lstrip("#") if spec.style == "premium" else "1F2937"
	bold = Font(bold=True)
	head_font = Font(bold=True, color="FFFFFF")
	head_fill = PatternFill("solid", fgColor=head_colour)
	f = data["fmt"]
	number_format = "#,##0" + ("." + "0" * f.precision if f.precision else "")

	wb = Workbook()
	ws = wb.active
	ws.title = (data["short"] or "Report")[:31].replace("/", "-").replace("\\", "-")
	ws.append([data["title"]])
	ws["A1"].font = Font(bold=True, size=14)
	ws.append([_("Company"), data["company"]["name"]])
	if data.get("party"):
		party = data["party"]
		ws.append([party["label"], party["name"] + (f" ({party['id']})" if party.get("id") else "")])
		for t in party["tax"]:
			ws.append([t["label"], t["value"]])
	elif data.get("scope"):
		ws.append([_("Scope"), data["scope"]])
	ws.append([_("Period"), data["period"]])
	ws.append([_("Report"), spec.source])
	if data.get("currency"):
		ws.append([_("Currency"), data["currency"]])
	ws.append([_("Generated"), data["generated"]])
	for row in ws.iter_rows(min_row=2, max_row=ws.max_row, max_col=1):
		row[0].font = bold
	ws.append([])

	header_row = ws.max_row + 1
	currency_note = f" ({data['currency']})" if data.get("currency") else ""
	ws.append([c["label"] + (currency_note if c["ft"] == "Currency" else "") for c in data["columns"]])
	for cell in ws[header_row]:
		cell.font, cell.fill = head_font, head_fill
		cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

	for r in data["rows"]:
		values = []
		for cell in r["cells"]:
			raw = cell["raw"]
			if raw is None:
				text = cell["v"]
				values.append(f"{text} - {cell['sub']}" if cell.get("sub") and text else text or None)
			else:
				values.append(raw)
		ws.append(values)
		row_cells = ws[ws.max_row]
		for c, cell, x in zip(data["columns"], r["cells"], row_cells, strict=False):
			if cell["raw"] is None:
				continue
			if c["ft"] == "Date" or cell["ft"] == "Date":
				x.number_format = "dd-mmm-yyyy"
			elif cell["ft"] == "Datetime":
				x.number_format = "dd-mmm-yyyy hh:mm"
			elif cell["ft"] == "Currency":
				x.number_format = number_format
			elif cell["ft"] == "Int":
				x.number_format = "#,##0"
			elif cell["ft"] in ("Float", "Percent"):
				x.number_format = "#,##0.00"
		if r["kind"] in ("opening", "total", "closing", "sub"):
			for x in row_cells:
				x.font = bold
	last = ws.max_row
	ws.freeze_panes = ws.cell(row=header_row + 1, column=1)
	ws.auto_filter.ref = f"A{header_row}:{get_column_letter(len(data['columns']))}{last}"
	for i, c in enumerate(data["columns"], 1):
		longest = max(
			[len(str(c["label"]))]
			+ [len(str(ws.cell(row=n, column=i).value or "")) for n in range(header_row + 1, last + 1)]
		)
		ws.column_dimensions[get_column_letter(i)].width = min(max(12, longest + 2), 50)
	if data.get("truncated"):
		ws.append([])
		ws.append([data["truncated"]])

	if data.get("ageing"):
		ageing = wb.create_sheet(_("Ageing"))
		ageing.append([_("Bucket (days overdue)"), _("Outstanding") + currency_note, _("Share %")])
		for cell in ageing[1]:
			cell.font, cell.fill = head_font, head_fill
		strip = data["ageing"]
		for label, raw, share in zip(strip["labels"], strip["raw"], strip["shares"], strict=True):
			ageing.append([label, raw, share / 100])
		ageing.append([_("Total"), strip["total_raw"], None])
		for x in ageing[ageing.max_row]:
			x.font = bold
		for n in range(2, ageing.max_row + 1):
			ageing.cell(row=n, column=2).number_format = number_format
			ageing.cell(row=n, column=3).number_format = "0%"
		ageing.column_dimensions["A"].width = 24
		ageing.column_dimensions["B"].width = 20
		ageing.column_dimensions["C"].width = 10

	stream = io.BytesIO()
	wb.save(stream)
	return stream.getvalue()


# ---------------------------------------------------------------- entry points


def build(spec):
	"""(file bytes, meta) for checked arguments."""
	data = build_data(spec)
	content = _xlsx(spec, data) if spec.format == "xlsx" else _pdf(spec, data)
	return content, _meta(spec, data)


def build_files(spec, formats):
	"""([{fname, fcontent}], meta, data) with every format made from the same rows and totals."""
	data = build_data(spec)
	files = []
	for fmt in formats:
		spec.format = fmt
		content = _xlsx(spec, data) if fmt == "xlsx" else _pdf(spec, data)
		files.append({"fname": _filename(spec, data), "fcontent": content})
	return files, _meta(spec, data), data


def _safe(text):
	return "".join(c for c in str(text) if c.isalnum() or c in " -_.").strip() or "Report"


def _filename(spec, data):
	who = data["party"]["name"] if data.get("party") else data.get("scope") or spec.company
	if spec.kind == "report":
		who = spec.company
	return f"{_safe(data['short'])} - {_safe(who)} - {spec.to_date}.{spec.format}"


def _headline(spec, data):
	"""The one to three figures worth saying in a sentence."""
	boxes = data.get("boxes") or []
	if spec.kind == "statement" and boxes:
		return [{"label": boxes[-1]["label"], "value": boxes[-1]["value"]}]
	if spec.kind in ("receivables", "payables") and len(boxes) > 1:
		return [{"label": b["label"], "value": b["value"]} for b in boxes[:2]]
	return [{"label": _("Rows"), "value": str((data.get("figures") or {}).get("rows", ""))}]


def _meta(spec, data):
	return {
		"kind": spec.kind,
		"style": spec.style,
		"format": spec.format,
		"title": data["title"],
		"company": spec.company,
		"party": data["party"]["name"] if data.get("party") else None,
		"party_id": spec.get("party"),
		"period": data["period"],
		"orientation": data["orientation"],
		"letter_head": spec.get("letter_head_used"),
		**({"letter_head_note": spec.letter_head_note} if spec.get("letter_head_note") else {}),
		"accent": spec.get("accent_used") if spec.style == "premium" else None,
		"currency": data.get("currency"),
		"figures": data.get("figures"),
		"headline": _headline(spec, data),
		"filename": _filename(spec, data),
	}


def download_path(spec) -> str:
	query = {"kind": spec.kind, "style": spec.style, "format": spec.format, "company": spec.company}
	choice = spec.letter_head_choice
	query["letter_head"] = "1" if choice is True else "0" if choice is False else choice
	if spec.orientation:
		query["orientation"] = spec.orientation
	if spec.accent and spec.style == "premium":
		query["accent"] = spec.accent
	if spec.kind == "report":
		query["report_name"] = spec.report_name
		if spec.filters:
			query["filters"] = json.dumps(spec.filters, default=str)
	else:
		query["to_date"] = str(spec.to_date)
		if spec.kind == "statement":
			query["from_date"] = str(spec.from_date)
		if spec.party:
			query["party_type"] = spec.party_type
			query["party"] = spec.party
	return "/api/method/frappe_mcp.report_pdf.download?" + urlencode(query)


@frappe.whitelist(methods=["GET"])
def download(
	kind=None,
	style=None,
	format=None,
	letter_head=None,
	accent=None,
	orientation=None,
	customer=None,
	supplier=None,
	company=None,
	from_date=None,
	to_date=None,
	report_name=None,
	filters=None,
	party_type=None,
	party=None,
	preset=None,
):
	"""The file itself, for the signed-in user (the crenyaMCP app downloads it)."""
	from frappe_mcp.api import _check_access, _Denied

	try:
		_check_access(get_settings(), frappe.session.user)
	except _Denied as e:
		frappe.throw(e.message, frappe.PermissionError)
	if frappe.session.user == "Guest":
		frappe.throw(_("Sign in first"), frappe.PermissionError)
	try:
		spec = resolve(
			kind,
			style,
			format,
			letter_head,
			accent,
			orientation,
			customer,
			supplier,
			company,
			from_date,
			to_date,
			report_name,
			filters,
			party_type,
			party,
			preset,
		)
		content, meta = build(spec)
	except ToolError as e:
		frappe.throw(str(e), frappe.ValidationError)
	frappe.local.response.filename = meta["filename"]
	frappe.local.response.filecontent = content
	frappe.local.response.type = "pdf" if spec.format == "pdf" else "download"


def report_pdf(
	*,
	kind=None,
	action=None,
	search=None,
	app=None,
	module=None,
	style=None,
	format=None,
	letter_head=None,
	accent=None,
	orientation=None,
	customer=None,
	supplier=None,
	company=None,
	from_date=None,
	to_date=None,
	report_name=None,
	filters=None,
	party_type=None,
	party=None,
	preset=None,
):
	"""Check the arguments, build the file once so a problem shows now, and return its download link."""
	if action == "list":
		return jsonable(list_available(search, app, module))
	if action not in (None, "make"):
		raise ToolError(_("action must be make or list"))
	spec = resolve(
		kind,
		style,
		format,
		letter_head,
		accent,
		orientation,
		customer,
		supplier,
		company,
		from_date,
		to_date,
		report_name,
		filters,
		party_type,
		party,
		preset,
	)
	_content, meta = build(spec)
	meta["download"] = download_path(spec)
	return jsonable(meta)


_LETTER_HEAD = {
	"type": ["boolean", "string"],
	"description": (
		"true (default): the company's letter head, else the site's default; false: none (the "
		"professional and premium styles then print their own company header); or a Letter Head name"
	),
}

REPORT_FILE_TOOLS = {
	"report_pdf": {
		"func": report_pdf,
		"requires": ["Report"],
		"annotations": READ_ANNOTATIONS,
		"title": "Report as PDF or Excel",
		"description": (
			"Any statement or report as a polished PDF, or an Excel file with format 'xlsx', built from the "
			"same ERPNext reports the desk runs so every figure matches. Kinds: statement (one party of any "
			"Party Type on the site: Customer, Supplier, Employee, Shareholder, ...: opening balance, every "
			"entry with running balance, closing; pass party_type and party, or customer / supplier), "
			"receivables (one customer's open invoices with days overdue, or all customers one row each "
			"with ageing), payables (the same for suppliers), report (ANY report the user may run: "
			"report_name and filters, any app, Query, Script or Report Builder; or a preset). Presets are "
			"shortcuts with sensible default filters (sales, purchase, HR; payroll only for users with "
			"payroll access): call with action 'list' to see the presets and every report available, "
			"grouped by app and module, and offer them. Styles: standard (ERPNext's own look), professional "
			"(clean modern, the default) or premium (accent colour, header band, signature line, bank "
			"details when the company has a default bank account). Checks the file can be made, then "
			"returns a download link (a path on this site). If a report needs a filter the user has not "
			"given, the error says so: ask the user."
		),
		"inputSchema": schema(
			{
				"action": {
					"type": "string",
					"enum": ["make", "list"],
					"description": "make (default) builds a file; list shows presets and available reports",
				},
				"kind": {"type": "string", "enum": list(KINDS), "description": "Required to make a file"},
				"style": {"type": "string", "enum": list(STYLES), "description": "Default professional"},
				"format": {"type": "string", "enum": list(FORMATS), "description": "Default pdf"},
				"letter_head": _LETTER_HEAD,
				"accent": {"type": "string", "description": "Premium accent colour as hex, e.g. #0f766e"},
				"orientation": {
					"type": "string",
					"enum": list(ORIENTATIONS),
					"description": "Default Portrait (Landscape for wide reports)",
				},
				"party_type": {
					"type": "string",
					"description": "statement: a Party Type, e.g. Customer, Supplier, Employee",
				},
				"party": {"type": "string", "description": "statement: the party's ID"},
				"customer": {
					"type": "string",
					"description": "Shorthand: statement of, or receivables of, one customer",
				},
				"supplier": {
					"type": "string",
					"description": "Shorthand: statement of, or payables of, one supplier",
				},
				"company": {"type": "string", "description": "Default: the user's default company"},
				"from_date": {
					"type": "string",
					"description": "Statement / report start, YYYY-MM-DD; default start of the financial year",
				},
				"to_date": {
					"type": "string",
					"description": "Statement / report end, or outstanding as of, YYYY-MM-DD; default today",
				},
				"report_name": {
					"type": "string",
					"description": "kind=report: a report's name (any case), e.g. Gross Profit",
				},
				"preset": {
					"type": "string",
					"description": "kind=report: a preset from action list, e.g. purchase_register",
				},
				"filters": {
					"type": "object",
					"description": "kind=report: the report's filters {fieldname: value}",
				},
				"search": {"type": "string", "description": "action list: part of a report's name"},
				"app": {"type": "string", "description": "action list: only this app's reports"},
				"module": {"type": "string", "description": "action list: only this module's reports"},
			},
		),
	},
}
