"""Personal data masked before it reaches the language model, and unmasked on the way back.

When masking is on for a request, every tool result has the names of customers, suppliers, leads,
contacts and employees, and email addresses, phone numbers, tax IDs (GSTIN, PAN, VAT, TRN), addresses
and bank account numbers replaced by stable codes such as `Customer~K7Q2MX`. The same value always
gets the same code on this site (a keyed hash, so a code reveals nothing), so the model can still
count, group, compare and refer to a party across questions. Codes the model sends back in tool
arguments are turned into the real values before the tool runs, so searches, filters and documents
use the real data.

The code -> value table of one answer travels in the result's `_meta` (key `crenya/masked`), which
an MCP client keeps for showing the answer to the user and does not send to the model. Masking is
switched in MCP Settings: Off, When the client asks (header `X-MCP-Mask: 1`), or Always.

Masking works on the fields that hold such data, on any other text in the same answer that repeats
a value already masked, and on the name of any customer, supplier, lead or employee of the site
wherever it appears (remarks, comments, notes, descriptions). A person who is none of these (a
contact's name typed into a note) can still pass through.

What the user types never passes through a tool, so a client that hides personal data sends it to the
site first (JSON-RPC method `crenya/mask_text`, see mask_texts()) and gives the model the masked text.
"""

import hashlib
import hmac
import re
import string
import time
from bisect import bisect_left

import frappe

META_KEY = "crenya/masked"
HEADER = "X-MCP-Mask"
CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_LEN = 6
KINDS = ("Customer", "Supplier", "Lead", "Person", "Employee", "Email", "Phone", "TaxID", "Address", "Bank")
CODE_RE = re.compile(r"\b(" + "|".join(KINDS) + r")~([" + CODE_CHARS + r"]{" + str(CODE_LEN) + r"})\b")
CACHE_PREFIX = "frappe_mcp:mask:"

# field name -> kind of value it holds (exact names, as tools return them)
FIELD_KINDS = {
	"customer": "Customer",
	"customer_name": "Customer",
	"customer_title": "Customer",
	"supplier": "Supplier",
	"supplier_name": "Supplier",
	"supplier_title": "Supplier",
	"lead_name": "Lead",
	"company_name_lead": "Lead",
	"party": "Person",
	"party_name": "Person",
	"party_title": "Person",
	"party_full_name": "Person",
	"paid_from_party_name": "Person",
	"paid_to_party_name": "Person",
	"contact_person": "Person",
	"contact_display": "Person",
	"contact_name": "Person",
	"full_name": "Person",
	"first_name": "Person",
	"middle_name": "Person",
	"last_name": "Person",
	"employee_name": "Employee",
	"employee_title": "Employee",
	"approver_name": "Employee",
	"leave_approver_name": "Employee",
	"email": "Email",
	"email_id": "Email",
	"contact_email": "Email",
	"personal_email": "Email",
	"company_email": "Email",
	"prefered_email": "Email",
	"user_id": "Email",
	"phone": "Phone",
	"phone_no": "Phone",
	"mobile_no": "Phone",
	"contact_mobile": "Phone",
	"contact_phone": "Phone",
	"cell_number": "Phone",
	"tax_id": "TaxID",
	"gstin": "TaxID",
	"gst_number": "TaxID",
	"customer_gstin": "TaxID",
	"supplier_gstin": "TaxID",
	"billing_address_gstin": "TaxID",
	"pan": "TaxID",
	"pan_number": "TaxID",
	"vat_number": "TaxID",
	"trn": "TaxID",
	"address_display": "Address",
	"address_line1": "Address",
	"address_line2": "Address",
	"shipping_address": "Address",
	"customer_address": "Address",
	"supplier_address": "Address",
	"current_address": "Address",
	"permanent_address": "Address",
	"bank_account_no": "Bank",
	"iban": "Bank",
	"bank_ac_no": "Bank",
}
# a party_type next to `party` says what the party is
PARTY_KINDS = {"Customer": "Customer", "Supplier": "Supplier", "Employee": "Employee"}
# patterns masked anywhere in text, whatever the field
EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
GSTIN_RE = re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b")
# values that are not personal however the field is named
KEEP = {"", "Administrator", "Guest", "All", "None", "System"}


def wanted(settings):
	"""Whether this request is masked: the site's setting, and the client's header."""
	# empty on sites upgraded from before the setting existed: the default, which only acts on request
	mode = (settings.get("mask_personal_data") or "When the client asks") if settings else "Off"
	if mode == "Always":
		return True
	if mode == "When the client asks":
		request = getattr(frappe.local, "request", None)
		return bool(request and request.headers.get(HEADER) in ("1", "true", "yes"))
	return False


def _secret():
	return (frappe.local.conf.get("encryption_key") or frappe.local.site or "frappe_mcp").encode()


def code_for(kind, value):
	digest = hmac.new(_secret(), f"{kind}\x00{value}".encode(), hashlib.sha256).digest()
	n = int.from_bytes(digest[:8], "big")
	chars = []
	for _ in range(CODE_LEN):
		n, r = divmod(n, len(CODE_CHARS))
		chars.append(CODE_CHARS[r])
	return f"{kind}~{''.join(chars)}"


def _distinctive(value):
	return "@" in value or (
		len(value) >= 6 and (" " in value or len(value) >= 8 or any(c.isdigit() for c in value))
	)


# Names of the site's parties, looked for in any text. Kept in the worker's memory per site, since a
# big site has tens of thousands and the cache would send them all on every request.
DIRECTORY_SECONDS = 3600
DIRECTORY_MAX = 200_000  # a site with more parties than this is masked by field only
DIRECTORY_SOURCES = (
	("Customer", "Customer", ("name", "customer_name")),
	("Supplier", "Supplier", ("name", "supplier_name")),
	("Lead", "Lead", ("lead_name", "company_name")),
	("Employee", "Employee", ("employee_name",)),
)
MAX_NAME_WORDS = 10
# a word in Latin letters, or in another script with its vowel signs; the two are split where they
# meet, so a Malayalam or Hindi ending typed onto "Al Noor Trading" does not hide the name. A dash or
# slash also ends a word: banks write "UPI/AL NOOR TRADING/5521" and "NEFT-AL NOOR TRADING-N355"
_WORD = re.compile(
	r"[A-Za-z0-9\u00c0-\u024f][A-Za-z0-9_\u00c0-\u024f&'.@]*"
	r"|[^\x00-\u024f\u060c\u061b\u061f\u06d4\u0964\u0965\u2000-\u200b\u200e-\u206f\u3001\u3002\uff0c\s]+"
)
_directories = {}  # site -> (expires, {normalised name: (kind, name)}, longest name in words)


def _norm(text):
	return " ".join(text.split()).rstrip(string.punctuation).casefold()


def directory():
	"""(names, longest): the site's party names for masking in any text; empty if they cannot be read."""
	try:
		return _directory()
	except Exception:
		frappe.log_error(title="frappe_mcp: masking directory")
		return {}, 1


def _directory():
	site = frappe.local.site
	cached = _directories.get(site)
	if cached and cached[0] > time.monotonic():
		return cached[1], cached[2]
	names, longest = {}, 1
	total = 0
	for doctype, kind, fields in DIRECTORY_SOURCES:
		if not frappe.db.table_exists(doctype):
			continue
		have = [f for f in fields if f == "name" or frappe.get_meta(doctype).has_field(f)]
		if not have:
			continue
		total += frappe.db.count(doctype)
		if total > DIRECTORY_MAX:
			names, longest = {}, 1
			break
		for row in frappe.get_all(doctype, fields=have, as_list=True, order_by="creation"):
			for value in row:
				value = (value or "").strip()
				if not value or value in KEEP or not _distinctive(value) or CODE_RE.fullmatch(value):
					continue
				key = _norm(value)
				if not key:
					continue
				names.setdefault(key, (kind, value))
				longest = max(longest, min(len(_WORD.findall(key)), MAX_NAME_WORDS))
	if len(_directories) > 32:
		_directories.clear()
	_directories[site] = (time.monotonic() + DIRECTORY_SECONDS, names, longest)
	return names, longest


def clear_directory():
	_directories.pop(getattr(frappe.local, "site", None), None)


class Masker:
	"""Masks one answer and remembers what it masked (code -> value)."""

	def __init__(self, names=None):
		self.table = {}  # code -> value
		self.by_value = {}  # value -> code
		self._compiled = None
		# the site's party names (see directory()); None for none
		self.names, self.longest = names if names else ({}, 1)
		self.short_form = None  # phrase -> kind, for the beginning of a name (typed text only)

	def mask_value(self, kind, value):
		if not isinstance(value, str):
			return value
		text = value.strip()
		if text in KEEP or CODE_RE.fullmatch(text) or len(text) < 2:
			return value
		code = self.by_value.get(text)
		if code is None:
			code = code_for(kind, text)
			self.by_value[text] = code
			self.table[code] = text
		return code

	def walk(self, node, parent_key=None, party_kind=None):
		if isinstance(node, dict):
			kind_of_party = (
				PARTY_KINDS.get(node.get("party_type")) if isinstance(node.get("party_type"), str) else None
			)
			out = {}
			for key, value in node.items():
				kind = FIELD_KINDS.get(key) if isinstance(key, str) else None
				if key == "party" and kind_of_party:
					kind = kind_of_party
				if kind and isinstance(value, str):
					out[key] = self.mask_value(kind, value)
				elif kind and isinstance(value, list) and all(isinstance(v, str) for v in value):
					out[key] = [self.mask_value(kind, v) for v in value]
				else:
					out[key] = self.walk(value, key, kind_of_party)
			return out
		if isinstance(node, list):
			return [self.walk(v, parent_key, party_kind) for v in node]
		return node

	def scrub(self, node):
		"""Second pass: any text that repeats a masked value, or holds an email or GSTIN, is masked."""
		if isinstance(node, dict):
			return {k: self.scrub(v) for k, v in node.items()}
		if isinstance(node, list):
			return [self.scrub(v) for v in node]
		if isinstance(node, str):
			return self.scrub_text(node)
		return node

	def scrub_text(self, text):
		if not text or CODE_RE.fullmatch(text):
			return text
		text = EMAIL_RE.sub(lambda m: self.mask_value("Email", m.group(0)), text)
		text = GSTIN_RE.sub(lambda m: self.mask_value("TaxID", m.group(0)), text)
		# whole party names first: a short form the user typed ("Al Noor") is among the masked values
		# and must not cut "Al Noor Trading LLC" in two
		if self.names and any(c.isalpha() for c in text):
			text = self._names_in(text)
		pattern = self._pattern()
		if pattern is not None:
			text = pattern.sub(lambda m: self.by_value[m.group(0)], text)
		return text

	def _names_in(self, text):
		"""Any party name of the site in this text, as a code: the longest name starting at each word."""
		words = [(m.start(), m.end()) for m in _WORD.finditer(text)]
		out, at, i = [], 0, 0
		while i < len(words):
			hit = None
			for j in range(min(len(words), i + self.longest) - 1, i - 1, -1):
				start = words[i][0]
				phrase = text[start : words[j][1]]
				if "~" in phrase or text[words[j][1] : words[j][1] + 1] == "~":
					continue  # part of a code
				found, end = self._name(phrase)
				if found is not None:
					end += start
					# the closing bracket or full stop that belongs to the name goes with it
					value = found[1]
					tail = value[len(value.rstrip(string.punctuation)) :]
					if tail and text.startswith(tail, end):
						end += len(tail)
					hit = (start, end, found, j)
					break
			if hit:
				start, end, (kind, value), j = hit
				out.append(text[at:start])
				out.append(self.mask_value(kind, value))
				at, i = end, j + 1
			else:
				i += 1
		out.append(text[at:])
		return "".join(out)

	def _name(self, phrase):
		"""((kind, name), length) of the party this phrase names, or (None, 0)."""
		bare = phrase.rstrip(string.punctuation)
		forms = [bare]
		if bare[-2:].lower() == "'s":  # Al Noor's
			forms.append(bare[:-2])
		for form in forms:
			found = self.names.get(_norm(form))
			if found is None and self.short_form is not None:
				kind = self.short_form(form)
				found = (kind, form) if kind else None  # as typed: a search must use the user's words
			if found is not None:
				return found, len(form)
		return None, 0

	def _pattern(self):
		"""One expression for every masked value, longest first ("Al Noor Trading LLC" before "Al Noor
		Trading"), matched as whole words so a customer named "Cash" leaves "Cash in hand" alone."""
		# only distinctive values are looked for in other text: a party named "Cash" or "Ali" stays
		# masked in its own fields but must not turn "Cash in hand" or "Alias" into codes
		values = [v for v in self.by_value if _distinctive(v)]
		if not values:
			return None
		if self._compiled is None or self._compiled[0] != len(values):
			alternation = "|".join(re.escape(v) for v in sorted(values, key=len, reverse=True))
			self._compiled = (len(values), re.compile(rf"(?<![\w~])(?:{alternation})(?![\w~])"))
		return self._compiled[1]

	def seed(self, table):
		"""Values the model already knows by code (from its arguments) keep that code in the answer."""
		for code, value in table.items():
			self.table[code] = value
			self.by_value.setdefault(value, code)

	def mask(self, output):
		return self.scrub(self.walk(output))


TABLE_SECONDS = 30 * 24 * 3600


def remember(table):
	"""Keep code -> value for this user, so codes the model sends back later can be turned into the
	real values (kept 30 days; the client keeps its own copy for the conversation too)."""
	if not table:
		return
	key = CACHE_PREFIX + frappe.session.user
	for code, value in table.items():
		frappe.cache.hset(key, code, value)
	frappe.cache.expire(frappe.cache.make_key(key), TABLE_SECONDS)


MAX_TEXTS = 10
MAX_TEXT_CHARS = 100_000
SHORT_FORM_CHARS = 4000  # short forms are looked for in what a person types, not in long documents
SHORT_FORM_LOOKUPS = 20


def mask_texts(texts):
	"""(masked texts, code -> value) for text on its way to the model without passing through a tool:
	what the user typed. On top of what an answer masks, it knows every value this user has already
	been shown as a code, and the beginning of a party's name ("Al Noor" of "Al Noor Trading LLC").

	Only names of record types the user may read are looked for, so the answer never confirms the
	existence of a party the user has no right to see.
	"""
	kinds = {
		kind
		for doctype, kind, _fields in DIRECTORY_SOURCES
		if frappe.db.table_exists(doctype) and frappe.has_permission(doctype, "read")
	}
	names, longest = directory()
	names = {key: v for key, v in names.items() if v[0] in kinds}
	parties = sorted(names)
	for code, value in (frappe.cache.hgetall(CACHE_PREFIX + frappe.session.user) or {}).items():
		if isinstance(value, str) and _distinctive(value) and _norm(value):
			names.setdefault(_norm(value), (frappe.safe_decode(code).split("~")[0], value))
			longest = max(longest, min(len(_WORD.findall(value)), MAX_NAME_WORDS))

	masker = Masker((names, longest))
	out = []
	for text in texts:
		masker.short_form = _short_forms(names, parties) if len(text) <= SHORT_FORM_CHARS else None
		out.append(masker.scrub_text(text))
	return out, masker.table


def _short_forms(names, parties):
	"""phrase -> kind of the party whose name begins with it (two words or more), or None. A phrase
	that also begins the name of an item, account, report or DocType is left as it is: "Steel Pipes"
	is a question about stock, even when a supplier is called Steel Pipes Trading."""
	left = [SHORT_FORM_LOOKUPS]

	def kind_of(phrase):
		key = _norm(phrase)
		if " " not in key or not _distinctive(key):
			return None
		at = bisect_left(parties, key + " ")
		if at >= len(parties) or not parties[at].startswith(key + " ") or left[0] <= 0:
			return None
		left[0] -= 1
		return None if _is_site_word(key) else names[parties[at]][0]

	return kind_of


SITE_WORDS = (
	("DocType", "name"),
	("Report", "name"),
	("Item", "name"),
	("Item", "item_name"),
	("Item Group", "name"),
	("Account", "account_name"),
	("Company", "name"),
)


def _is_site_word(phrase):
	start = phrase.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
	return any(
		frappe.db.table_exists(doctype) and frappe.db.exists(doctype, {field: ("like", start)})
		for doctype, field in SITE_WORDS
	)


def unmask(node, found=None):
	"""Tool arguments with every known code turned back into its real value; `found` collects the
	codes that were turned (code -> value)."""
	if isinstance(node, dict):
		return {k: unmask(v, found) for k, v in node.items()}
	if isinstance(node, list):
		return [unmask(v, found) for v in node]
	if isinstance(node, str) and "~" in node:
		return CODE_RE.sub(lambda m: _lookup(m.group(0), found), node)
	return node


def _lookup(code, found):
	value = frappe.cache.hget(CACHE_PREFIX + frappe.session.user, code)
	if not isinstance(value, str):
		return code
	if found is not None:
		found[code] = value
	return value
