"""Input guards shared by every MCP tool.

Everything that reaches the database from a tool call passes through here first:
DocType names, field names, filters, ordering and limits are validated against the
DocType meta so that no raw SQL fragment supplied by the client is ever used.
"""

import difflib
import json
import re

import frappe
from frappe import _

from frappe_mcp.settings import MAX_ROWS_CAP, get_settings
from frappe_mcp.utils import parse_json_container

DEFAULT_MAX_ROWS = 200

# standard columns present on every DocType table, with their fieldtypes
STANDARD_FIELDS = {
	"name": "Data",
	"owner": "Link",
	"creation": "Datetime",
	"modified": "Datetime",
	"modified_by": "Link",
	"docstatus": "Int",
	"idx": "Int",
}

# standard columns that may be read, filtered and sorted on but are never written through these tools;
# _assign holds the JSON list of assigned users (the list view's "Assigned To")
QUERY_ONLY_FIELDS = {"_assign": "Text"}

# fieldtypes that have no column / are not data
NON_DATA_FIELDTYPES = {
	"Section Break",
	"Column Break",
	"Tab Break",
	"HTML",
	"Button",
	"Fold",
	"Heading",
	"Image",
	"Table",
	"Table MultiSelect",
}

TABLE_FIELDTYPES = {"Table", "Table MultiSelect"}

FILTER_OPERATORS = {
	"=",
	"!=",
	">",
	"<",
	">=",
	"<=",
	"like",
	"not like",
	"in",
	"not in",
	"between",
	"is",
}

FIELDNAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ORDER_BY_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)(?:\s+(asc|desc))?\s*$", re.IGNORECASE)


class ToolError(Exception):
	"""An error whose message is safe to return to the MCP client."""


# fields that name another DocType; rows pointing at a blocked DocType are hidden
REFERENCE_FIELDNAMES = (
	"reference_doctype",
	"ref_doctype",
	"reference_type",
	"attached_to_doctype",
	"link_doctype",
)


def _key(name) -> str:
	return name.strip().lower() if isinstance(name, str) else ""


def blocked_doctypes() -> list[str]:
	settings = get_settings()
	return [row.document_type for row in settings.get("blocked_doctypes") or [] if row.document_type]


# Payroll DocTypes a site may open to chosen roles (MCP Settings > Payroll Roles) while they stay in
# Blocked DocTypes for everyone else. Frappe's own permissions still decide which records a user sees.
PAYROLL_DOCTYPES = ("Salary Slip", "Salary Structure Assignment", "Salary Structure")


def has_payroll_access(user=None) -> bool:
	roles = {row.role for row in get_settings().get("payroll_roles") or [] if row.role}
	return bool(roles) and bool(roles & set(frappe.get_roles(user or frappe.session.user)))


# Administration (MCP Settings > Administration Roles): users with one of those roles may read and
# change these DocTypes through MCP although they are in Blocked / Write Blocked DocTypes, still within
# their own Frappe permissions. Schema (DocType, DocField), credentials, logs, MCP's own settings and
# app internals are not on this list and stay blocked for everyone.
ADMIN_DOCTYPES = (
	# users and access
	"User",
	"Has Role",
	"User Permission",
	"Role",
	"Role Profile",
	"Module Profile",
	"Session Default Settings",
	# role permissions are read here and changed only through ADMIN_METHODS (permission manager)
	"DocPerm",
	"Custom DocPerm",
	# customisation
	"Custom Field",
	"Property Setter",
	"Client Script",
	"Server Script",
	"Website Script",
	"Print Format",
	"Report",
	"Workspace",
	"Custom HTML Block",
	"Translation",
	# automation
	"Notification",
	"Auto Email Report",
	"Workflow",
	"Workflow State",
	"Workflow Action Master",
	"Assignment Rule",
	# website
	"Web Form",
	"Web Page",
	"Website Settings",
	"Website Theme",
	# settings
	"System Settings",
	"Print Settings",
	"Navbar Settings",
)
# changed only through the Role Permissions Manager's methods, never written directly: a first Custom
# DocPerm row replaces all of a DocType's standard permissions
ADMIN_READ_ONLY_DOCTYPES = ("DocPerm", "Custom DocPerm")
_PERMISSION_MANAGER = "frappe.core.page.permission_manager.permission_manager."
ADMIN_READ_METHODS = (_PERMISSION_MANAGER + "get_roles_and_doctypes", _PERMISSION_MANAGER + "get_permissions")
ADMIN_WRITE_METHODS = (
	_PERMISSION_MANAGER + "add",
	_PERMISSION_MANAGER + "update",
	_PERMISSION_MANAGER + "remove",
)
# user records nobody changes through MCP
PROTECTED_USERS = ("Administrator", "Guest")
# User fields that change who the user is or what they may do: not changed on one's own record
SELF_USER_FIELDS = ("roles", "role_profile_name", "module_profile", "block_modules", "user_type", "enabled")
# fields never returned or queried, for anyone (Password fields are stripped everywhere already)
SECRET_FIELDS = {
	"User": (
		"api_key",
		"reset_password_key",
		"last_reset_password_key_generated_on",
		"last_ip",
		"last_known_versions",
	),
}


def has_admin_access(user=None) -> bool:
	roles = {row.role for row in get_settings().get("admin_roles") or [] if row.role}
	return bool(roles) and bool(roles & set(frappe.get_roles(user or frappe.session.user)))


def is_admin_doctype(doctype) -> bool:
	return _key(doctype) in {_key(dt) for dt in ADMIN_DOCTYPES}


def is_blocked(doctype) -> bool:
	"""Case- and whitespace-insensitive, because MariaDB matches names that way."""
	key = _key(doctype)
	if not key or key not in {_key(dt) for dt in blocked_doctypes()}:
		return False
	if is_admin_doctype(doctype) and has_admin_access():
		return False
	return not (key in {_key(dt) for dt in PAYROLL_DOCTYPES} and has_payroll_access())


def canonical_name(doctype_of_record: str, name) -> str | None:
	"""Return the stored name only when `name` matches it exactly (no case/space folding)."""
	if not name or not isinstance(name, str):
		return None
	stored = frappe.db.get_value(doctype_of_record, {"name": name}, "name")
	return stored if stored == name else None


def check_doctype(doctype, ptype: str = "read", allow_child: bool = False):
	"""Ensure `doctype` exists, is not blocked or virtual, is not a child table and the user has `ptype`.

	`doctype` must be the exact canonical name. Returns the DocType meta.
	"""
	if not canonical_name("DocType", doctype):
		raise ToolError(_("Unknown DocType: {0}").format(doctype))

	if is_blocked(doctype):
		raise ToolError(_("DocType {0} is not available to the assistant").format(doctype))

	meta = frappe.get_meta(doctype)
	# virtual DocTypes (RQ Job, Recorder, ...) are served by controller code, not the database
	if meta.is_virtual:
		raise ToolError(_("DocType {0} is not available to the assistant").format(doctype))
	if meta.istable and not allow_child:
		parents = frappe.get_all(
			"DocField",
			filters={"fieldtype": ["in", list(TABLE_FIELDTYPES)], "options": doctype},
			pluck="parent",
			limit=5,
		)
		message = _("DocType {0} is a child table.").format(doctype)
		if parents:
			message += " " + _("Query its parent instead: {0}").format(", ".join(parents))
		raise ToolError(message)

	if not frappe.has_permission(doctype, ptype):
		raise ToolError(_("No permission to {0} {1}").format(ptype, doctype))

	return meta


def readable_permlevels(meta):
	if frappe.session.user == "Administrator":
		return None
	return set(meta.get_permlevel_access("read"))


def child_readable_permlevels(child_meta, parent_doctype):
	"""Permission levels of a child table's fields the user may read, taken from the parent's rules."""
	if frappe.session.user == "Administrator":
		return None
	return set(child_meta.get_permlevel_access("read", parenttype=parent_doctype))


def unknown_field_message(meta, fieldname):
	"""Name the closest real fields, so the caller can correct itself in one step instead of guessing."""
	names = [
		df.fieldname
		for df in meta.fields
		if df.fieldtype not in NON_DATA_FIELDTYPES and not getattr(df, "is_virtual", 0)
	]
	by_label = {(df.label or "").lower(): df.fieldname for df in meta.fields if df.fieldname in names}
	close = difflib.get_close_matches(fieldname, names, n=3, cutoff=0.6)
	close += [
		by_label[label]
		for label in difflib.get_close_matches(
			fieldname.replace("_", " ").lower(), list(by_label), n=2, cutoff=0.6
		)
		if by_label[label] not in close
	]
	message = _("Unknown field {0} in {1}.").format(fieldname, meta.name)
	if close:
		message += " " + _("Did you mean: {0}?").format(", ".join(close))
	elif len(names) <= 40:
		message += " " + _("Its fields: {0}.").format(", ".join(names))
	return message + " " + _("describe_doctype lists every field.")


def get_fieldtype(meta, fieldname, permlevels=None):
	"""Return the fieldtype of a queryable data field or raise ToolError."""
	if not isinstance(fieldname, str) or not FIELDNAME_RE.match(fieldname):
		raise ToolError(_("Invalid field name: {0}").format(repr(fieldname)))

	if fieldname in STANDARD_FIELDS:
		return STANDARD_FIELDS[fieldname]
	if fieldname in QUERY_ONLY_FIELDS:
		return QUERY_ONLY_FIELDS[fieldname]

	df = meta.get_field(fieldname)
	if not df or df.fieldtype in NON_DATA_FIELDTYPES or getattr(df, "is_virtual", 0):
		raise ToolError(unknown_field_message(meta, fieldname))

	if df.fieldtype == "Password" or fieldname in SECRET_FIELDS.get(meta.name, ()):
		raise ToolError(_("Field {0} is not available").format(fieldname))

	if permlevels is not None and (df.permlevel or 0) not in permlevels:
		raise ToolError(_("Field {0} is not available").format(fieldname))

	return df.fieldtype


def validate_fields(doctype, fields):
	"""Validate a list of plain field names against the DocType meta."""
	if fields is None:
		return None
	if not isinstance(fields, list | tuple):
		raise ToolError(_("fields must be a list of field names"))

	meta = frappe.get_meta(doctype)
	permlevels = readable_permlevels(meta)
	for fieldname in fields:
		get_fieldtype(meta, fieldname, permlevels)
	return list(fields)


def split_fields(doctype, fields):
	"""Like validate_fields, but a field that does not exist or may not be read is skipped and
	explained instead of failing the call: returns (fields, {skipped field: reason}). Malformed names
	still raise, and filters stay strict, because dropping a filter would change the answer."""
	if fields is None:
		return None, {}
	if not isinstance(fields, list | tuple):
		raise ToolError(_("fields must be a list of field names"))
	meta = frappe.get_meta(doctype)
	permlevels = readable_permlevels(meta)
	keep, skipped = [], {}
	for fieldname in fields:
		if not isinstance(fieldname, str) or not FIELDNAME_RE.match(fieldname):
			raise ToolError(_("Invalid field name: {0}").format(repr(fieldname)))
		try:
			get_fieldtype(meta, fieldname, permlevels)
		except ToolError as e:
			skipped[fieldname] = str(e)
			continue
		if fieldname not in keep:
			keep.append(fieldname)
	return keep, skipped


def _normalise_operator(op):
	if not isinstance(op, str) or op.strip().lower() not in FILTER_OPERATORS:
		raise ToolError(
			_("Unsupported filter operator {0}. Allowed: {1}").format(
				repr(op), ", ".join(sorted(FILTER_OPERATORS))
			)
		)
	return op.strip().lower()


def _validate_value(op, value):
	scalar = str | int | float | bool | type(None)
	if isinstance(value, scalar):
		if op == "is" and value not in ("set", "not set"):
			raise ToolError(_("Operator 'is' accepts only 'set' or 'not set'"))
		return value
	if isinstance(value, list | tuple) and all(isinstance(v, scalar) for v in value):
		if op not in ("in", "not in", "between"):
			raise ToolError(_("A list value is only allowed with in, not in, between"))
		return list(value)
	raise ToolError(_("Invalid filter value: {0}").format(repr(value)))


def _normalise_filter_list(filters):
	"""Accept the shapes models often send besides [[field, op, value], ...]: one filter not wrapped
	in a list, [field, value] (meaning "="), and {field: value} objects inside the list."""
	if (
		len(filters) in (2, 3)
		and isinstance(filters[0], str)
		and all(not isinstance(f, list | tuple | dict) for f in filters)
	):
		filters = [filters]
	out = []
	for item in filters:
		if isinstance(item, dict):
			for fieldname, value in item.items():
				if isinstance(value, list | tuple) and len(value) == 2:
					out.append([fieldname, value[0], value[1]])
				else:
					out.append([fieldname, "=", value])
		elif isinstance(item, list | tuple) and len(item) == 2 and isinstance(item[0], str):
			out.append([item[0], "=", item[1]])
		else:
			out.append(item)
	return out


def validate_filters(doctype, filters, child_meta=None):
	"""Validate filters given as a dict or as a list of [field, op, value] / [doctype, field, op, value].

	With `child_meta` (a child table being aggregated), [<child doctype>, field, op, value] filters on
	the child rows are accepted too, checked against the child's fields and permission levels.
	"""
	if filters is None or filters == {} or filters == []:
		return filters or None

	meta = frappe.get_meta(doctype)
	permlevels = readable_permlevels(meta)
	child_permlevels = child_readable_permlevels(child_meta, doctype) if child_meta else None

	if isinstance(filters, dict):
		out = {}
		for fieldname, value in filters.items():
			get_fieldtype(meta, fieldname, permlevels)
			if isinstance(value, list | tuple):
				if len(value) != 2:
					raise ToolError(_("Filter for {0} must be [operator, value]").format(fieldname))
				op = _normalise_operator(value[0])
				out[fieldname] = [op, _validate_value(op, value[1])]
			else:
				out[fieldname] = _validate_value("=", value)
		return out

	if isinstance(filters, list | tuple):
		filters = _normalise_filter_list(filters)
		out = []
		for item in filters:
			if not isinstance(item, list | tuple) or len(item) not in (3, 4):
				raise ToolError(_("Each filter must be [field, operator, value]"))
			target, target_levels = meta, permlevels
			if len(item) == 4:
				if child_meta is not None and item[0] == child_meta.name:
					target, target_levels = child_meta, child_permlevels
				elif item[0] != doctype:
					raise ToolError(
						_(
							"Filters on child table {0} need aggregate with child set to its table field "
							"(e.g. child 'items'); search_documents filters only on {1}'s own fields"
						).format(item[0], doctype)
					)
				item = item[1:]
			fieldname, op, value = item
			get_fieldtype(target, fieldname, target_levels)
			op = _normalise_operator(op)
			out.append([fieldname, op, _validate_value(op, value)])
		# keep the client's 4-element shape where it was used
		return [[orig[0], *row] if len(orig) == 4 else row for orig, row in zip(filters, out, strict=True)]

	raise ToolError(_("filters must be an object or a list of [field, operator, value]"))


def parse_order_by(doctype, order_by, extra_allowed=None, only=None):
	"""Turn "<field> [asc|desc]" into a safe ORDER BY clause.

	`extra_allowed`: names accepted besides meta fields. `only`: if given, the field must be one of these.
	"""
	if order_by is None or order_by == "":
		return None
	if not isinstance(order_by, str):
		raise ToolError(_("order_by must be a string like 'modified desc'"))

	match = ORDER_BY_RE.match(order_by)
	if not match:
		raise ToolError(_("order_by must look like '<field> asc' or '<field> desc'"))

	fieldname, direction = match.group(1), (match.group(2) or "asc").lower()
	if only is not None and fieldname not in only:
		raise ToolError(_("order_by must use one of: {0}").format(", ".join(sorted(only))))
	if not (extra_allowed and fieldname in extra_allowed):
		meta = frappe.get_meta(doctype)
		get_fieldtype(meta, fieldname, readable_permlevels(meta))
	return f"{fieldname} {direction}"  # v16 rejects `field` in ORDER BY; ORDER_BY_RE allows only \w names


def max_rows() -> int:
	try:
		configured = int(get_settings().max_rows or DEFAULT_MAX_ROWS)
	except (TypeError, ValueError):
		configured = DEFAULT_MAX_ROWS
	return max(1, min(configured, MAX_ROWS_CAP))


def clamp_limit(limit) -> int:
	"""Clamp a requested row limit to [1, min(settings.max_rows, MAX_ROWS_CAP)]."""
	upper = max_rows()
	if isinstance(limit, bool) or limit is None:
		return upper
	try:
		limit = int(limit)
	except (TypeError, ValueError):
		return upper
	return max(1, min(limit, upper))


def strip_secrets(doctype, data: dict) -> dict:
	"""Remove Password fields (and blocked child tables) from a document dict, recursively."""
	meta = frappe.get_meta(doctype)
	for fieldname in SECRET_FIELDS.get(meta.name, ()):
		data.pop(fieldname, None)
	for df in meta.fields:
		if df.fieldtype == "Password":
			data.pop(df.fieldname, None)
		elif df.fieldtype in TABLE_FIELDTYPES and df.fieldname in data:
			if not df.options or is_blocked(df.options):
				data.pop(df.fieldname, None)
				continue
			rows = data.get(df.fieldname) or []
			data[df.fieldname] = [
				strip_secrets(df.options, row) if isinstance(row, dict) else row for row in rows
			]
	return data


def reference_fields(meta) -> list[str]:
	"""Fields of `meta` that hold a DocType name (Link to DocType, Data, or a Dynamic Link source)."""
	dynamic_sources = {df.options for df in meta.fields if df.fieldtype == "Dynamic Link"}
	out = []
	for fieldname in REFERENCE_FIELDNAMES:
		df = meta.get_field(fieldname)
		if not df:
			continue
		if (
			(df.fieldtype == "Link" and df.options == "DocType")
			or df.fieldtype == "Data"
			or fieldname in dynamic_sources
		):
			out.append(fieldname)
	return out


def add_reference_filters(meta, filters):
	"""Append `[field, "not in", blocked]` for every reference field; returns list-form filters."""
	if isinstance(filters, dict):
		filters = [[k, *v] if isinstance(v, list) else [k, "=", v] for k, v in filters.items()]
	filters = list(filters or [])
	blocked = blocked_doctypes()
	if blocked:
		for fieldname in reference_fields(meta):
			filters.append([fieldname, "not in", blocked])
	return filters or None


def check_reference_values(meta, doc):
	"""Refuse a document whose reference field points at a blocked DocType."""
	for fieldname in reference_fields(meta):
		if is_blocked(doc.get(fieldname)):
			raise ToolError(
				_("{0} {1} refers to a DocType that is not available to the assistant").format(
					meta.name, doc.name
				)
			)


def _check_dynamic_links(meta, row):
	"""Refuse a Dynamic Link whose DocType source field names a blocked DocType."""
	for df in meta.fields:
		if df.fieldtype == "Dynamic Link" and df.options and is_blocked(row.get(df.options)):
			raise ToolError(
				_("Field {0} of {1} refers to a DocType that is not available to the assistant").format(
					df.options, meta.name
				)
			)


def check_document_references(meta, doc):
	"""check_reference_values plus Dynamic Link pairs, on the document and on every child row."""
	check_reference_values(meta, doc)
	_check_dynamic_links(meta, doc)
	for row in doc.get_all_children():
		child_meta = frappe.get_meta(row.doctype)
		if reference_fields(child_meta):
			check_reference_values(child_meta, row)
		_check_dynamic_links(child_meta, row)


METHOD_RE = re.compile(r"^[A-Za-z_][\w.]*$")


def write_blocked_doctypes() -> list[str]:
	settings = get_settings()
	return [row.document_type for row in settings.get("write_blocked_doctypes") or [] if row.document_type]


def is_write_blocked(doctype) -> bool:
	"""Case- and whitespace-insensitive, like `is_blocked`."""
	key = _key(doctype)
	if not key:
		return False
	if key in {_key(dt) for dt in ADMIN_READ_ONLY_DOCTYPES}:
		return True
	if key not in {_key(dt) for dt in write_blocked_doctypes()}:
		return False
	return not (is_admin_doctype(doctype) and has_admin_access())


def check_write_blocked(doctype) -> None:
	if _key(doctype) in {_key(dt) for dt in ADMIN_READ_ONLY_DOCTYPES}:
		raise ToolError(
			_(
				"Role permissions are changed with set_role_permission (the Role Permissions Manager), "
				"not by writing Custom DocPerm"
			)
		)
	if is_write_blocked(doctype):
		raise ToolError(_("DocType {0} cannot be changed through the assistant").format(doctype))
	listed = {_key(dt) for dt in write_blocked_doctypes() + blocked_doctypes()}
	if is_admin_doctype(doctype) and _key(doctype) in listed:
		# reached only through Administration Roles
		if get_settings().write_mode == "Drafts Only":
			raise ToolError(
				_(
					"MCP Settings allow drafts only, so administration changes are not made through the assistant"
				)
			)
		if doctype == "Server Script" and not frappe.conf.get("server_script_enabled"):
			raise ToolError(
				_(
					"Server scripts are disabled on this site; a system manager enables them with bench set-config -g server_script_enabled 1"
				)
			)


def check_admin_target(doctype, name, values=None) -> None:
	"""Refuse changes to the Administrator and Guest users and to one's own roles and access."""
	if doctype != "User":
		return
	if name in PROTECTED_USERS:
		raise ToolError(_("User {0} cannot be changed through the assistant").format(name))
	if name == frappe.session.user and (values is None or set(values) & set(SELF_USER_FIELDS)):
		raise ToolError(
			_(
				"Your own roles and access are not changed through the assistant; another administrator can do it"
			)
		)


def check_write_access() -> None:
	"""Refuse unless writes are switched on and the user holds a write role (if any are configured)."""
	settings = get_settings()
	if not settings.allow_write:
		raise ToolError(_("Write access is disabled in MCP Settings"))
	roles = {row.role for row in settings.get("write_allowed_roles") or [] if row.role}
	if roles and frappe.session.user != "Administrator" and not roles & set(frappe.get_roles()):
		raise ToolError(_("You are not allowed to make changes through the assistant"))


def blocked_methods() -> list[str]:
	text = get_settings().blocked_methods or ""
	return [line.strip() for line in text.splitlines() if line.strip()]


def is_method_blocked(dotted: str) -> bool:
	"""Exact match, or prefix match for entries ending in `.*`. Case-sensitive."""
	if not isinstance(dotted, str):
		return False
	if dotted in ADMIN_READ_METHODS and has_admin_access():
		return False
	if dotted in ADMIN_WRITE_METHODS and has_admin_access():
		return get_settings().write_mode == "Drafts Only"
	for entry in blocked_methods():
		if entry.endswith(".*"):
			if dotted.startswith(entry[:-1]):
				return True
		elif dotted == entry:
			return True
	return False


def resolve_method(dotted: str):
	"""Return the function behind a whitelisted, unblocked method path; otherwise raise ToolError.

	Callers must run exactly the returned object (never resolve `dotted` again), so that what was
	checked is what runs.
	"""
	refusal = ToolError(_("{0} is not an allowed action").format(repr(dotted)))
	if not isinstance(dotted, str) or not METHOD_RE.match(dotted):
		raise refusal
	if is_method_blocked(dotted):
		raise refusal
	messages = list(frappe.local.message_log)
	try:
		fn = frappe.get_attr(dotted)
		if not callable(fn):
			raise refusal
		frappe.is_whitelisted(fn)
	except Exception:
		raise refusal from None
	finally:
		frappe.local.message_log = messages
	# the resolved path may differ from the requested one (aliases): check it too
	module = getattr(fn, "__module__", "") or ""
	real = f"{module}.{getattr(fn, '__name__', '')}"
	if is_method_blocked(real) or is_protected_module(module):
		raise refusal
	return fn


def _controller_package(doctype) -> str | None:
	"""Dotted package of a DocType's controller (`<app>.<module>.doctype.<scrubbed name>`)."""
	from frappe.modules.utils import get_doctype_module, get_module_app

	try:
		module = get_doctype_module(doctype)
		return (
			f"{frappe.scrub(get_module_app(module))}.{frappe.scrub(module)}.doctype.{frappe.scrub(doctype)}"
		)
	except Exception:
		return None


def protected_packages() -> frozenset:
	"""Controller packages of the blocked and write-blocked DocTypes, cached per request for the
	current lists."""
	doctypes = tuple(sorted({*blocked_doctypes(), *write_blocked_doctypes()}))
	cached = getattr(frappe.local, "frappe_mcp_protected_packages", None)
	if cached and cached[0] == doctypes:
		return cached[1]
	packages = frozenset(pkg for pkg in (_controller_package(dt) for dt in doctypes) if pkg)
	frappe.local.frappe_mcp_protected_packages = (doctypes, packages)
	return packages


def is_protected_module(module: str) -> bool:
	"""True for a Python module inside the controller package of a blocked or write-blocked DocType:
	its whitelisted functions act on that DocType outside the document tools' guards."""
	if not isinstance(module, str) or not module:
		return False
	return any(module == p or module.startswith(p + ".") for p in protected_packages())


def check_method(dotted: str) -> str:
	"""Return `dotted` if it is a whitelisted, unblocked method path; otherwise raise ToolError."""
	resolve_method(dotted)
	return dotted


# argument names that hold a DocType name, at any depth of the arguments
ACTION_DOCTYPE_KEYS = {
	"doctype",
	"dt",
	"document_type",
	"reference_doctype",
	"ref_doctype",
	"from_doctype",
	"to_doctype",
	"parenttype",
	"link_doctype",
	"reference_type",
}
# arguments that dispatchers (make_mapped_doc, search_link's query, get_all_nodes, ...) call by name
ACTION_METHOD_KEYS = {"method", "query", "cmd", "tree_method"}
MAX_ARG_DEPTH = 10


def _doctype_values(value):
	"""The strings a doctype-like argument names: itself, or the items / keys and values of it."""
	if isinstance(value, str):
		return [value]
	if isinstance(value, list | tuple):
		return [v for v in value if isinstance(v, str)]
	if isinstance(value, dict):
		return [v for v in (*value.keys(), *value.values()) if isinstance(v, str)]
	return []


def _scan_doctype_args(value, depth=0):
	"""Refuse a doctype-like key naming a blocked DocType anywhere in `value`: nested dicts and lists,
	and strings holding a JSON object / array (Frappe parses those for dict / list arguments)."""
	if depth > MAX_ARG_DEPTH:
		raise ToolError(_("Arguments are nested too deeply"))
	if isinstance(value, str):
		parsed = parse_json_container(value)
		if parsed is not None:
			_scan_doctype_args(parsed, depth + 1)
		return
	if isinstance(value, dict):
		for key, item in value.items():
			if key in ACTION_DOCTYPE_KEYS:
				for name in _doctype_values(item):
					if is_blocked(name):
						raise ToolError(_("DocType {0} is not available to the assistant").format(name))
			_scan_doctype_args(item, depth + 1)
	elif isinstance(value, list | tuple):
		for item in value:
			_scan_doctype_args(item, depth + 1)


def check_action_args(action_args: dict) -> None:
	"""Refuse a run_action call whose doctype-like argument (at any depth, also inside JSON strings)
	names a blocked DocType, or whose top-level method-like argument is a dotted path that is not an
	allowed action.

	Dispatchers (make_mapped_doc, search_link's query, get_all_nodes' tree_method, ...) call that
	path on our behalf, after Frappe's override_whitelisted_methods hook, so the overridden path gets
	the full resolve_method check (whitelist, blocklist, alias). Values without a dot cannot name a
	function. The doctype scan is best-effort: a function may take a DocType under any other name.
	"""
	if not isinstance(action_args, dict):
		return
	_scan_doctype_args(action_args)
	for key, value in action_args.items():
		if key in ACTION_METHOD_KEYS and isinstance(value, str) and "." in value:
			if is_method_blocked(value):
				raise ToolError(_("{0} is not an allowed action").format(repr(value)))
			# both the path as given and the one Frappe's override hook turns it into must be allowed
			resolve_method(value)
			resolve_method(frappe.override_whitelisted_method(value))


MAX_RESULT_CHARS = 256 * 1024


def check_result_size(value):
	"""Return `value` unless its JSON encoding exceeds MAX_RESULT_CHARS; then raise ToolError."""
	size = len(json.dumps(value, default=str, ensure_ascii=False))
	if size > MAX_RESULT_CHARS:
		raise ToolError(
			_("Result too large ({0} KB); narrow the request (filters/limit/fields)").format(-(-size // 1024))
		)
	return value


def stripped_document(doc) -> dict:
	"""The document as a dict the user may read: field-level read permissions applied, internal
	`__` keys and Password fields (and blocked child tables) removed."""
	if hasattr(doc, "apply_fieldlevel_read_permissions"):
		doc.apply_fieldlevel_read_permissions()
	data = doc.as_dict()
	for key in [k for k in data if k.startswith("__")]:
		data.pop(key)
	return strip_secrets(doc.doctype, data)


# Frappe exceptions whose message is meant for the user (bad input, missing permission, stale doc)
EXPECTED_ERRORS = (frappe.ValidationError, frappe.NameError, frappe.PermissionError)


def _plain(text) -> str:
	import html

	from frappe.utils import strip_html

	# v16 escapes messages ("Done &amp; dusted"): the client shows plain text, so undo the entities
	return html.unescape(strip_html(str(text or ""))).strip()


def _logged_messages() -> list[str]:
	out = []
	for entry in frappe.local.message_log or []:
		if isinstance(entry, str):
			try:
				entry = frappe.parse_json(entry)
			except Exception:
				entry = {"message": entry}
		message = entry.get("message") if isinstance(entry, dict) else entry
		if isinstance(message, list | tuple):
			out.extend(_plain(m) for m in message)
		else:
			out.append(_plain(message))
	return [m for m in out if m]


def _join(parts) -> str:
	seen, out = set(), []
	for part in parts:
		part = (part or "").strip()
		key = part.rstrip(".").lower()
		if part and key not in seen:
			seen.add(key)
			out.append(part)
	return " ".join(p if p.endswith((".", "!", "?", ":")) else p + "." for p in out)


def to_tool_error(exc, tool) -> ToolError:
	"""Turn any exception raised by a tool into a client-safe ToolError and clear Frappe's messages.

	Validation-type errors keep Frappe's (HTML-stripped) text plus the `frappe.message_log` messages,
	so the client can correct the input and retry. Anything unexpected is logged to Error Log and
	reported generically. Must be called inside the `except` block that caught `exc`.
	"""
	try:
		if isinstance(exc, ToolError):
			return exc
		if isinstance(exc, frappe.PermissionError):
			# not message_log: permission check logs can name linked values the user may not read
			detail = _join([_plain(frappe.flags.get("error_message")), _plain(exc)])
			return ToolError(_("No permission") + (": " + detail if detail else ""))
		if isinstance(exc, frappe.DoesNotExistError):
			return ToolError(_("Not found: {0}").format(_join([_plain(exc), *_logged_messages()])))
		if isinstance(exc, EXPECTED_ERRORS):
			return ToolError(_join([_plain(exc), *_logged_messages()]) or _("Invalid request"))
		frappe.log_error(title="frappe_mcp tool error")
		return ToolError(_("Internal error while running {0}").format(tool))
	finally:
		frappe.clear_messages()
		frappe.flags.error_message = None


def refusal_reason(doc, ptype: str = "read") -> str | None:
	"""Why the signed-in user may not `ptype` this document, as a category the user can act on: an
	app's access rule (named), a missing role right, an If Owner rule, or a User Permission. It never
	repeats Frappe's permission log, which can name linked values the user may not read. None when
	the reason can't be told."""
	from frappe.permissions import get_role_permissions, has_user_permission

	user = frappe.session.user
	try:
		hooks = frappe.get_hooks("has_permission") or {}
		none_refuses = _hook_none_refuses()
		for method in reversed([*hooks.get(doc.doctype, []), *hooks.get("*", [])]):
			verdict = frappe.call(method, doc=doc, ptype=ptype, user=user)
			if verdict is None and not none_refuses:
				continue
			if not verdict:
				note = (
					_(
						"; it answers None, which this Frappe version reads as a refusal: the app should answer True"
					)
					if verdict is None
					else ""
				)
				return _("an access rule from the {0} app refuses it ({1}){2}").format(
					method.split(".")[0], method, note
				)
			if not none_refuses:
				break  # Frappe 15: the first rule that answers decides; 16 needs a yes from every rule
		perms = get_role_permissions(frappe.get_meta(doc.doctype), user=user)
		if not perms.get(ptype):
			if (perms.get("if_owner") or {}).get(ptype) and doc.get("owner") != user:
				return _("your roles allow {0} on {1} only for documents you created (If Owner)").format(
					ptype, doc.doctype
				)
			return _("none of your roles has the {0} right on {1}").format(ptype, doc.doctype)
		if not has_user_permission(doc, user, ptype=ptype):
			return _("a User Permission on your user limits which linked records you may open")
	except Exception:
		return None
	return None


def _hook_none_refuses() -> bool:
	"""Whether this Frappe reads a has_permission hook's None as a refusal. Frappe 15 skips None;
	16.6x checks `if not controller_permission`. Read from Frappe's own code, so the answer follows
	whichever version the site runs."""
	import inspect

	from frappe.permissions import has_controller_permissions

	try:
		return "is not None" not in inspect.getsource(has_controller_permissions)
	except (OSError, TypeError):
		return False


def no_permission(doc, ptype: str = "read") -> "ToolError":
	"""The refusal for one document, with the reason when it can be told."""
	reason = refusal_reason(doc, ptype)
	message = _("No permission to {0} {1} {2}").format(ptype, doc.doctype, doc.name)
	return ToolError(f"{message}: {reason}." if reason else message)
