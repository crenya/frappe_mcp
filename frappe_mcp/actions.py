"""UI actions: discover and run whitelisted functions and document methods.

`list_actions` lists the whitelisted functions of a DocType's controller module and the whitelisted
methods of its controller class. `run_action` runs any whitelisted, unblocked function (module form)
or a whitelisted method of one document (document form) as the session user, under the same
savepoint / audit pattern as the document tools. The function that runs is exactly the object that
was checked: it is resolved once and never looked up again by name.
"""

import copy
import inspect
import json
import re
from collections.abc import Iterable

import frappe
from frappe import _
from frappe.model.base_document import BaseDocument, get_controller
from frappe.model.document import Document
from frappe.utils import cint

from frappe_mcp import safety
from frappe_mcp.audit import redact
from frappe_mcp.guards import (
	ToolError,
	_logged_messages,
	canonical_name,
	check_action_args,
	check_doctype,
	check_document_references,
	check_result_size,
	check_write_access,
	check_write_blocked,
	is_blocked,
	is_method_blocked,
	is_protected_module,
	is_write_blocked,
	resolve_method,
	strip_secrets,
	stripped_document,
)
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import (
	READ_ANNOTATIONS,
	WRITE_ANNOTATIONS,
	_apply,
	_check_doctype,
	_clean_values,
	_load,
	_not_single,
	_result,
	_run,
	_with_notes,
)

IDENTIFIER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
# never passed to an action, as frappe.get_newargs does for HTTP calls
DROPPED_ARGS = ("ignore_permissions", "flags")
# generic Document methods (submit, cancel, rename, add_comment): the document tools cover them
GENERIC_MODULES = {"frappe.model.document", "frappe.model.base_document"}


# ---------------------------------------------------------------- discovery


def _whitelisted():
	return set(frappe.whitelisted)


def _parameters(fn):
	try:
		signature = inspect.signature(fn)
	except (TypeError, ValueError):
		return []
	out = []
	for param in signature.parameters.values():
		if param.name == "self" or param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
			continue
		required = param.default is param.empty
		default = None
		if not required:
			try:
				json.dumps(param.default)
				default = param.default
			except (TypeError, ValueError):
				pass
		out.append({"name": param.name, "required": required, "default": default})
	return out


def _description(fn):
	doc = inspect.getdoc(fn) or ""
	return doc.strip().splitlines()[0] if doc.strip() else ""


def _action(name, kind, method, fn):
	return {
		"name": name,
		"kind": kind,
		"method": method,
		"parameters": _parameters(fn),
		"description": _description(fn),
		"http_methods": list(frappe.allowed_http_methods_for_whitelisted_func.get(fn) or []),
	}


def _controller_module(meta):
	if meta.custom:
		return None
	from frappe.modules import load_doctype_module

	try:
		return load_doctype_module(meta.name, meta.module)
	except ImportError:
		return None


def _doc_method_paths(cls, method, fn):
	"""Dotted paths a document method is known by: on the controller class and where it is defined."""
	return {f"{cls.__module__}.{cls.__name__}.{method}", f"{fn.__module__}.{fn.__qualname__}"}


def _doc_method(cls, method, whitelisted=None):
	"""The plain function behind a whitelisted, unblocked controller method, or None."""
	if not isinstance(method, str) or not IDENTIFIER_RE.match(method):
		return None  # also refuses _private and __dunder__ names
	attr = inspect.getattr_static(cls, method, None)
	if attr is None or isinstance(attr, staticmethod | classmethod | property):
		return None
	fn = getattr(attr, "__func__", attr)
	if not inspect.isfunction(fn) or fn.__module__ in GENERIC_MODULES:
		return None
	if whitelisted is None:
		whitelisted = _whitelisted()
	if fn not in whitelisted:
		return None
	if any(is_method_blocked(path) for path in _doc_method_paths(cls, method, fn)):
		return None
	return fn


def list_actions(*, doctype):
	meta = check_doctype(doctype, "read")
	module = _controller_module(meta)
	cls = get_controller(meta.name)
	# importing the controller registers its functions in frappe.whitelisted: snapshot afterwards
	whitelisted = _whitelisted()
	actions = []
	if module is not None:
		for name, fn in sorted(vars(module).items()):
			if not inspect.isfunction(fn) or fn.__module__ != module.__name__ or fn not in whitelisted:
				continue
			dotted = f"{module.__name__}.{name}"
			if is_method_blocked(dotted) or is_protected_module(fn.__module__):
				continue
			actions.append(_action(name, "module", dotted, fn))

	# run_action refuses document methods of a write-blocked DocType
	for name in [] if is_write_blocked(meta.name) else sorted(dir(cls)):
		fn = _doc_method(cls, name, whitelisted)
		if fn is not None:
			actions.append(_action(name, "document", name, fn))

	conversions = [{"to_doctype": t} for t in sorted(_conversions(meta))]
	return jsonable({"doctype": meta.name, "actions": actions, "conversions": conversions})


# ---------------------------------------------------------------- execution


def _clean_args(action_args):
	if action_args is None:
		return {}
	if not isinstance(action_args, dict):
		raise ToolError(_("args must be an object"))
	check_action_args(action_args)
	return {k: v for k, v in action_args.items() if k not in DROPPED_ARGS}


def _refuse_blocked(doctype):
	if is_blocked(doctype):
		raise ToolError(_("DocType {0} is not available to the assistant").format(doctype))


def _doc_dict(doc):
	_refuse_blocked(doc.doctype)
	check_document_references(frappe.get_meta(doc.doctype), doc)
	return stripped_document(doc)


def _convert(value, known=None, depth=0):
	"""Documents (also nested in lists / dicts / iterators) become stripped dicts; blocked DocTypes
	are refused. `known` caches which `doctype` values name a DocType during one conversion."""
	if known is None:
		known = {}
	if depth > 20:
		raise ToolError(_("The action returned a value nested too deeply"))
	if isinstance(value, BaseDocument):
		return _doc_dict(value)
	if isinstance(value, dict):
		doctype = value.get("doctype")
		if isinstance(doctype, str):
			_refuse_blocked(doctype)
		out = {k: _convert(v, known, depth + 1) for k, v in value.items()}
		if isinstance(doctype, str):
			if doctype not in known:
				known[doctype] = bool(canonical_name("DocType", doctype))
			if known[doctype]:
				out = strip_secrets(doctype, out)
		return out
	if isinstance(value, str | bytes | bytearray):
		return value
	if isinstance(value, Iterable):
		# lists, tuples, sets, generators, dict views, ...: materialise so every item is converted
		return [_convert(v, known, depth + 1) for v in value]
	return value


def _messages():
	"""Success messages of the action (msgprint), HTML stripped and de-duplicated; then cleared."""
	seen, out = set(), []
	for message in _logged_messages():
		if message not in seen:
			seen.add(message)
			out.append(message)
	frappe.clear_messages()
	return out


def _check_binding(fn, label, *args, **kwargs):
	"""Refuse a call whose arguments do not fit `fn`'s signature, before it runs (a TypeError from
	inside the function would be reported as an internal error)."""
	try:
		signature = inspect.signature(fn)
	except (TypeError, ValueError):
		return
	try:
		signature.bind(*args, **kwargs)
	except TypeError:
		params = ", ".join(str(p) for p in signature.parameters.values())
		raise ToolError(_("Wrong arguments for {0}: expected ({1})").format(label, params)) from None


def _call_module(method, args):
	fn = resolve_method(method)
	# call the checked object itself (no second lookup by name); get_newargs drops unknown kwargs
	# and ignore_permissions / flags, as frappe.call does
	newargs = frappe.get_newargs(fn, args)
	_check_binding(fn, method, **newargs)
	return fn(**newargs)


def _call_document(doctype, name, doc_method, args, audit_method):
	meta = check_doctype(doctype, "read")
	check_write_blocked(meta.name)
	doc = _load(meta, name, "read")
	cls = type(doc)
	if isinstance(doc_method, str) and IDENTIFIER_RE.match(doc_method):
		audit_method["value"] = f"{cls.__module__}.{cls.__name__}.{doc_method}"
	refusal = ToolError(_("{0} is not an allowed action").format(repr(doc_method)))
	fn = _doc_method(cls, doc_method)
	if fn is None:
		raise refusal
	bound = getattr(doc, doc_method, None)
	# an instance attribute must not shadow the checked function
	if getattr(bound, "__func__", None) is not fn:
		raise refusal
	params = list(inspect.signature(bound).parameters)
	# the same argument passing as frappe.handler.run_doc_method
	if not params:
		_check_binding(bound, doc_method)
		result = doc.run_method(doc_method)
	elif "args" in params:
		_check_binding(bound, doc_method, args)
		result = doc.run_method(doc_method, args)
	else:
		newargs = frappe.get_newargs(bound, args)
		_check_binding(bound, doc_method, **newargs)
		result = doc.run_method(doc_method, **newargs)
	return doc, result


def _is_draft(docstatus):
	return docstatus in (None, 0)


def _save_new(doc, values, logged_args):
	"""Insert the unsaved document an action returned (e.g. a mapper) as a draft.

	The document is rebuilt from its plain data, as the UI round-trip does, so that flags the
	mapper set (ERPNext sets ignore_permissions) cannot weaken the insert. Field guards apply to the
	caller's `values` only; mapper-populated fields come from Frappe itself.
	"""
	if not isinstance(doc, Document) or not doc.is_new():
		raise ToolError(_("save=true needs an action that returns a new, unsaved document"))
	_refuse_blocked(doc.doctype)
	if isinstance(values, dict) and canonical_name("DocType", doc.doctype):
		logged_args["values"] = redact(strip_secrets(doc.doctype, copy.deepcopy(values)))
	if not _is_draft(doc.docstatus) or not all(_is_draft(row.docstatus) for row in doc.get_all_children()):
		raise ToolError(_("save=true only inserts drafts; the action returned a submitted document"))
	meta = _check_doctype(doc.doctype, "create")
	_not_single(meta)
	dropped = []
	clean = _clean_values(meta, values, dropped=dropped)

	new_doc = frappe.get_doc(json.loads(frappe.as_json(doc.as_dict())))
	for target in (new_doc, *new_doc.get_all_children()):
		target.flags = frappe._dict()
	# an action may also have set the global flag; never insert with it
	frappe.flags.ignore_permissions = False
	_apply(new_doc, clean)
	check_document_references(meta, new_doc)
	new_doc.insert(ignore_permissions=False, ignore_links=False, ignore_mandatory=False)
	safety.tag(new_doc)
	new_doc.flags.mcp_dropped = dropped
	return new_doc


def run_action(*, method=None, doctype=None, name=None, doc_method=None, args=None, save=False, values=None):
	return _run_action(
		"run_action",
		method=method,
		doctype=doctype,
		name=name,
		doc_method=doc_method,
		args=args,
		save=save,
		values=values,
	)


def _run_action(
	tool,
	*,
	method=None,
	doctype=None,
	name=None,
	doc_method=None,
	args=None,
	save=False,
	values=None,
	expect=None,
):
	"""The shared body of run_action, make_document, press_button and set_role_permission: one set of
	checks, one audit row per attempt, drafts saved with the caller's permissions. `expect`: the
	DocType the action must return (make_document)."""
	module_form = method is not None
	document_form = doctype is not None or name is not None or doc_method is not None
	audit_method = {"value": method if module_form else doc_method}

	call_args = {
		"method": method,
		"doctype": doctype,
		"name": name,
		"doc_method": doc_method,
		"args": redact(args),
		"save": save,
		"values": redact(values),
	}
	logged_args = {k: v for k, v in call_args.items() if v not in (None, False)}

	# an action may leave frappe.flags.ignore_permissions on: never let it outlive the call
	prior_ignore_permissions = frappe.flags.ignore_permissions

	def work():
		if module_form == document_form or (document_form and not (doctype and name and doc_method)):
			raise ToolError(_("Pass either method, or doctype + name + doc_method"))
		if values is not None and not save:
			raise ToolError(_("values can only be given with save=true"))
		clean_args = _clean_args(args)
		if module_form:
			source, result = None, _call_module(method, clean_args)
		else:
			source, result = _call_document(doctype, name, doc_method, clean_args, audit_method)
		if expect and getattr(result, "doctype", None) != expect:
			raise ToolError(
				_("The conversion returned {0}, not {1}").format(
					getattr(result, "doctype", type(result).__name__), expect
				)
			)
		# convert / save the result with the caller's permissions, not the action's
		frappe.flags.ignore_permissions = prior_ignore_permissions
		comments = [(source, f"Ran {doc_method}")] if source is not None else []
		if save:
			created = _save_new(result, values, logged_args)
			comments.append((created, "Created"))
			converted = _with_notes(_result(created), created, created.flags.mcp_dropped or [])
		else:
			converted = jsonable(_convert(result))
		# over the cap the call fails and is rolled back, so nothing changes unseen
		output = check_result_size({"result": converted, "messages": _messages()})
		return None, comments, output

	def summarize(output):
		if save:
			created = output["result"]
			logged = {"name": created.get("name"), "docstatus": created.get("docstatus")}
			return created.get("doctype"), created.get("name"), logged
		return doctype, name, None

	try:
		return _run(
			tool,
			call_args,
			work,
			method=lambda: audit_method["value"],
			logged_args=logged_args,
			summarize=summarize,
		)
	finally:
		frappe.flags.ignore_permissions = prior_ignore_permissions


# ---------------------------------------------------------------- specific actions

# conversions that live in the target's module instead of the source's, called with (dt, dn),
# and the source DocTypes they accept
CROSS_MAPPERS = {
	"Payment Entry": (
		"erpnext.accounts.doctype.payment_entry.payment_entry.get_payment_entry",
		{
			"Sales Invoice",
			"Purchase Invoice",
			"Sales Order",
			"Purchase Order",
			"Expense Claim",
			"Employee Advance",
			"Dunning",
		},
	),
}


def _doctype_from_function(fn_name):
	"""make_sales_invoice -> 'Sales Invoice' when that DocType exists."""
	if not fn_name.startswith(("make_", "get_")):
		return None
	target = fn_name.split("_", 1)[1].replace("_", " ")
	# the stored name, with its own capitals ("Request for Quotation", not "Request For Quotation")
	return frappe.db.get_value("DocType", {"name": target}, "name")


def _conversions(meta):
	"""{target DocType: dotted mapper} for the documents this DocType's records can be turned into."""
	out = {}
	module = _controller_module(meta)
	whitelisted = _whitelisted()
	if module is not None:
		for fn_name, fn in sorted(vars(module).items()):
			if not inspect.isfunction(fn) or fn.__module__ != module.__name__ or fn not in whitelisted:
				continue
			target = _doctype_from_function(fn_name)
			params = list(inspect.signature(fn).parameters)
			dotted = f"{module.__name__}.{fn_name}"
			if target and target != meta.name and "source_name" in params and not is_method_blocked(dotted):
				out[target] = dotted
	for target, (dotted, sources) in CROSS_MAPPERS.items():
		if (
			meta.name not in sources
			or target in out
			or not frappe.db.exists("DocType", target)
			or is_method_blocked(dotted)
		):
			continue
		try:
			fn = frappe.get_attr(dotted)
		except Exception:
			continue
		if {"dt", "dn"} <= set(inspect.signature(fn).parameters):
			out[target] = dotted
	return out


def make_document(*, from_doctype, from_name, to_doctype, values=None, save=True):
	check_write_access()  # say so first, before looking anything up
	meta = check_doctype(from_doctype, "read")
	_load(meta, from_name, "read")  # the caller must be able to read the source document
	conversions = _conversions(meta)
	dotted = conversions.get(to_doctype)
	if not dotted:
		raise ToolError(
			_("{0} cannot be turned into {1} here. It can become: {2}").format(
				meta.name, to_doctype, ", ".join(sorted(conversions)) or _("nothing")
			)
		)
	params = set(inspect.signature(frappe.get_attr(dotted)).parameters)
	args = {"source_name": from_name} if "source_name" in params else {"dt": meta.name, "dn": from_name}
	return _run_action("make_document", method=dotted, args=args, save=save, values=values, expect=to_doctype)


def press_button(*, doctype, name, button, args=None):
	return _run_action("press_button", doctype=doctype, name=name, doc_method=button, args=args)


_PM = "frappe.core.page.permission_manager.permission_manager."


def get_role_permissions(*, doctype=None, role=None):
	if not doctype and not role:
		raise ToolError(_("Pass doctype or role"))
	result = _call_module(
		_PM + "get_permissions", {k: v for k, v in {"doctype": doctype, "role": role}.items() if v}
	)
	return jsonable({"permissions": _convert(result)})


def set_role_permission(*, action, doctype, role, permlevel=0, right=None, value=None):
	if action == "add":
		method, args = _PM + "add", {"parent": doctype, "role": role, "permlevel": permlevel}
	elif action == "update":
		if right not in PERMISSION_RIGHTS or value not in (0, 1):
			raise ToolError(
				_("update needs right (one of {0}) and value 0 or 1").format(", ".join(PERMISSION_RIGHTS))
			)
		method = _PM + "update"
		args = {"doctype": doctype, "role": role, "permlevel": permlevel, "ptype": right, "value": value}
	elif action == "remove":
		method, args = _PM + "remove", {"doctype": doctype, "role": role, "permlevel": permlevel}
	else:
		raise ToolError(_("action must be add, update or remove"))
	res = _run_action("set_role_permission", method=method, args=args)
	# the Role Permissions Manager returns nothing, so report the rule as it now stands
	res["rule"] = _role_rule(doctype, role, permlevel)
	return res


def _role_rule(doctype, role, permlevel):
	"""The role's rule on the DocType at this level after the change: its rights, or None when the
	role has none there. Custom rules replace the standard ones once a DocType has any."""
	source = "Custom DocPerm" if frappe.db.exists("Custom DocPerm", {"parent": doctype}) else "DocPerm"
	rows = frappe.get_all(
		source,
		filters={"parent": doctype, "role": role, "permlevel": cint(permlevel)},
		fields=["if_owner", *PERMISSION_RIGHTS],
	)
	if not rows:
		return None
	return {"role": role, "permlevel": cint(permlevel), **{k: cint(v) for k, v in rows[0].items()}}


PERMISSION_RIGHTS = (
	"read",
	"write",
	"create",
	"delete",
	"submit",
	"cancel",
	"amend",
	"report",
	"export",
	"import",
	"print",
	"email",
	"share",
	"select",
)


# ---------------------------------------------------------------- registry

ACTION_TOOLS = {
	"list_actions": {
		"func": list_actions,
		"description": (
			"List what can be done with a DocType's documents: conversions (the documents one can be "
			"turned into, e.g. Sales Order -> Sales Invoice) and buttons (whitelisted methods of a "
			"document, kind 'document'). Kind 'module' functions run only where the site allows generic "
			"actions. Changes nothing."
		),
		"inputSchema": schema(
			{"doctype": {"type": "string", "description": "Exact DocType name, e.g. 'Sales Order'"}},
			["doctype"],
		),
		"annotations": READ_ANNOTATIONS,
	},
	"make_document": {
		"func": make_document,
		"title": "Make Document",
		"description": (
			"Turn one document into the next one in its flow, the way the form's Create button does: "
			"Quotation -> Sales Order, Sales Order -> Delivery Note or Sales Invoice, Purchase Order -> "
			"Purchase Receipt or Purchase Invoice, an invoice -> Payment Entry, Material Request -> Purchase "
			"Order, and the other conversions a DocType offers. Lines, quantities and links carry over. "
			"Saved as a draft (save false only previews it); values changes fields first, e.g. bill_no on "
			"a Purchase Invoice."
		),
		"inputSchema": schema(
			{
				"from_doctype": {"type": "string", "description": "The source DocType, e.g. 'Sales Order'"},
				"from_name": {"type": "string", "description": "The source document's name"},
				"to_doctype": {"type": "string", "description": "The DocType to make, e.g. 'Sales Invoice'"},
				"values": {
					"type": "object",
					"description": "Fields to set on the new document before saving",
				},
				"save": {
					"type": "boolean",
					"description": "Save as a draft (default true); false returns a preview",
				},
			},
			["from_doctype", "from_name", "to_doctype"],
		),
		"annotations": WRITE_ANNOTATIONS,
	},
	"press_button": {
		"func": press_button,
		"title": "Press Button",
		"description": (
			"Press one of a document's own buttons, i.e. run a whitelisted method of that document as "
			"the signed-in user, e.g. Payroll Entry 'fill_employee_details' or Document Naming Settings "
			"'update_series'. Returns {result, messages}."
		),
		"inputSchema": schema(
			{
				"doctype": {"type": "string", "description": "Exact DocType name"},
				"name": {
					"type": "string",
					"description": "Exact document name (the DocType's name for a settings page)",
				},
				"button": {"type": "string", "description": "The document's whitelisted method name"},
				"args": {"type": "object", "description": "Arguments the method takes, if any"},
			},
			["doctype", "name", "button"],
		),
		"annotations": WRITE_ANNOTATIONS,
	},
	"get_role_permissions": {
		"func": get_role_permissions,
		"title": "Get Role Permissions",
		"description": (
			"Administration (MCP Settings > Administration Roles): the role permission rules of a DocType "
			"or a role, as the Role Permissions Manager shows them. Changes nothing."
		),
		"inputSchema": schema({"doctype": {"type": "string"}, "role": {"type": "string"}}),
		"annotations": READ_ANNOTATIONS,
	},
	"set_role_permission": {
		"func": set_role_permission,
		"title": "Set Role Permission",
		"description": (
			"Administration (MCP Settings > Administration Roles): add a role to a DocType's permissions "
			"(action add), switch one right on or off (action update, with right and value 1 or 0), or "
			"remove the role's rule (action remove), through the Role Permissions Manager."
		),
		"inputSchema": schema(
			{
				"action": {"type": "string", "enum": ["add", "update", "remove"]},
				"doctype": {"type": "string"},
				"role": {"type": "string"},
				"permlevel": {"type": "integer", "minimum": 0, "maximum": 9},
				"right": {"type": "string", "enum": list(PERMISSION_RIGHTS)},
				"value": {"type": "integer", "enum": [0, 1]},
			},
			["action", "doctype", "role"],
		),
		"annotations": WRITE_ANNOTATIONS,
	},
	"run_action": {
		"setting": "allow_run_action",
		"func": run_action,
		"description": (
			"Advanced (offered only when MCP Settings > Allow Generic Actions is on): run any whitelisted "
			"Frappe function as the signed-in user. Either "
			"method (dotted path, e.g. 'erpnext.selling.doctype.sales_order.sales_order.make_sales_invoice') "
			"or doctype + name + doc_method (a whitelisted method of that document), plus args. "
			"Returns {result, messages}: the function's result and the messages it showed. "
			"Mapper actions (make_sales_invoice, get_payment_entry, ...) return a new unsaved document: "
			"save=true (optionally with values to change fields first) inserts it as a draft."
		),
		"inputSchema": schema(
			{
				"method": {"type": "string", "description": "Dotted path of a whitelisted function"},
				"doctype": {"type": "string", "description": "Exact DocType name (document form)"},
				"name": {"type": "string", "description": "Exact document name (document form)"},
				"doc_method": {
					"type": "string",
					"description": "Whitelisted document method (document form)",
				},
				"args": {"type": "object", "description": "Keyword arguments for the function or method"},
				"save": {
					"type": "boolean",
					"description": "Insert the new unsaved document the action returns, as a draft",
				},
				"values": {
					"type": "object",
					"description": "With save=true: field values to set on the returned document before saving",
				},
			}
		),
		"annotations": WRITE_ANNOTATIONS,
	},
}
