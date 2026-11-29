"""Installed apps as the assistant sees them.

`describe_app` builds a map of any installed app from the site's own metadata (modules, the DocTypes
the user may read with how many records they hold and their status values, reports, active
workflows), so an app Frappe wrote, a partner's app or the customer's own custom app is understood
without code here. Well-known apps also get a short guide (APP_GUIDES).

Any app can extend the connector from its own hooks.py:

    # tools: dotted paths to functions returning {tool_name: spec}; spec is
    # {"func", "description", "inputSchema", "annotations", "title"} as in frappe_mcp.tools
    mcp_tools = ["my_app.mcp.get_tools"]
    # guide: a Markdown file inside the app package (or the text itself)
    mcp_guide = "my_app/mcp_guide.md"

App tools run as the signed-in user like every other tool. A tool whose annotations do not say
readOnlyHint true is treated as a change: it needs Allow Write (and a write role, if configured) and
is refused under Write Mode "Drafts Only", because the connector cannot see what it changes.
"""

import os
import re

import frappe
from frappe import _
from frappe.permissions import get_doctypes_with_read

from frappe_mcp.guards import ToolError, check_write_access, has_admin_access, is_blocked
from frappe_mcp.settings import get_settings
from frappe_mcp.utils import jsonable, schema

TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,63}$")
GUIDE_MAX = 20_000
MAX_APP_DOCTYPES = 250
MAX_STATUS_OPTIONS = 15

READ_ANNOTATIONS = {"readOnlyHint": True, "openWorldHint": False}

# Short, exact notes on apps whose DocTypes are not obvious from their names. Field names here are
# ones we are sure of; for anything else the assistant reads describe_doctype.
APP_GUIDES = {
	"frappe": """How to work with Frappe data:
- docstatus 0 Draft, 1 Submitted, 2 Cancelled. Business totals and counts use docstatus 1; say when drafts are included.
- Link fields hold the target's ID (name); *_name fields hold the readable name. Match what the user typed against both.
- Pick the cheapest tool: count_documents for a count, aggregate for sums and "by X / by month", search_documents for a list (only the fields needed, limit 20), get_document for one record, run_report for statements.
- Line items (invoice and order items, journal entry accounts, timesheet logs) are child tables: aggregate with child set to the table field (child 'items' on Sales Invoice) to total or group them.
- An app you don't know: describe_app with its name lists its DocTypes, which hold data, their statuses and reports; then describe_doctype before querying. Never guess DocType or field names.
- A refusal for permission or a blocked DocType is final: say the user's roles do not allow it.""",
	"erpnext": """ERPNext:
- Money: base_grand_total / base_net_total are in company currency; grand_total is in the document's currency. Returns (is_return 1) are negative.
- Dates: invoices posting_date, orders transaction_date, Payment Entry posting_date.
- Selling: Lead → Opportunity → Quotation → Sales Order (per_delivered, per_billed, status To Deliver and Bill / To Bill / To Deliver / Completed / Closed / On Hold) → Delivery Note → Sales Invoice (outstanding_amount, status Unpaid / Overdue / Paid / Partly Paid / Return / Credit Note Issued).
- Buying: Material Request → Request for Quotation / Supplier Quotation → Purchase Order (per_received, per_billed) → Purchase Receipt → Purchase Invoice.
- Stock: Bin per item and warehouse (actual_qty, reserved_qty, ordered_qty, projected_qty); Stock Ledger Entry for movements; report "Stock Balance" for value.
- Accounts: GL Entry is the ledger (account, debit, credit, party_type, party, voucher_type, voucher_no, is_cancelled 0); Payment Entry (payment_type Receive / Pay / Internal Transfer, references child table); Journal Entry (accounts child table). Never edit a submitted document: cancel and amend, or issue a return / credit note.
- Item sales by item, item group or brand: aggregate Sales Invoice with child 'items' (item_code, item_group, brand, qty, amount, base_net_amount), filter docstatus 1.
- Manufacturing: BOM → Work Order (produced_qty, status) → Job Card; Stock Entry types Material Transfer for Manufacture / Manufacture.
- Assets: Asset (asset_category, status, value_after_depreciation); report "Fixed Asset Register".
- Projects: Project (status, percent_complete) and Task (status, exp_end_date).""",
	"hrms": """Frappe HR:
- Employee (status Active / Inactive / Suspended / Left, department, designation, reports_to, date_of_joining). Headcount = status Active.
- Leave Application (employee, leave_type, from_date, to_date, total_leave_days, status Open / Approved / Rejected / Cancelled); balances: report "Employee Leave Balance".
- Attendance (attendance_date, status Present / Absent / On Leave / Half Day / Work From Home); Employee Checkin holds raw punches.
- Expense Claim (total_claimed_amount, total_sanctioned_amount, approval_status); Employee Advance; Job Opening → Job Applicant → Interview → Job Offer; Appraisal Cycle and Appraisal; Shift Type and Shift Assignment.
- Payroll (Salary Slip, Salary Structure, Payroll Entry) is available only to the roles in MCP Settings > Payroll Roles. If refused, stop.""",
	"india_compliance": """India Compliance (GST):
- gstin on Company, Customer, Supplier and Address; gst_category on parties; place_of_supply on invoices; gst_hsn_code on Item.
- e-Invoice: irn on the Sales Invoice once generated; generate e-Invoices and e-Waybills only through the actions list_actions offers on Sales Invoice / Delivery Note, never by filling fields.
- Returns: reports such as "GSTR-1" and "GSTR-3B Report"; supplier matching in the Purchase Reconciliation Tool. Confirm names with list_reports.""",
	"india_payroll": """India Payroll: TDS and Form 16 on top of Frappe HR: Form 16, TDS Challan, TDS Return (with deductees). Payroll access rules of MCP Settings apply.""",
	"crm": """Frappe CRM (its own DocTypes, not ERPNext Lead / Opportunity):
- CRM Lead (lead_name, organization, email, mobile_no, status, lead_owner, source, converted); statuses are records of CRM Lead Status.
- CRM Deal (organization, status, deal_owner, probability, close_date); statuses are records of CRM Deal Status, so read them before filtering.
- CRM Organization, Contact, CRM Task, FCRM Note, CRM Call Log, CRM Product, CRM Territory, CRM Lost Reason.
- When ERPNext CRM also exists, default to Frappe CRM for "deals".""",
	"helpdesk": """Helpdesk:
- HD Ticket (subject, status, priority, ticket_type, agent_group, customer, raised_by, opening_date, resolution_by, first_responded_on, _assign). Statuses can be records of HD Ticket Status. Breached = resolution_by passed and not resolved or closed.
- HD Agent, HD Team, HD Customer, HD Service Level Agreement, HD Article (knowledge base), HD Saved Reply.
- support_queue summarises the queue in one call.""",
	"lending": """Lending:
- Loan Application (applicant_type, applicant, loan_product, loan_amount, status) → Loan (loan_product, loan_amount, disbursed_amount, status) → Loan Disbursement → Loan Repayment; Loan Repayment Schedule per loan; Loan Demand for dues; Loan Interest Accrual.
- Loan Product holds interest and repayment rules. Collections: Collection Case; NPA and write-off: Loan NPA Log, Loan Write Off; securities: Loan Security, Loan Security Assignment.
- Field names change between versions: describe_doctype first.""",
	"healthcare": """Healthcare (Marley):
- Patient, Healthcare Practitioner, Patient Appointment (appointment_date, appointment_time, practitioner, status), Patient Encounter (with drug and lab prescriptions), Lab Test, Clinical Procedure, Inpatient Record, Healthcare Service Unit.
- Patient data is sensitive: show only what the question needs.""",
	"education": """Education:
- Student, Guardian, Program, Course, Program Enrollment (student, program, academic_year), Course Enrollment, Student Group, Course Schedule, Student Attendance, Assessment Plan, Assessment Result.
- Fees: Fee Structure, Fee Schedule, Fees (student, due_date, grand_total, outstanding_amount); pending = outstanding_amount > 0, docstatus 1.""",
	"lms": """Frappe Learning (LMS): LMS Course, Course Chapter, Course Lesson, LMS Enrollment (member, course, progress), LMS Batch, LMS Quiz, LMS Quiz Submission, LMS Certificate.""",
	"payments": """Payments: gateway settings (Razorpay Settings, Stripe Settings, PayPal Settings, Braintree Settings, GoCardless Settings, Mpesa Settings, Paytm Settings, Paymob Settings) and Payment Gateway. Payment links are ERPNext Payment Requests (reference_doctype, reference_name, grand_total, status) made from the invoice or order.""",
	"insights": """Frappe Insights (BI): Insights Workbook, Insights Query v3, Insights Chart v3, Insights Dashboard v3, Insights Data Source v3, Insights Team. Answer business questions from the ERPNext data with aggregate and reports; use Insights records to find or explain an existing dashboard.""",
	"raven": """Raven (team chat): Raven Workspace, Raven Channel (channel_name, type), Raven Channel Member, Raven Message (channel_id, text, owner, creation), Raven Poll, Raven Bot. Messages are private conversations: show only what the user asked for and may read.""",
	"gameplan": """Gameplan (team discussions): GP Team, GP Project, GP Discussion (title, project, team), GP Comment, GP Task (title, status, assigned_to, due_date, project), GP Page, GP Poll.""",
	"wiki": """Wiki: Wiki Space, Wiki Page (title, route, content, published), Wiki Page Revision, Wiki Change Request, Wiki Feedback.""",
	"drive": """Frappe Drive: files and folders with sharing (Drive Team, Drive Team Member, Drive Permission, Drive Settings). Read file contents only through the attachment tools when the user asks.""",
	"webshop": """Webshop: Website Item (the shop listing of an ERPNext Item: item_code, published, route), Item Review, Wishlist, Website Offer, Webshop Settings. Orders arrive as ERPNext Quotations / Sales Orders.""",
	"builder": """Frappe Builder (websites): Builder Page (page_title, route, published), Builder Component, Block Template, Builder Settings.""",
	"whatsapp": """WhatsApp: WA Account, WA Template (approved message templates), WA Message (incoming and outgoing), WA Log, WA Settings. Sending messages happens only through actions the site offers, after the user confirms.""",
	"frappe_whatsapp": """WhatsApp (frappe_whatsapp): WhatsApp Message, WhatsApp Templates, WhatsApp Notification, WhatsApp Settings. Send only after the user confirms.""",
	"ecommerce_integrations": """Ecommerce Integrations (Shopify, Amazon, Unicommerce, Zenoti): orders arrive as ERPNext Sales Orders / Invoices; mappings in Ecommerce Item; sync problems in Ecommerce Integration Log (status, method, message). Settings per store: Shopify Account, Amazon SP API Settings, Unicommerce Settings, Zenoti Settings.""",
	"erpnext_shipping": """ERPNext Shipping: carriers (Parcel Service, Parcel Service Type, LetMeShip, SendCloud) for ERPNext Shipments.""",
	"posawesome": """POS Awesome: a point-of-sale front end on ERPNext POS Invoice / Sales Invoice (is_pos 1), POS Profile, POS Opening Entry and POS Closing Entry; coupons and offers in POS Coupon and POS Offer.""",
}


# For users with MCP Settings > Administration Roles only (added to the Frappe guide).
ADMIN_GUIDE = """Administration (your Administration Roles allow it; every change still waits for the user's approval):
- Before any change: read the current state, say in one line what will change and who it affects, change one thing at a time, read it back after.
- Users: create_document User {email, first_name, last_name, user_type 'System User' (desk) or 'Website User', send_welcome_email 1, roles: [{role}]} or role_profile_name. Disable with enabled 0 (never delete a user with history). Never change the Administrator user or your own roles; another administrator does that.
- Employee is ERPNext/HR data (employee_name, company, date_of_joining, gender, date_of_birth, status Active); link it to its user with user_id.
- User Permission restricts a user to records: {user, allow (DocType, e.g. Company / Branch / Warehouse), for_value, apply_to_all_doctypes 1, or applicable_for a DocType, is_default}.
- Role permissions: read with run_action frappe.core.page.permission_manager.permission_manager.get_permissions {doctype}; add a role with ...add {parent: doctype, role, permlevel}; set rights with ...update {doctype, role, permlevel, ptype (read, write, create, delete, submit, cancel, amend, report, export, print, email, share), value 1 or 0}; remove with ...remove {doctype, role, permlevel}. Never write Custom DocPerm directly.
- Custom Field: {dt, label, fieldtype, options (Link target or Select lines), insert_after (an existing fieldname), reqd}; fieldname comes from the label. Change a standard field's property with Property Setter {doctype_or_field 'DocField', doc_type, field_name, property (e.g. reqd, hidden, label, default, options), value, property_type (Check, Data, Text, Select)}.
- Client Script: {dt, view 'Form' or 'List', enabled 1, script (JavaScript frappe.ui.form.on(...))}. Server Script: {script_type 'DocType Event' (reference_doctype, doctype_event like 'Before Save'), 'API' (api_method) or 'Scheduler Event' (event_frequency), script (restricted Python), disabled 0}; sites must enable server scripts. Show the full script to the user before saving and keep it small.
- Print Format: {doc_type, module, custom_format 1, print_format_type 'Jinja', html (Jinja template with doc.*), standard 'No'}; check it with the user on one real document.
- Settings are single DocTypes (System Settings, Selling / Buying / Stock / Accounts / HR Settings, Print Settings): get_document then update_document on the field; warn plainly before anything that affects everyone (date format, session expiry, password policy, negative stock).
- Workflows, notifications, assignment rules and web forms are documents too: describe_doctype first, then create_document, disabled until the user has checked them where the DocType has a switch."""


# ---------------------------------------------------------------- app-contributed tools and guides


def _hook_values(hook, app):
	try:
		return frappe.get_hooks(hook, app_name=app) or []
	except Exception:
		return []


def _normalise_spec(app, name, spec):
	"""Return a tool spec in frappe_mcp's shape, or None (logged) when the app's spec is unusable."""
	problems = []
	if not isinstance(name, str) or not TOOL_NAME_RE.match(name):
		problems.append("name must be 3-64 lowercase letters, digits or _")
	if not isinstance(spec, dict) or not callable(spec.get("func")):
		problems.append("spec needs a callable func")
	elif not isinstance(spec.get("description"), str) or not spec["description"].strip():
		problems.append("spec needs a description")
	if problems:
		frappe.log_error(title=f"frappe_mcp: tool {name!r} from {app} skipped", message="; ".join(problems))
		return None

	input_schema = spec.get("inputSchema") or {}
	properties = input_schema.get("properties") or {}
	required = [k for k in input_schema.get("required") or [] if k in properties]
	annotations = spec.get("annotations") if isinstance(spec.get("annotations"), dict) else {}
	read_only = annotations.get("readOnlyHint") is True
	func = spec["func"]
	return {
		"func": func if read_only else _guarded_write(func, name),
		"title": spec.get("title") or name.replace("_", " ").title(),
		"description": spec["description"][:2000],
		"inputSchema": schema(properties, required),
		# anything not declared read-only is a change, and is described to clients as one
		"annotations": READ_ANNOTATIONS
		if read_only
		else {
			"readOnlyHint": False,
			"destructiveHint": annotations.get("destructiveHint", True),
			**annotations,
		},
		"app": app,
	}


def _guarded_write(func, name):
	def run(**kwargs):
		check_write_access()
		if get_settings().write_mode == "Drafts Only":
			raise ToolError(
				_("{0} changes data, and MCP Settings allow drafts only; do it in ERPNext yourself").format(
					name
				)
			)
		return func(**kwargs)

	return run


def app_tools(builtin=()):
	"""Tools declared by installed apps through the `mcp_tools` hook, keyed by name (cached per request).

	A tool whose name a built-in tool or an earlier app already uses is skipped and logged.
	"""
	cached = getattr(frappe.local, "frappe_mcp_app_tools", None)
	if cached is not None:
		return cached
	tools = {}
	for app in frappe.get_installed_apps():
		if app == "frappe_mcp":
			continue
		for path in _hook_values("mcp_tools", app):
			try:
				declared = frappe.get_attr(path)()
			except Exception:
				frappe.log_error(title=f"frappe_mcp: mcp_tools hook {path} of {app} failed")
				continue
			for name, spec in (declared or {}).items() if isinstance(declared, dict) else ():
				if name in builtin or name in tools:
					frappe.log_error(
						title=f"frappe_mcp: tool {name!r} from {app} skipped",
						message="Another tool already has this name.",
					)
					continue
				normalised = _normalise_spec(app, name, spec)
				if normalised:
					tools[name] = normalised
	frappe.local.frappe_mcp_app_tools = tools
	return tools


def app_guide(app):
	"""The app's own guide (mcp_guide hook) and the built-in one, joined; None when neither exists."""
	parts = [APP_GUIDES[app]] if app in APP_GUIDES else []
	if app == "frappe" and has_admin_access():
		parts.append(ADMIN_GUIDE)
	for value in _hook_values("mcp_guide", app):
		text = _read_guide(app, value)
		if text:
			parts.append(text)
	return "\n\n".join(parts)[:GUIDE_MAX] or None


def _read_guide(app, value):
	if not isinstance(value, str) or not value.strip():
		return None
	if not value.endswith((".md", ".txt")) or "\n" in value:
		return value
	base = os.path.realpath(frappe.get_app_path(app, ".."))
	path = os.path.realpath(os.path.join(base, value))
	if not path.startswith(base + os.sep) or not os.path.isfile(path):
		frappe.log_error(title=f"frappe_mcp: mcp_guide of {app} not found", message=value)
		return None
	with open(path, encoding="utf-8") as f:
		return f.read(GUIDE_MAX)


# ---------------------------------------------------------------- the app map


def _module_apps():
	return {r.name: r.app_name for r in frappe.get_all("Module Def", fields=["name", "app_name"])}


def _app_title(app):
	titles = _hook_values("app_title", app)
	return titles[0] if titles else app


def _app_version(app):
	try:
		return getattr(frappe.get_module(app), "__version__", None)
	except Exception:
		return None


def _approx_rows():
	"""Rough record counts per DocType from the database's table statistics (one cheap query)."""
	if frappe.db.db_type != "mariadb":
		return {}
	rows = frappe.db.sql(
		"select table_name, table_rows from information_schema.tables where table_schema = database()"
	)
	return {name[3:]: int(count or 0) for name, count in rows if name.startswith("tab")}


def _readable_doctypes():
	"""Non-child, non-virtual DocTypes the user may read and the connector does not block."""
	rows = frappe.get_all(
		"DocType",
		filters={"istable": 0, "is_virtual": 0},
		fields=["name", "module", "is_submittable", "issingle", "custom"],
		order_by="name asc",
	)
	candidates = None if frappe.session.user == "Administrator" else set(get_doctypes_with_read())
	return [
		r
		for r in rows
		if (candidates is None or r.name in candidates)
		and not is_blocked(r.name)
		and frappe.has_permission(r.name, "read")
	]


def _statuses(doctype):
	df = frappe.get_meta(doctype).get_field("status")
	if not df or df.fieldtype != "Select" or not df.options:
		return None
	options = [o for o in df.options.split("\n") if o.strip()]
	return options[:MAX_STATUS_OPTIONS] or None


def _workflows(doctypes):
	if is_blocked("Workflow") or not doctypes:
		return []
	flows = frappe.get_all(
		"Workflow",
		filters={"is_active": 1, "document_type": ["in", doctypes]},
		fields=["name", "document_type", "workflow_state_field"],
	)
	for flow in flows:
		flow["states"] = frappe.get_all(
			"Workflow Document State", filters={"parent": flow.name}, pluck="state", order_by="idx asc"
		)
	return flows


def describe_app(*, app=None, module=None):
	from frappe_mcp.tools import TOOLS, _report_allowed

	installed = frappe.get_installed_apps()
	module_app = _module_apps()
	doctypes = _readable_doctypes()
	contributed = app_tools(TOOLS)

	if app is None:
		out = []
		for name in installed:
			modules = sorted(m for m, a in module_app.items() if a == name)
			out.append(
				{
					"app": name,
					"title": _app_title(name),
					"version": _app_version(name),
					"modules": modules,
					"readable_doctypes": sum(1 for d in doctypes if module_app.get(d.module) == name),
					"has_guide": bool(name in APP_GUIDES or _hook_values("mcp_guide", name)),
					"tools": sorted(t for t, s in contributed.items() if s["app"] == name),
				}
			)
		return jsonable(
			{
				"apps": out,
				"hint": _(
					"Call describe_app with an app name for its DocTypes, reports, workflows and guide."
				),
			}
		)

	if app not in installed:
		raise ToolError(_("App {0} is not installed. Installed: {1}").format(app, ", ".join(installed)))

	rows_by_doctype = _approx_rows()
	own = [d for d in doctypes if module_app.get(d.module) == app and (module is None or d.module == module)]
	own.sort(key=lambda d: (-rows_by_doctype.get(d.name, 0), d.name))
	truncated = len(own) > MAX_APP_DOCTYPES
	own = own[:MAX_APP_DOCTYPES]

	modules = {}
	for d in own:
		bucket = modules.setdefault(d.module, {"module": d.module, "doctypes": []})
		if d.issingle:
			bucket.setdefault("settings", []).append(d.name)
			continue
		records = rows_by_doctype.get(d.name)
		if records == 0 and not d.custom:
			# unused here: name only, to keep big apps' maps small
			bucket.setdefault("empty", []).append(d.name)
			continue
		entry = {"name": d.name}
		if records is not None:
			entry["approx_records"] = records
		if d.is_submittable:
			entry["submittable"] = True
		if statuses := _statuses(d.name):
			entry["statuses"] = statuses
		if d.custom:
			entry["custom"] = True
		bucket["doctypes"].append(entry)

	app_modules = {m for m, a in module_app.items() if a == app and (module is None or m == module)}
	reports = []
	for r in frappe.get_all(
		"Report",
		filters={"disabled": 0, "module": ["in", list(app_modules) or [""]]},
		fields=["name", "report_type", "ref_doctype", "module", "prepared_report"],
		order_by="name asc",
	):
		if not _report_allowed(r):
			reports.append(r.name)

	return jsonable(
		{
			"app": app,
			"title": _app_title(app),
			"version": _app_version(app),
			"guide": app_guide(app),
			"modules": [modules[m] for m in sorted(modules)],
			"truncated": truncated,
			"reports": reports[:200],
			"workflows": _workflows([d.name for d in own]),
			"tools": sorted(t for t, s in contributed.items() if s["app"] == app),
			"note": _(
				"approx_records are database estimates, enough to see which DocTypes are in use; 'empty' "
				"DocTypes hold no records here, 'settings' are single settings pages. reports are the ones "
				"the user may run (run_report; list_reports shows each one's DocType). "
				"Read a DocType's fields with describe_doctype before querying it."
			),
		}
	)


APP_MAP_TOOLS = {
	"describe_app": {
		"func": describe_app,
		"annotations": READ_ANNOTATIONS,
		"title": "Describe App",
		"description": (
			"Map the apps installed on this site, including custom apps. Without app: every installed app "
			"with its modules, how many DocTypes the user can read and any tools it adds. With app (e.g. "
			"'hrms', 'crm', 'lending' or a custom app's name): its DocTypes by module with approximate "
			"record counts, submittable flag and status values, its reports, active workflows with their "
			"states, and a guide to how the app works. Use it before working with an app you have not "
			"used in this conversation, instead of guessing DocType names."
		),
		"inputSchema": schema(
			{
				"app": {"type": "string", "description": "Installed app name, e.g. 'hrms'"},
				"module": {"type": "string", "description": "With app: only this module (e.g. 'Stock')"},
			}
		),
	},
}
