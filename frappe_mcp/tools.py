"""MCP tool registry and the read-only tools. Each tool takes its schema arguments as keyword arguments and returns a
JSON-serialisable dict.

All data access runs as the session user through Frappe's permission-checked APIs
(`frappe.get_list`, `doc.check_permission`, `frappe.desk.query_report.run`).
"""

import json

import frappe
from frappe import _
from frappe.permissions import get_doctypes_with_read
from frappe.utils import getdate

from frappe_mcp import report_defaults, safety
from frappe_mcp.actions import ACTION_TOOLS
from frappe_mcp.agent_tasks import AGENT_TASK_TOOLS
from frappe_mcp.allocate_tools import ALLOCATE_TOOLS
from frappe_mcp.approval_tools import APPROVAL_TOOLS
from frappe_mcp.apps import APP_MAP_TOOLS, app_tools
from frappe_mcp.attachments import ATTACHMENT_TOOLS
from frappe_mcp.attendance_tools import ATTENDANCE_TOOLS
from frappe_mcp.balance_sheet_tools import BALANCE_SHEET_TOOLS
from frappe_mcp.bank_book_tools import BANK_BOOK_TOOLS
from frappe_mcp.bank_tools import BANK_TOOLS
from frappe_mcp.basis import answer_basis
from frappe_mcp.business_tools import BUSINESS_TOOLS
from frappe_mcp.buying_tools import BUYING_TOOLS
from frappe_mcp.cancel_tools import CANCEL_TOOLS
from frappe_mcp.cash_flow_tools import CASH_FLOW_TOOLS
from frappe_mcp.compare_tools import COMPARE_TOOLS
from frappe_mcp.compliance_status import COMPLIANCE_TOOLS
from frappe_mcp.dashboard_tools import DASHBOARD_TOOLS
from frappe_mcp.day_tools import DAY_TOOLS
from frappe_mcp.docs_tools import DOCS_TOOLS
from frappe_mcp.error_tools import ERROR_TOOLS
from frappe_mcp.exchange_tools import EXCHANGE_TOOLS
from frappe_mcp.explain_tools import EXPLAIN_TOOLS
from frappe_mcp.gratuity_tools import GRATUITY_TOOLS
from frappe_mcp.guards import (
	NON_DATA_FIELDTYPES,
	QUERY_ONLY_FIELDS,
	STANDARD_FIELDS,
	TABLE_FIELDTYPES,
	ToolError,
	add_reference_filters,
	blocked_doctypes,
	canonical_name,
	check_doctype,
	check_document_references,
	check_result_size,
	child_readable_permlevels,
	clamp_limit,
	get_fieldtype,
	is_blocked,
	no_permission,
	parse_order_by,
	readable_permlevels,
	reference_fields,
	split_fields,
	strip_secrets,
	stripped_document,
	to_tool_error,
	validate_fields,
	validate_filters,
)
from frappe_mcp.howto_tools import HOWTO_TOOLS
from frappe_mcp.hr_tools import HR_TOOLS
from frappe_mcp.leave_tools import LEAVE_TOOLS
from frappe_mcp.master_tools import MASTER_TOOLS
from frappe_mcp.metric_alerts import METRIC_TOOLS
from frappe_mcp.payroll_tools import PAYROLL_TOOLS
from frappe_mcp.people_tools import PEOPLE_TOOLS
from frappe_mcp.playbooks import PLAYBOOK_TOOLS
from frappe_mcp.profile_tools import PROFILE_TOOLS
from frappe_mcp.profit_tools import PROFIT_TOOLS
from frappe_mcp.receivable_tools import RECEIVABLE_TOOLS
from frappe_mcp.report_delivery import DELIVERY_TOOLS
from frappe_mcp.report_pdf import REPORT_FILE_TOOLS
from frappe_mcp.row_tools import ROW_TOOLS
from frappe_mcp.sales_tools import SALES_TOOLS
from frappe_mcp.search_tools import SEARCH_TOOLS
from frappe_mcp.settings import get_settings
from frappe_mcp.site_tools import SITE_TOOLS
from frappe_mcp.stock_tools import STOCK_TOOLS
from frappe_mcp.summary_tools import SUMMARY_TOOLS
from frappe_mcp.support_tools import SUPPORT_TOOLS
from frappe_mcp.tax_tools import TAX_TOOLS
from frappe_mcp.tds_tools import TDS_TOOLS
from frappe_mcp.undo_tools import UNDO_TOOLS
from frappe_mcp.utils import jsonable, schema, sql_function
from frappe_mcp.valuation_tools import VALUATION_TOOLS
from frappe_mcp.workflow_tools import WORKFLOW_TOOLS
from frappe_mcp.write_tools import READ_ANNOTATIONS, WRITE_TOOLS

MAX_LISTED = 300
AGGREGATE_FUNCTIONS = ("sum", "avg", "min", "max", "count")
NUMERIC_FIELDTYPES = {"Int", "Float", "Currency", "Percent", "Duration", "Rating"}
ORDERABLE_FIELDTYPES = NUMERIC_FIELDTYPES | {"Date", "Datetime", "Time"}
HIDDEN_DESCRIBE_FIELDTYPES = (NON_DATA_FIELDTYPES - TABLE_FIELDTYPES) | {"Password"}


def _matches(text, search):
	return not search or search.lower() in (text or "").lower()


def _not_single(meta):
	if meta.issingle:
		raise ToolError(_("{0} is a single DocType; use get_document with name {0}").format(meta.name))


# ---------------------------------------------------------------- tools


def _app_modules(app):
	"""Module names of an installed app, for the `app` filter of the listing tools."""
	if app is None:
		return None
	if app not in frappe.get_installed_apps():
		raise ToolError(
			_("App {0} is not installed. Installed: {1}").format(app, ", ".join(frappe.get_installed_apps()))
		)
	return set(frappe.get_all("Module Def", filters={"app_name": app}, pluck="name"))


def list_doctypes(*, search=None, module=None, app=None):
	app_modules = _app_modules(app)
	rows = frappe.get_all(
		"DocType",
		filters={"istable": 0, "is_virtual": 0},
		fields=["name", "module", "description", "is_submittable", "issingle"],
		order_by="name asc",
	)
	# cheap pre-filter from role permissions; has_permission below stays authoritative
	candidates = None
	if frappe.session.user != "Administrator":
		candidates = set(get_doctypes_with_read())
	out = []
	truncated = False
	for row in rows:
		if candidates is not None and row.name not in candidates:
			continue
		if not (_matches(row.name, search) or _matches(row.description, search)):
			continue
		if module and row.module != module:
			continue
		if app_modules is not None and row.module not in app_modules:
			continue
		if is_blocked(row.name) or not frappe.has_permission(row.name, "read"):
			continue
		if len(out) >= MAX_LISTED:
			truncated = True
			break
		out.append(row)
	return jsonable({"doctypes": out, "truncated": truncated})


_UNSET = object()


def _describe_fields(meta, permlevels=_UNSET):
	"""Child tables have no permissions of their own: they inherit the parent's readable permlevels."""
	if permlevels is _UNSET:
		permlevels = readable_permlevels(meta)
	fields, child_tables = [], []
	for df in meta.fields:
		if df.fieldtype in HIDDEN_DESCRIBE_FIELDTYPES:
			continue
		if permlevels is not None and (df.permlevel or 0) not in permlevels:
			continue
		if df.fieldtype in TABLE_FIELDTYPES:
			if df.options and not is_blocked(df.options):
				child_tables.append(
					{
						"fieldname": df.fieldname,
						"label": df.label,
						"doctype": df.options,
						"fields": _describe_fields(frappe.get_meta(df.options), permlevels)[0],
					}
				)
			continue
		fields.append(
			{
				"fieldname": df.fieldname,
				"label": df.label,
				"fieldtype": df.fieldtype,
				"options": df.options,
				"reqd": df.reqd,
				"in_list_view": df.in_list_view,
			}
		)
	return fields, child_tables


def describe_doctype(*, doctype):
	meta = check_doctype(doctype)
	fields, child_tables = _describe_fields(meta)
	return jsonable(
		{
			"name": meta.name,
			"module": meta.module,
			"description": meta.description,
			"is_submittable": meta.is_submittable,
			"issingle": meta.issingle,
			"title_field": meta.title_field,
			"standard_fields": [*STANDARD_FIELDS, *QUERY_ONLY_FIELDS],
			"fields": fields,
			"child_tables": child_tables,
		}
	)


def _default_fields(meta):
	permlevels = readable_permlevels(meta)
	fields = ["name"]

	def _add(fieldname):
		if fieldname and fieldname not in fields:
			try:
				get_fieldtype(meta, fieldname, permlevels)
			except ToolError:
				return
			fields.append(fieldname)

	_add(meta.title_field)
	for df in [d for d in meta.fields if d.in_list_view][:8]:
		_add(df.fieldname)
	return fields


def search_documents(*, doctype, filters=None, fields=None, order_by=None, limit=None, start=None):
	meta = check_doctype(doctype)
	doctype = meta.name
	_not_single(meta)
	asked = validate_filters(doctype, filters)
	filters = add_reference_filters(meta, asked)
	fields, skipped = split_fields(doctype, fields)
	fields = fields or _default_fields(meta)
	order_by = parse_order_by(doctype, order_by)
	limit = clamp_limit(limit)
	try:
		start = max(0, int(start or 0))
	except (TypeError, ValueError):
		raise ToolError(_("start must be an integer"))

	rows = frappe.get_list(
		doctype,
		filters=filters,
		fields=fields,
		order_by=order_by,
		limit_start=start,
		limit_page_length=limit,
	)
	result = {"doctype": doctype, "rows": rows, "count_returned": len(rows), "limit": limit, "start": start}
	total = start + len(rows)
	if len(rows) == limit:  # a full page: there may be more, so count them for "top 10 of 214"
		count = frappe.get_list(doctype, filters=filters, fields=[sql_function("count", "name", "count")])
		total = int(count[0].count if count else total)
	result["basis"] = answer_basis(meta, asked, shown=len(rows), total=total)
	if skipped:
		# answered without them instead of failing; the reasons name the closest real fields
		result["skipped_fields"] = skipped
	return jsonable(result)


def get_document(*, doctype, name):
	meta = check_doctype(doctype)
	doctype = meta.name
	if not isinstance(name, str) or not name:
		raise ToolError(_("name must be a non-empty string"))
	if meta.issingle:
		name = doctype
	elif not frappe.db.exists(doctype, name):
		raise ToolError(_("{0} {1} not found").format(doctype, name))

	doc = frappe.get_doc(doctype, name)
	if not doc.has_permission("read"):
		raise no_permission(doc, "read")
	check_document_references(meta, doc)
	return check_result_size(jsonable(stripped_document(doc)))


def count_documents(*, doctype, filters=None):
	meta = check_doctype(doctype)
	doctype = meta.name
	_not_single(meta)
	asked = validate_filters(doctype, filters)
	filters = add_reference_filters(meta, asked)
	rows = frappe.get_list(doctype, filters=filters, fields=[sql_function("count", "name", "count")])
	count = int(rows[0].count if rows else 0)
	return {"doctype": doctype, "count": count, "basis": answer_basis(meta, asked, total=count)}


PERIODS = ("day", "week", "month", "quarter", "year")
# rows of daily groups read before bucketing into weeks, months, quarters or years (about 13 years of days)
MAX_PERIOD_SOURCE_ROWS = 5000


def _period_key(value, period):
	d = getdate(value)
	if period == "day":
		return str(d)
	if period == "week":
		y, w, _ = d.isocalendar()
		return f"{y}-W{w:02d}"
	if period == "month":
		return f"{d.year}-{d.month:02d}"
	if period == "quarter":
		return f"{d.year}-Q{(d.month - 1) // 3 + 1}"
	return str(d.year)


def _bucket(rows, group_by, period, metrics):
	"""Daily (or per-timestamp) groups folded into periods; avg comes from the sums and counts."""
	out = {}
	for row in rows:
		value = row.get(group_by)
		key = _period_key(value, period) if value else None
		acc = out.setdefault(key, {"period": key})
		for fn, field, alias in metrics:
			v = row.get(alias)
			if fn == "count":
				acc[alias] = acc.get(alias, 0) + (v or 0)
			elif fn == "sum":
				acc[alias] = acc.get(alias, 0) + (v or 0)
			elif fn == "avg":
				acc[f"_sum_{field}"] = acc.get(f"_sum_{field}", 0) + (row.get(f"_sum_{field}") or 0)
				acc[f"_count_{field}"] = acc.get(f"_count_{field}", 0) + (row.get(f"_count_{field}") or 0)
			elif v is not None:
				acc[alias] = (
					v
					if alias not in acc or acc[alias] is None
					else (min if fn == "min" else max)(acc[alias], v)
				)
	result = []
	for acc in out.values():
		for fn, field, alias in metrics:
			if fn == "avg":
				n = acc.pop(f"_count_{field}", 0)
				total = acc.pop(f"_sum_{field}", 0)
				acc[alias] = (total / n) if n else None
			if fn in ("sum", "avg") and isinstance(acc.get(alias), float):
				acc[alias] = round(acc[alias], 6)  # drop float noise from adding many rows
		result.append(acc)
	return sorted(result, key=lambda r: (r["period"] is None, r["period"] or ""))


def _child_table(meta, child, permlevels):
	"""The child DocType meta behind table field `child` of `meta`, or a ToolError naming the real tables."""
	df = meta.get_field(child) if isinstance(child, str) else None
	if not df or df.fieldtype not in TABLE_FIELDTYPES:
		tables = [
			f"{d.fieldname} ({d.options})" for d in meta.get_table_fields() if not is_blocked(d.options)
		]
		raise ToolError(
			_("{0} has no child table {1}. Its tables: {2}").format(
				meta.name, repr(child), ", ".join(tables) or _("none")
			)
		)
	if is_blocked(df.options) or (permlevels is not None and (df.permlevel or 0) not in permlevels):
		raise ToolError(_("Field {0} is not available").format(child))
	return frappe.get_meta(df.options)


class _Fields:
	"""Field names of an aggregate, resolved to the parent or (with `child`) the child table.

	Without a child, names are the parent's plain fieldnames. With one, a name means the child row's
	field when the child has it, else the parent's; 'parent.<field>' always means the parent's.
	"""

	def __init__(self, meta, permlevels, child_meta=None, child_permlevels=None):
		self.meta, self.permlevels = meta, permlevels
		self.child_meta, self.child_permlevels = child_meta, child_permlevels

	def meta_of(self, name):
		"""The DocType meta that holds field `name` as resolve() reads it (the child row's or the parent's)."""
		if self.child_meta is None:
			return self.meta
		if name.startswith("parent."):
			return self.meta
		return self.child_meta if self.child_meta.get_field(name) else self.meta

	def resolve(self, name):
		"""(fieldtype, sql column, output name)."""
		if not isinstance(name, str):
			raise ToolError(_("Invalid field name: {0}").format(repr(name)))
		if self.child_meta is None:
			return get_fieldtype(self.meta, name, self.permlevels), name, name
		if name.startswith("parent."):
			field = name[len("parent.") :]
			return get_fieldtype(self.meta, field, self.permlevels), f"`tab{self.meta.name}`.`{field}`", field
		try:
			fieldtype = get_fieldtype(self.child_meta, name, self.child_permlevels)
			return fieldtype, f"`tab{self.child_meta.name}`.`{name}`", name
		except ToolError as child_error:
			try:
				fieldtype = get_fieldtype(self.meta, name, self.permlevels)
			except ToolError:
				raise child_error from None
			return fieldtype, f"`tab{self.meta.name}`.`{name}`", name


# most records whose names are looked up for one answer
MAX_TITLE_LOOKUPS = 500


def _equals_filter(filters, fieldname):
	"""The value `fieldname` is pinned to by an '=' filter (dict or list form), or None."""
	if isinstance(filters, dict):
		v = filters.get(fieldname)
		if isinstance(v, list | tuple):
			return v[1] if len(v) == 2 and v[0] == "=" else None
		return v if isinstance(v, str) else None
	for f in filters or []:
		if isinstance(f, list | tuple) and len(f) >= 3 and f[-3] == fieldname and f[-2] == "=":
			return f[-1] if isinstance(f[-1], str) else None
	return None


def link_titles(meta, fieldname, values, filters=None):
	"""{id: title} for the records a Link field points at, where their DocType has a title field (customer
	name, supplier name, employee name, item name) that differs from the ID. Many sites number their
	customers (300007), so an answer that only carries the ID is unreadable. A Dynamic Link (party) is
	followed when the filters pin its type (party_type = Customer). Only titles the user may read; {} when
	there are none."""
	df = meta.get_field(fieldname)
	if not df or not df.options:
		return {}
	target = df.options
	if df.fieldtype == "Dynamic Link":
		target = _equals_filter(filters, df.options)
	elif df.fieldtype != "Link":
		return {}
	if not target or is_blocked(target) or not frappe.db.exists("DocType", target):
		return {}
	target_meta = frappe.get_meta(target)
	title = target_meta.title_field
	title_df = target_meta.get_field(title) if title and title != "name" else None
	if not title_df or target_meta.issingle:
		return {}
	levels = readable_permlevels(target_meta)
	if levels is not None and (title_df.permlevel or 0) not in levels:
		return {}
	names = list(dict.fromkeys(v for v in values if isinstance(v, str) and v))[:MAX_TITLE_LOOKUPS]
	if not names:
		return {}
	try:
		rows = frappe.get_list(
			target, filters={"name": ["in", names]}, fields=["name", title], limit_page_length=len(names)
		)
	except frappe.PermissionError:
		frappe.clear_last_message()
		return {}
	return {r.name: r.get(title) for r in rows if r.get(title) and r.get(title) != r.name}


def _add_titles(rows, meta, fieldname, key, filters):
	"""Put the record's name next to its ID in each row, as <key>_title, where it differs."""
	titles = link_titles(meta, fieldname, [r.get(key) for r in rows], filters)
	if titles:
		for r in rows:
			t = titles.get(r.get(key))
			if t:
				r[f"{key}_title"] = t
	return rows


def _aggregate_select(function, column, alias, qualified):
	if not qualified:
		return sql_function(function, column, alias)
	# a child-table column needs its table name: v16's query engine takes it in backtick form
	# (`tabChild`.`field`) inside a function and joins the child through the child filter that
	# aggregate always adds
	if int(frappe.__version__.split(".")[0]) >= 16:
		return {function.upper(): column, "as": alias}
	return f"{function.lower()}({column}) as {alias}"


def aggregate(
	*,
	doctype,
	metrics,
	group_by=None,
	filters=None,
	order_by=None,
	limit=None,
	period=None,
	child=None,
	row_cap=None,
):
	# row_cap is for other tools of this app that need every group (never in the input schema, so a
	# client cannot send it); the tool itself stays capped by MCP Settings

	meta = check_doctype(doctype)
	doctype = meta.name
	_not_single(meta)
	permlevels = readable_permlevels(meta)
	child_meta = _child_table(meta, child, permlevels) if child is not None else None
	fields_of = _Fields(
		meta,
		permlevels,
		child_meta,
		child_readable_permlevels(child_meta, doctype) if child_meta else None,
	)
	qualified = child_meta is not None

	if not isinstance(metrics, list) or not metrics or len(metrics) > 10:
		raise ToolError(_("metrics must be a list of 1 to 10 {function, field} objects"))

	# models often send one field as a list
	if isinstance(group_by, list):
		if len(group_by) != 1 or not isinstance(group_by[0], str):
			raise ToolError(_("group_by takes one field"))
		group_by = group_by[0]
	if period is not None:
		if period not in PERIODS:
			raise ToolError(_("period must be one of {0}").format(", ".join(PERIODS)))
		if group_by is None:
			raise ToolError(_("period needs group_by set to a date field, e.g. posting_date"))

	fields, aliases, folded = [], [], []
	group_col = group_key = None
	if group_by is not None:
		group_type, group_col, group_key = fields_of.resolve(group_by)
		if period is not None and group_type not in ("Date", "Datetime"):
			raise ToolError(_("period needs a date field; {0} is {1}").format(group_by, group_type))
		fields.append(f"{group_col} as {group_key}" if qualified else group_col)

	for metric in metrics:
		if not isinstance(metric, dict) or set(metric) - {"function", "field"}:
			raise ToolError(_("Each metric must be an object {function, field}"))
		fn = metric.get("function")
		if not isinstance(fn, str) or fn.lower() not in AGGREGATE_FUNCTIONS:
			raise ToolError(
				_("Unsupported function {0}. Allowed: {1}").format(repr(fn), ", ".join(AGGREGATE_FUNCTIONS))
			)
		fn = fn.lower()
		fieldtype, column, field = fields_of.resolve(metric.get("field") or "name")
		if fn in ("sum", "avg") and fieldtype not in NUMERIC_FIELDTYPES:
			raise ToolError(_("{0} needs a numeric field; {1} is {2}").format(fn, field, fieldtype))
		if fn in ("min", "max") and fieldtype not in ORDERABLE_FIELDTYPES:
			raise ToolError(_("{0} needs a numeric or date field; {1} is {2}").format(fn, field, fieldtype))
		alias = f"{fn}_{field}"
		if alias in aliases:
			continue
		aliases.append(alias)
		folded.append((fn, field, alias))
		if period is not None and fn == "avg":
			# an average of averages is wrong: fold sums and counts, divide at the end
			fields.append(_aggregate_select("sum", column, f"_sum_{field}", qualified))
			fields.append(_aggregate_select("count", column, f"_count_{field}", qualified))
		else:
			fields.append(_aggregate_select(fn, column, alias, qualified))

	asked = validate_filters(doctype, filters, child_meta)
	filters = add_reference_filters(meta, asked)
	if child_meta is not None:
		filters = list(filters or [])
		# only this table's rows (a parent can hold two tables of one child DocType), and none of
		# its rows that point at a blocked DocType
		filters.append([child_meta.name, "parentfield", "=", child])
		blocked = blocked_doctypes()
		if blocked:
			for fieldname in reference_fields(child_meta):
				filters.append([child_meta.name, fieldname, "not in", blocked])
	allowed_order = set(aliases) | ({group_key} if group_key is not None else set())
	limit = clamp_limit(limit) if row_cap is None else max(1, min(int(limit or row_cap), row_cap))
	extra = {"child": child, "child_doctype": child_meta.name} if child_meta else {}
	if period is not None:
		rows = frappe.get_list(
			doctype,
			filters=filters,
			fields=fields,
			group_by=group_col,
			order_by=f"{group_col} asc",
			limit_page_length=MAX_PERIOD_SOURCE_ROWS,
		)
		buckets = _bucket(rows, group_key, period, folded)
		truncated = len(rows) >= MAX_PERIOD_SOURCE_ROWS
		return jsonable(
			{
				"doctype": doctype,
				**extra,
				"group_by": group_by,
				"period": period,
				"rows": buckets[-limit:],
				"limit": limit,
				"basis": answer_basis(meta, asked, shown=len(buckets[-limit:])),
				**(
					{
						"note": _("Only the first {0} days were read; narrow the date filter.").format(
							MAX_PERIOD_SOURCE_ROWS
						)
					}
					if truncated
					else {}
				),
			}
		)
	order_by = parse_order_by(doctype, order_by, extra_allowed=allowed_order, only=allowed_order)

	rows = frappe.get_list(
		doctype,
		filters=filters,
		fields=fields,
		group_by=group_col,
		order_by=order_by or (f"{aliases[0]} desc" if group_by is not None else None),
		limit_page_length=limit,
	)
	if group_by is not None:
		field = group_by[len("parent.") :] if group_by.startswith("parent.") else group_by
		_add_titles(rows, fields_of.meta_of(group_by), field, group_key, asked)
	return jsonable(
		{
			"doctype": doctype,
			**extra,
			"group_by": group_by,
			"rows": rows,
			"limit": limit,
			"basis": answer_basis(meta, asked, shown=len(rows)),
		}
	)


def _report_allowed(report):
	"""report: dict-like with name, ref_doctype and prepared_report. Returns error message or None."""
	if report.prepared_report:
		return _("This report runs in the background and can't be run through the assistant")
	if not report.ref_doctype or not frappe.db.exists("DocType", report.ref_doctype):
		return _("Report {0} has no valid reference DocType").format(report.name)
	if is_blocked(report.ref_doctype):
		return _("Report {0} is not available to the assistant").format(report.name)
	if not frappe.has_permission(report.ref_doctype, "report"):
		return _("No permission to run report {0}").format(report.name)
	if not frappe.get_doc("Report", report.name).is_permitted():
		return _("No permission to run report {0}").format(report.name)
	return None


def list_reports(*, search=None, module=None, app=None):
	app_modules = _app_modules(app)
	rows = frappe.get_all(
		"Report",
		filters={"disabled": 0},
		fields=["name", "report_type", "ref_doctype", "module", "is_standard", "prepared_report"],
		order_by="name asc",
	)
	out, truncated = [], False
	for row in rows:
		if not _matches(row.name, search) or (module and row.module != module):
			continue
		if app_modules is not None and row.module not in app_modules:
			continue
		if _report_allowed(row):
			continue
		if len(out) >= MAX_LISTED:
			truncated = True
			break
		row.pop("prepared_report", None)
		out.append(row)
	return jsonable({"reports": out, "truncated": truncated})


def _check_report_filters(filters):
	if filters is None:
		return {}
	if not isinstance(filters, dict):
		raise ToolError(_("filters must be an object of report filter values"))
	for value in filters.values():
		values = value if isinstance(value, list) else [value]
		for v in values:
			if isinstance(v, dict):
				raise ToolError(_("Invalid report filter value"))
			if is_blocked(v):
				raise ToolError(_("DocType {0} is not available to the assistant").format(v))
	return filters


def run_report(*, report_name, filters=None, limit=None):
	from frappe.desk.query_report import get_column_as_dict, run

	requested_name = report_name
	report_name = canonical_name("Report", requested_name)
	if not report_name:
		raise ToolError(_("Report {0} not found").format(requested_name))
	report = frappe.db.get_value(
		"Report",
		report_name,
		["name", "ref_doctype", "report_type", "disabled", "prepared_report"],
		as_dict=True,
	)
	if report.disabled:
		raise ToolError(_("Report {0} is disabled").format(report_name))
	if report.report_type == "Report Builder":
		raise ToolError(
			_("{0} is a Report Builder report; use search_documents on {1}").format(
				report_name, report.ref_doctype
			)
		)
	if error := _report_allowed(report):
		raise ToolError(error)

	report_filters = report_defaults.fill(report_name, _check_report_filters(filters))
	limit = clamp_limit(limit)

	# a Custom Report's saved filters replace the given ones unless are_default_filters is False
	try:
		result = (
			run(
				report_name,
				filters=json.dumps(report_filters),
				ignore_prepared_report=True,
				are_default_filters=filters is None,
			)
			or {}
		)
	except (KeyError, TypeError, AttributeError):
		# a report's code reading a filter its form normally fills in; say so instead of "Internal error"
		frappe.log_error(title=f"frappe_mcp run_report {report_name}")
		raise ToolError(
			_(
				"{0} failed with the filters given ({1}): it needs a filter its form normally fills in. "
				"Pass company and the period (from_date/to_date, or period_start_date/period_end_date), "
				"and any other filter the report shows in ERPNext."
			).format(report_name, ", ".join(sorted(report_filters)) or _("none"))
		) from None
	columns = [get_column_as_dict(c) for c in result.get("columns") or []]
	column_names = [c.get("fieldname") for c in columns]
	data = result.get("result") or []

	rows = []
	for row in data[:limit]:
		if isinstance(row, list | tuple):
			row = dict(zip(column_names, row, strict=False))
		if isinstance(row, dict):
			rows.append({name: row.get(name) for name in column_names})

	return jsonable(
		{
			"report_name": report_name,
			"columns": [
				{"fieldname": c.get("fieldname"), "label": c.get("label"), "fieldtype": c.get("fieldtype")}
				for c in columns
			],
			"rows": rows,
			"total_rows": len(data),
			"limit": limit,
		}
	)


# ---------------------------------------------------------------- registry

_FILTERS_SCHEMA = {
	"description": (
		"Either an object {fieldname: value | [operator, value]} or a list of "
		"[fieldname, operator, value]. Operators: =, !=, >, <, >=, <=, like, not like, "
		"in, not in, between, is ('set' / 'not set')."
	),
	"type": ["object", "array"],
}
_LIMIT_SCHEMA = {"type": "integer", "minimum": 1, "description": "Max rows (capped by MCP Settings)"}
_SEARCH_SCHEMA = {"type": "string", "description": "Case-insensitive substring of the name"}
_MODULE_SCHEMA = {"type": "string", "description": "Exact module name"}
_APP_SCHEMA = {
	"type": "string",
	"description": "Installed app name, e.g. 'hrms' or a custom app",
}
_DOCTYPE_SCHEMA = {"type": "string", "description": "DocType name, e.g. 'Sales Invoice'"}


TOOLS = {
	"list_doctypes": {
		"func": list_doctypes,
		"annotations": READ_ANNOTATIONS,
		"description": "List the DocTypes (record types) the user can read.",
		"inputSchema": schema({"search": _SEARCH_SCHEMA, "module": _MODULE_SCHEMA, "app": _APP_SCHEMA}),
	},
	"describe_doctype": {
		"func": describe_doctype,
		"annotations": READ_ANNOTATIONS,
		"description": "Describe a DocType: its fields (name, label, type, options) and child tables.",
		"inputSchema": schema({"doctype": _DOCTYPE_SCHEMA}, ["doctype"]),
	},
	"search_documents": {
		"func": search_documents,
		"annotations": READ_ANNOTATIONS,
		"description": (
			"Search records of a DocType with optional filters, fields, ordering and paging. "
			"Fields must be plain fieldnames of the DocType."
		),
		"inputSchema": schema(
			{
				"doctype": _DOCTYPE_SCHEMA,
				"filters": _FILTERS_SCHEMA,
				"fields": {"type": "array", "items": {"type": "string"}},
				"order_by": {"type": "string", "description": "'<fieldname> asc' or '<fieldname> desc'"},
				"limit": _LIMIT_SCHEMA,
				"start": {"type": "integer", "minimum": 0},
			},
			["doctype"],
		),
	},
	"get_document": {
		"func": get_document,
		"annotations": READ_ANNOTATIONS,
		"description": "Fetch one full record (including child tables) by DocType and name.",
		"inputSchema": schema({"doctype": _DOCTYPE_SCHEMA, "name": {"type": "string"}}, ["doctype", "name"]),
	},
	"count_documents": {
		"func": count_documents,
		"annotations": READ_ANNOTATIONS,
		"description": "Count records of a DocType matching optional filters.",
		"inputSchema": schema({"doctype": _DOCTYPE_SCHEMA, "filters": _FILTERS_SCHEMA}, ["doctype"]),
	},
	"aggregate": {
		"func": aggregate,
		"annotations": READ_ANNOTATIONS,
		"description": (
			"Compute sum/avg/min/max/count over a DocType, optionally grouped by one field. "
			"Result columns are named '<function>_<field>' (e.g. sum_grand_total, count_name). "
			"Grouped by a link (customer, supplier, employee, item), each row also carries "
			"'<group_by>_title' with the record's name (customer_title: 'Al Noor Trading'); show that "
			"name, with the ID after it when they differ, never the ID alone. "
			"For trends, group_by a date field with period day/week/month/quarter/year (e.g. sales by "
			"month: group_by posting_date, period month); rows then carry 'period' like 2026-04 or "
			"2026-Q2, oldest first, and limit keeps the latest periods. For line-item questions (sales by "
			"item, brand or item group; quantity sold) set child to the item table, e.g. doctype Sales "
			"Invoice, child items, group_by item_group, metrics sum of amount; add filter docstatus 1 for "
			"submitted documents only."
		),
		"inputSchema": schema(
			{
				"doctype": _DOCTYPE_SCHEMA,
				"metrics": {
					"type": "array",
					"minItems": 1,
					"maxItems": 10,
					"items": {
						"type": "object",
						"properties": {
							"function": {"type": "string", "enum": list(AGGREGATE_FUNCTIONS)},
							"field": {"type": "string"},
						},
						"required": ["function", "field"],
						"additionalProperties": False,
					},
				},
				"group_by": {"type": "string"},
				"period": {
					"type": "string",
					"enum": list(PERIODS),
					"description": "With a date group_by: fold the rows into days, weeks, months, quarters or years",
				},
				"filters": _FILTERS_SCHEMA,
				"order_by": {
					"type": "string",
					"description": "'<group_by field or metric alias> asc|desc'",
				},
				"limit": _LIMIT_SCHEMA,
				"child": {
					"type": "string",
					"description": (
						"Aggregate the rows of one child table of the DocType, by its table field (e.g. "
						"'items' on Sales Invoice). Metric and group_by fields then name the child row's "
						"fields (item_code, item_group, brand, qty, amount), falling back to the parent's "
						"(customer, posting_date); 'parent.<field>' forces the parent. Plain filters apply to "
						"the parent; filter child rows with [child DocType, field, operator, value]."
					),
				},
			},
			["doctype", "metrics"],
		),
	},
	"list_reports": {
		"func": list_reports,
		"annotations": READ_ANNOTATIONS,
		"description": "List reports you are allowed to run.",
		"inputSchema": schema({"search": _SEARCH_SCHEMA, "module": _MODULE_SCHEMA, "app": _APP_SCHEMA}),
	},
	"run_report": {
		"func": run_report,
		"annotations": READ_ANNOTATIONS,
		"description": "Run a Query or Script report with filters and return columns plus the first rows.",
		"inputSchema": schema(
			{
				"report_name": {"type": "string"},
				"filters": {"type": "object", "description": "Report filter values by filter fieldname"},
				"limit": _LIMIT_SCHEMA,
			},
			["report_name"],
		),
	},
}
TOOLS.update(WRITE_TOOLS)
TOOLS.update(ACTION_TOOLS)
TOOLS.update(BUSINESS_TOOLS)
TOOLS.update(SALES_TOOLS)
TOOLS.update(BUYING_TOOLS)
TOOLS.update(SUPPORT_TOOLS)
TOOLS.update(HR_TOOLS)
TOOLS.update(DAY_TOOLS)
TOOLS.update(DASHBOARD_TOOLS)
TOOLS.update(COMPARE_TOOLS)
TOOLS.update(COMPLIANCE_TOOLS)
TOOLS.update(BANK_TOOLS)
TOOLS.update(BANK_BOOK_TOOLS)
TOOLS.update(ROW_TOOLS)
TOOLS.update(UNDO_TOOLS)
TOOLS.update(WORKFLOW_TOOLS)
TOOLS.update(APPROVAL_TOOLS)
TOOLS.update(ALLOCATE_TOOLS)
TOOLS.update(CASH_FLOW_TOOLS)
TOOLS.update(VALUATION_TOOLS)
TOOLS.update(EXPLAIN_TOOLS)
TOOLS.update(LEAVE_TOOLS)
TOOLS.update(TAX_TOOLS)
TOOLS.update(RECEIVABLE_TOOLS)
TOOLS.update(CANCEL_TOOLS)
TOOLS.update(PROFIT_TOOLS)
TOOLS.update(PAYROLL_TOOLS)
TOOLS.update(ATTENDANCE_TOOLS)
TOOLS.update(GRATUITY_TOOLS)
TOOLS.update(TDS_TOOLS)
TOOLS.update(BALANCE_SHEET_TOOLS)
TOOLS.update(EXCHANGE_TOOLS)
TOOLS.update(PEOPLE_TOOLS)
TOOLS.update(SEARCH_TOOLS)
TOOLS.update(SITE_TOOLS)
TOOLS.update(PROFILE_TOOLS)
TOOLS.update(ERROR_TOOLS)
TOOLS.update(STOCK_TOOLS)
TOOLS.update(ATTACHMENT_TOOLS)
TOOLS.update(PLAYBOOK_TOOLS)
TOOLS.update(AGENT_TASK_TOOLS)
TOOLS.update(APP_MAP_TOOLS)
TOOLS.update(MASTER_TOOLS)
TOOLS.update(HOWTO_TOOLS)
TOOLS.update(DOCS_TOOLS)
TOOLS.update(SUMMARY_TOOLS)
TOOLS.update(METRIC_TOOLS)
TOOLS.update(REPORT_FILE_TOOLS)
TOOLS.update(DELIVERY_TOOLS)


def is_available(spec):
	"""Tools with `requires` (e.g. ERPNext DocTypes) are offered only when those DocTypes exist, and
	tools with `setting` only when that MCP Settings switch is on."""
	if spec.get("setting") and not get_settings().get(spec["setting"]):
		return False
	if not all(frappe.db.exists("DocType", dt) for dt in spec.get("requires") or ()):
		return False
	any_of = spec.get("requires_any")
	return not any_of or any(frappe.db.exists("DocType", dt) for dt in any_of)


def get_tool(name):
	"""A built-in tool or one an installed app adds (mcp_tools hook), or None."""
	if not isinstance(name, str):
		return None
	return TOOLS.get(name) or app_tools(TOOLS).get(name)


def available_tools():
	tools = {name: spec for name, spec in TOOLS.items() if is_available(spec)}
	tools.update(app_tools(TOOLS))
	return tools


_JSON_TYPES = {
	"string": lambda v: isinstance(v, str),
	"integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
	"number": lambda v: isinstance(v, int | float) and not isinstance(v, bool),
	"object": lambda v: isinstance(v, dict),
	"array": lambda v: isinstance(v, list),
	"boolean": lambda v: isinstance(v, bool),
}


def _check_types(schema, args):
	for key, value in args.items():
		if value is None:
			continue
		expected = schema["properties"][key].get("type")
		if not expected:
			continue
		types = expected if isinstance(expected, list) else [expected]
		if not any(_JSON_TYPES[t](value) for t in types):
			raise ToolError(_("Argument {0} must be of type {1}").format(key, " or ".join(types)))


def call_tool(name, args):
	"""Validate arguments against the tool schema and run it.

	Every failure surfaces as ToolError with a client-safe message; unexpected exceptions are
	logged to Error Log and never leak tracebacks.
	"""
	spec = get_tool(name)
	if not spec or not is_available(spec):
		raise ToolError(_("Unknown tool: {0}").format(name))
	if args is None:
		args = {}
	if not isinstance(args, dict):
		raise ToolError(_("Tool arguments must be an object"))

	schema = spec["inputSchema"]
	unexpected = set(args) - set(schema["properties"])
	if unexpected:
		raise ToolError(_("Unexpected argument(s): {0}").format(", ".join(sorted(unexpected))))
	missing = [key for key in schema["required"] if args.get(key) in (None, "")]
	if missing:
		raise ToolError(_("Missing required argument(s): {0}").format(", ".join(missing)))
	_check_types(schema, args)

	try:
		with safety.tool_call():
			return spec["func"](**args)
	except Exception as e:
		raise to_tool_error(e, name) from None
