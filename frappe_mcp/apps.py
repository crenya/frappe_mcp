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

import hashlib
import json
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
- CRM Deal (organization, lead, status, deal_owner, probability, deal_value, expected_closure_date, closed_date); statuses are records of CRM Deal Status, each with a type (Open, Ongoing, On Hold, Won, Lost), so read them before filtering and use the type for "won" / "lost" / "open".
- CRM Task (title, status Backlog / Todo / In Progress / Done / Canceled, priority Low / Medium / High, assigned_to, due_date); CRM Call Log (status Initiated / Ringing / In Progress / Completed / Failed / Busy / No Answer / Queued / Canceled, type Incoming / Outgoing).
- CRM Organization, Contact, CRM Task, FCRM Note, CRM Call Log, CRM Product, CRM Territory, CRM Lost Reason.
- When ERPNext CRM also exists, default to Frappe CRM for "deals".""",
	"helpdesk": """Helpdesk:
- HD Ticket (subject, status, priority, ticket_type, agent_group, customer, raised_by, opening_date, resolution_by, first_responded_on, agreement_status, status_category, _assign). status and priority are links: HD Ticket Status records have a category (Open, Paused, Resolved), so filter on status_category for "open" / "resolved"; priorities are HD Ticket Priority records (Urgent, High, Medium, Low by default). agreement_status: First Response Due, Resolution Due, Failed, Fulfilled, Paused. Breached = resolution_by passed and not resolved or closed.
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
	"gameplan": """Gameplan (team discussions): GP Team, GP Project (team; archived when archived_at is set), GP Discussion (title, project, team), GP Comment, GP Task (title, status Backlog / Todo / In Progress / Done / Canceled, priority Urgent / High / Medium / Low, assigned_to, due_date, project), GP Page, GP Poll.""",
	"wiki": """Wiki: Wiki Space holds the pages. Older releases: Wiki Page (title, route, content, published), Wiki Page Revision, Wiki Page Patch. Newer releases: Wiki Document (is_published), Wiki Revision and Wiki Change Request (status Draft, In Review, Changes Requested, Approved, Rejected, Merged, Archived). Check which exist with describe_app before querying.""",
	"drive": """Frappe Drive: files and folders are core File records with Drive fields (team, status Active / Trashed / Removed, mime_type, file_modified). Sharing is Drive Permission (entity = the File, user or team, read / comment / share / write / upload); teams are Drive Team and Drive Team Member; Drive Favourite and Drive Entity Log record stars and activity. Read file contents only through the attachment tools when the user asks.""",
	"webshop": """Webshop: Website Item (the shop listing of an ERPNext Item: item_code, published, route), Item Review, Wishlist, Website Offer, Webshop Settings. Orders arrive as ERPNext Quotations / Sales Orders.""",
	"builder": """Frappe Builder (websites): Builder Page (page_title, route, published), Builder Component, Block Template, Builder Settings.""",
	"whatsapp": """WhatsApp: WA Account, WA Template (approved message templates), WA Message (incoming and outgoing), WA Log, WA Settings. Sending messages happens only through actions the site offers, after the user confirms.""",
	"frappe_whatsapp": """WhatsApp (frappe_whatsapp): WhatsApp Message (type Incoming / Outgoing, status, reference_doctype / reference_name), WhatsApp Templates (category TRANSACTIONAL, MARKETING, OTP, UTILITY, AUTHENTICATION; approval status from Meta), WhatsApp Notification (sends a template on a DocType event), WhatsApp Account, Bulk WhatsApp Message (status Draft, Scheduled, Queued, In Progress, Completed, Partially Failed). Send only after the user confirms.""",
	"ecommerce_integrations": """Ecommerce Integrations (Shopify, Amazon, Unicommerce, Zenoti): orders arrive as ERPNext Sales Orders / Invoices; mappings in Ecommerce Item; sync problems in Ecommerce Integration Log (status, method, message). Settings per store: Shopify Account, Amazon SP API Settings, Unicommerce Settings, Zenoti Settings.""",
	"erpnext_shipping": """ERPNext Shipping: carriers (Parcel Service, Parcel Service Type, LetMeShip, SendCloud) for ERPNext Shipments.""",
	"posawesome": """POS Awesome: a point-of-sale front end whose sales are ordinary Sales Invoices (is_pos 1, posa_pos_opening_shift links the shift) on a POS Profile (posa_* settings). Shifts are its own POS Opening Shift (status Draft, Open, Closed, Cancelled) and POS Closing Shift (pos_transactions lists the invoices, with totals by mode of payment). Offers: POS Offer (offer Item Price, Give Product, Grand Total, Loyalty Point); coupons: POS Coupon (coupon_type Promotional, Gift Card); Referral Code; Delivery Charges.""",
	"print_designer": """Print Designer: designs are core Print Format records with print_designer = 1 (layout kept in hidden print_designer_* fields). Find a document's designed formats with doc_type and print_designer = 1; printing and PDFs use them like any Print Format.""",
	"uae_compliance": """UAE e-invoicing (Peppol, through an ASP): UAE E-Invoicing Settings per company (enabled, status Active / Revoked, trn, asp_provider, environment Sandbox / Production, sync_mode Live / Batches). Each submitted invoice gets UAE Sales Invoice Additional Fields (invoice_doctype, sales_invoice, is_latest, integration_status Ready For Batch / Submitted / Accepted / Accepted with warnings / Rejected / Resend / Failed, uuid, document_id, last_attempt). Supplier e-invoices arrive as UAE Incoming E-Invoice (status Received, Draft Created, Needs Review, Processed, Error). Every call is in UAE Integration Log (request_type, status_code, reference, error). Never show credentials.""",
	"oman_compliance": """Oman e-invoicing, Fawtara (Peppol, through an ASP): Oman E-Invoicing Settings per company (enabled, vatin, environment, asp_provider, submission_mode Immediately on Submit / Every 5 Minutes / Manually, go_live_date). Each Sales Invoice, POS Invoice or Payment Entry gets Fawtara Sales Invoice Additional Fields (integration_status Ready / Submitted / Accepted / Accepted with warnings / Rejected / Resend / Failed / Cancelled, attempt_count, next_retry_on, last_error, uuid, qr_code). Fawtara Incoming E-Invoice for supplier invoices; Fawtara Integration Log for every call. Oman VAT Setting per company lists the sales and purchase VAT accounts. Never show credentials.""",
	"ksa_compliance": """Saudi ZATCA e-invoicing (ksa_compliance): ZATCA Business Settings per company (Phase 1 / Phase 2 settings, the EGS units in ZATCA EGS). Each submitted invoice gets Sales Invoice Additional Fields (integration status with ZATCA, uuid, QR, invoice counter); ZATCA Integration Log keeps every call; ZATCA Precomputed Invoice holds invoices prepared offline. Read the field names with describe_doctype, they change between versions. Never show credentials.""",
	"ksa_vat": """KSA VAT (ksa_vat): KSA VAT Setting per company with its sales and purchase VAT accounts (KSA VAT Sales Account, KSA VAT Purchase Account rows), used by the KSA VAT report.""",
}


# For users with MCP Settings > Administration Roles only (added to the Frappe guide).
ADMIN_GUIDE = """Administration (your Administration Roles allow it; every change still waits for the user's approval):
- Before any change: read the current state, say in one line what will change and who it affects, change one thing at a time, read it back after.
- Users: create_document User {email, first_name, last_name, user_type 'System User' (desk) or 'Website User', send_welcome_email 1, roles: [{role}]} or role_profile_name. Disable with enabled 0 (never delete a user with history). Never change the Administrator user or your own roles; another administrator does that.
- Employee is ERPNext/HR data (employee_name, company, date_of_joining, gender, date_of_birth, status Active); link it to its user with user_id.
- User Permission restricts a user to records: {user, allow (DocType, e.g. Company / Branch / Warehouse), for_value, apply_to_all_doctypes 1, or applicable_for a DocType, is_default}.
- Role permissions: read with get_role_permissions {doctype or role}; change with set_role_permission: action add {doctype, role, permlevel}, action update {doctype, role, permlevel, right (read, write, create, delete, submit, cancel, amend, report, export, print, email, share), value 1 or 0}, action remove {doctype, role, permlevel}. Never write Custom DocPerm directly.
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


# ---------------------------------------------------------------- how the app works, from the app itself

README_MAX = 6000
MAX_FLOW = 80
MAX_SETTINGS = 8
README_SUMMARY = 2500
MAX_FLOW_SUMMARY = 60
MAX_REPORTS_SUMMARY = 40
PARTS = ("summary", "doctypes", "flow", "workspaces", "settings", "automation", "reports", "readme")
APP_MAP_CACHE_PREFIX = "frappe_mcp:app_map:"
APP_MAP_CACHE_SECONDS = 15 * 60


def _about(app):
	out = {}
	for key in ("app_description", "app_publisher"):
		values = _hook_values(key, app)
		if values and isinstance(values[0], str):
			out[key.replace("app_", "")] = values[0][:500]
	return out


def _readme(app):
	"""The developer's own README (custom apps often explain their process there)."""
	if app in ("frappe", "erpnext"):
		return None
	try:
		base = frappe.get_app_path(app, "..")
	except Exception:
		return None
	for name in ("README.md", "readme.md", "README.rst", "README.txt", "README"):
		path = os.path.join(base, name)
		if os.path.isfile(path):
			with open(path, encoding="utf-8", errors="replace") as f:
				text = f.read(README_MAX + 1)
			return text[:README_MAX] + ("\n[...]" if len(text) > README_MAX else "")
	return None


def _flow(names):
	"""How the app's DocTypes hang together: Link fields from one to another (made from / belongs to)."""
	inside, edges = set(names), []
	for name in names:
		for df in frappe.get_meta(name).fields:
			if df.fieldtype == "Link" and df.options in inside and df.options != name:
				edges.append({"from": name, "field": df.fieldname, "label": df.label, "to": df.options})
				if len(edges) >= MAX_FLOW:
					return edges
	return edges


def _workspaces(modules):
	"""The desk pages users click through, with their shortcuts and cards."""
	if not modules:
		return []
	out = []
	for ws in frappe.get_all(
		"Workspace", filters={"module": ["in", list(modules)], "public": 1}, fields=["name"], limit=10
	):
		doc = frappe.get_cached_doc("Workspace", ws.name)
		shortcuts = [
			{"label": s.label, "type": s.type, "link_to": s.link_to}
			for s in (doc.get("shortcuts") or [])[:12]
			if not (s.type == "DocType" and is_blocked(s.link_to))
		]
		cards, current = [], None
		for link in doc.get("links") or []:
			if link.type == "Card Break":
				current = {"card": link.label, "items": []}
				cards.append(current)
			elif current is not None and len(current["items"]) < 12:
				if link.link_type == "DocType" and is_blocked(link.link_to):
					continue
				current["items"].append(
					{"label": link.label, "type": link.link_type, "link_to": link.link_to}
				)
		out.append({"workspace": ws.name, "shortcuts": shortcuts, "cards": cards[:10]})
	return out


def _settings(singles):
	"""Switches of the app's settings pages and how they are set here (yes / no and choices only)."""
	out = []
	# settings pages first; tool screens (Tool, Panel, Wizard) hold no lasting switches
	singles = sorted(
		(n for n in singles if not n.endswith(("Tool", "Panel", "Wizard"))),
		key=lambda n: ("Settings" not in n, n),
	)
	for name in singles[:MAX_SETTINGS]:
		if not frappe.has_permission(name, "read"):
			continue
		meta = frappe.get_meta(name)
		doc = frappe.get_cached_doc(name)
		values = {}
		for df in meta.fields:
			if df.fieldtype in ("Check", "Select") and not df.hidden and len(values) < 15:
				values[df.label or df.fieldname] = doc.get(df.fieldname)
		if values:
			out.append({"settings": name, "values": values})
	return out


def _automation(app, names):
	"""What runs by itself: the app's server hooks on DocTypes, its scheduled jobs, and the site's scripts and
	notifications on its DocTypes."""
	out, events, jobs = {}, {}, {}
	hooks = _hook_values("doc_events", app)
	for hook in [hooks] if isinstance(hooks, dict) else hooks:
		if isinstance(hook, dict):
			for key, handlers in hook.items():
				if not isinstance(handlers, dict):
					continue
				# a hook may name several DocTypes at once, or "*" for all of them
				for doctype in key if isinstance(key, list | tuple) else [key]:
					events.setdefault(str(doctype), set()).update(handlers)
	if events:
		out["doc_events"] = {dt: sorted(ev) for dt, ev in list(events.items())[:40]}
	scheds = _hook_values("scheduler_events", app)
	for sched in [scheds] if isinstance(scheds, dict) else scheds:
		if isinstance(sched, dict):
			for frequency, items in sched.items():
				jobs[frequency] = jobs.get(frequency, 0) + (
					len(items) if isinstance(items, list | dict) else 1
				)
	if jobs:
		out["scheduled_jobs"] = jobs
	if names:
		if not is_blocked("Server Script") and frappe.db.exists("DocType", "Server Script"):
			scripts = frappe.get_all(
				"Server Script",
				filters={"disabled": 0, "reference_doctype": ["in", names]},
				fields=["name", "reference_doctype", "doctype_event"],
				limit=20,
			)
			if scripts:
				out["server_scripts"] = scripts
		notes = frappe.get_all(
			"Notification",
			filters={"enabled": 1, "document_type": ["in", names]},
			fields=["name", "document_type", "event"],
			limit=20,
		)
		if notes:
			out["notifications"] = notes
	return out


def describe_app(*, app=None, module=None, part="summary"):
	from frappe_mcp.tools import TOOLS

	if part not in PARTS:
		raise ToolError(_("part must be one of: {0}").format(", ".join(PARTS)))

	installed = frappe.get_installed_apps()
	if app is not None:
		if app not in installed:
			raise ToolError(_("App {0} is not installed. Installed: {1}").format(app, ", ".join(installed)))
		key = _cache_key(app, module, part)
		cached = frappe.cache.get_value(key, expires=True) if part != "settings" else None
		if cached is not None:
			return _with_guide(json.loads(cached), app, part)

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

	out = jsonable(_describe_one(app, module, part, module_app, doctypes, contributed))
	if part != "settings":  # the switches as set now, never from a cache
		frappe.cache.set_value(key, json.dumps(out), expires_in_sec=APP_MAP_CACHE_SECONDS)
	return _with_guide(out, app, part)


def _with_guide(out, app, part):
	# the guide follows the user's administration rights, so it is added fresh to every answer
	if part == "summary":
		out = {**out, "guide": app_guide(app)}
	return out


def _cache_key(app, module, part):
	# per user and roles (the map follows the user's permissions) and per set of installed app versions, so an
	# install, uninstall or upgrade never serves an old map; migrate clears it as well
	versions = "|".join(f"{a}={_app_version(a)}" for a in frappe.get_installed_apps())
	roles = ",".join(sorted(frappe.get_roles()))
	stamp = hashlib.md5(f"{versions}#{roles}".encode()).hexdigest()[:10]
	return f"{APP_MAP_CACHE_PREFIX}{frappe.session.user}:{app}:{module or ''}:{part}:{stamp}"


def clear_app_map_cache():
	frappe.cache.delete_keys(APP_MAP_CACHE_PREFIX)


def _describe_one(app, module, part, module_app, doctypes, contributed):
	from frappe_mcp.tools import _report_allowed

	rows_by_doctype = _approx_rows()
	own = [d for d in doctypes if module_app.get(d.module) == app and (module is None or d.module == module)]
	own.sort(key=lambda d: (-rows_by_doctype.get(d.name, 0), d.name))
	truncated = len(own) > MAX_APP_DOCTYPES
	own = own[:MAX_APP_DOCTYPES]
	names = [d.name for d in own]
	app_modules = {m for m, a in module_app.items() if a == app and (module is None or m == module)}

	def modules_map(summary):
		modules = {}
		for d in own:
			bucket = modules.setdefault(d.module, {"module": d.module, "doctypes": []})
			if d.issingle:
				bucket.setdefault("settings", []).append(d.name)
				continue
			records = rows_by_doctype.get(d.name)
			if records == 0 and not d.custom:
				# unused here: name only (a count in the summary), to keep big apps' maps small
				if summary:
					bucket["empty"] = bucket.get("empty", 0) + 1
				else:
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
		return [modules[m] for m in sorted(modules)]

	def reports():
		out = []
		for r in frappe.get_all(
			"Report",
			filters={"disabled": 0, "module": ["in", list(app_modules) or [""]]},
			fields=["name", "report_type", "ref_doctype", "module", "prepared_report"],
			order_by="name asc",
		):
			if not _report_allowed(r):
				out.append(r.name)
		return out

	head = {
		"app": app,
		"title": _app_title(app),
		"version": _app_version(app),
	}
	if part != "summary":
		section = {
			"doctypes": lambda: {"modules": modules_map(False), "truncated": truncated},
			"flow": lambda: {"flow": _flow([d.name for d in own if not d.issingle])},
			"workspaces": lambda: {"workspaces": _workspaces(app_modules)},
			"settings": lambda: {"settings": _settings([d.name for d in own if d.issingle])},
			"automation": lambda: {"automation": _automation(app, names)},
			"reports": lambda: {"reports": reports()[:200]},
			"readme": lambda: {**_about(app), "readme": _readme(app)},
		}[part]()
		return {**head, "part": part, **section}

	readme = _readme(app)
	all_reports = reports()
	flow = _flow([d.name for d in own if not d.issingle])
	workspaces = _workspaces(app_modules)
	settings = _settings([d.name for d in own if d.issingle])
	return {
		**head,
		**_about(app),
		"readme": readme[:README_SUMMARY] + ("\n[...]" if readme and len(readme) > README_SUMMARY else "")
		if readme
		else None,
		"modules": modules_map(True),
		"truncated": truncated,
		# who links to whom, as 'From -> To (field)'
		"flow": [f"{e['from']} -> {e['to']} ({e['field']})" for e in flow[:MAX_FLOW_SUMMARY]],
		"workspaces": [
			{"workspace": w["workspace"], "cards": [c["card"] for c in w["cards"]]} for w in workspaces
		],
		"settings": [x["settings"] for x in settings],
		"automation": _automation(app, names),
		"reports": all_reports[:MAX_REPORTS_SUMMARY],
		"report_count": len(all_reports),
		"workflows": _workflows(names),
		"tools": sorted(t for t, s in contributed.items() if s["app"] == app),
		"parts": list(PARTS[1:]),
		"note": _(
			"This is the summary. Call again with part for the full detail: doctypes (every DocType, the "
			"empty ones named), flow (each link with its label), workspaces (every shortcut and card link), "
			"settings (the switches as set here), automation, reports (all of them), readme (the whole "
			"README). approx_records are database estimates, enough to see which DocTypes are in use; "
			"'empty' counts DocTypes with no records here. Read a DocType's fields with describe_doctype "
			"before querying it; to teach a task, follow with how_to on the DocType."
		),
	}


APP_MAP_TOOLS = {
	"describe_app": {
		"func": describe_app,
		"annotations": READ_ANNOTATIONS,
		"title": "Describe App",
		"description": (
			"Map the apps installed on this site, including custom apps. Without app: every installed app "
			"with its modules, how many DocTypes the user can read and any tools it adds. With app (e.g. "
			"'hrms', 'crm', 'lending' or a custom app's name): its DocTypes by module with approximate "
			"record counts, submittable flag and status values, how they link into a document flow, its "
			"workspaces (the screens users use), settings switches as set here, what runs automatically, "
			"its reports, active workflows with their states, the developer's README and a guide to how "
			"the app works. A compact summary by default; part returns one section in full."
		),
		"inputSchema": schema(
			{
				"app": {"type": "string", "description": "Installed app name, e.g. 'hrms'"},
				"module": {"type": "string", "description": "With app: only this module (e.g. 'Stock')"},
				"part": {
					"type": "string",
					"enum": list(PARTS),
					"description": (
						"With app: summary (default: DocTypes in use, flow, workspace and settings names, "
						"automation, top reports, workflows, guide) or one part in full"
					),
				},
			}
		),
	},
}
