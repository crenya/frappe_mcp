"""MCP Streamable HTTP endpoint (stateless, JSON responses, no SSE).

`POST /api/method/frappe_mcp.api.mcp` carries one JSON-RPC 2.0 message per request.
Frappe has already resolved `Authorization: Bearer <token>` / `token key:secret` into
`frappe.session.user` before this runs; a Guest session gets 401 so that the client starts
the OAuth flow advertised by the protected resource metadata.
"""

import json
import time

import frappe
from frappe import _
from werkzeug.wrappers import Response

import frappe_mcp
from frappe_mcp import audit, confirm, masking, phones, playbooks
from frappe_mcp.guards import ToolError
from frappe_mcp.oauth import www_authenticate_header
from frappe_mcp.settings import get_settings
from frappe_mcp.tools import available_tools, call_tool, get_tool
from frappe_mcp.utils import RETRY_HINT

SUPPORTED_PROTOCOL_VERSIONS = ("2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26")
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]
# from 2026-07-28 there is no initialize handshake: every request names its version (header and
# params._meta), results carry resultType, and server/discover describes the server
STATELESS_VERSIONS = ("2026-07-28",)
# what an initialize handshake (2025 clients) negotiates to when the client asks for a version we lack
LATEST_HANDSHAKE_VERSION = "2025-11-25"
META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"
TOOLS_LIST_TTL_MS = 5 * 60 * 1000
HEADER_MISMATCH = -32020
UNSUPPORTED_PROTOCOL_VERSION = -32022
NAMED_METHODS = ("tools/call", "prompts/get")

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
SERVER_ERROR = -32000

INSTRUCTIONS = (
	"Values like Customer~K7Q2MX, Employee~..., Email~... are codes for personal data the site hides from "
	"you: use them exactly as given, in your answers and in tool arguments (they are turned back into the "
	"real values before a tool runs, and the user sees the real names); never guess the real value. "
	"A code in the user's question can stand for a shortened name: when an exact filter on it finds nothing, "
	"look it up with global_search. "
	"This connector works on the user's Frappe/ERPNext system as the signed-in user, limited by "
	"their own permissions. Read tools look up, search, count, aggregate and report on records. "
	"When an administrator has enabled writes, document tools can also create, update, submit, "
	"cancel, amend and delete documents; every change is real, audited and shown on the "
	"document's timeline, so confirm the intent before posting or cancelling. Call "
	"describe_doctype (and get_new_document_defaults before creating) on a DocType you are not "
	"familiar with. Before answering questions about this business (what it uses, why a form asks for "
	"a field, why a feature is missing), call site_profile once in the conversation: which transactions "
	"are really used, the fields this site made mandatory, its customisation, workflows, naming and the "
	"features that are not set up; say plainly when something is not set up instead of searching for "
	"it. When the user shows or quotes an error (a save, submit or cancel refused, any red message, in "
	"any language), call explain_error with the exact message: explain the rule it found in plain words "
	"(what condition failed, on which field or document) and what to change on this site; a Server or "
	"Client Script match is this site's own rule. Never guess where an error comes from. describe_app maps the installed apps (Frappe's, partners', any country's compliance "
	"apps and the site's own custom apps): call it with an app's name before working in or explaining an "
	"app you have not used. It reads the app itself (the developer's README, its DocTypes with statuses, "
	"their document flow, workspaces, settings as set here, automation, reports, workflows), so explain "
	"and support the app from that, never from general knowledge. It answers with a summary; ask for "
	"one part (doctypes, flow, workspaces, settings, automation, reports, readme) only when you need "
	"that detail. Then list_doctypes / list_reports "
	"(filter by app) to narrow down. Line items are child tables: aggregate with child (e.g. 'items') "
	"to total them by item, item group or brand. When a user asks how to do something, call how_to "
	"for the DocType and answer with this site's links, required fields and approvals. When a user asks "
	"what a feature, setting or field does, or how a process works in general (in any language), call "
	"frappe_docs with the question in English and learn the feature from the official page it returns. "
	"Explain it yourself, step by step in the user's language, as an expert would: what it is for, how it "
	"works, the settings and fields that matter, what happens in the accounts or stock; never just hand "
	"over the link or tell the user to read it (give it only as the source, at the end). For a follow-up, "
	"read the page's related pages rather than guessing, and keep explaining in the same conversation. "
	"Then show how it applies here with how_to, describe_doctype and the records. For "
	"recurring business tasks (collections, supplier follow-up, customer reviews, leave planning), "
	"call list_playbooks and follow the matching playbook's company rules. To turn one document into "
	"the next (order to invoice, invoice to payment) use make_document; for a document's own buttons, "
	"press_button; list_actions shows which of these a DocType offers. "
	"Questions of why (why is this rate, amount, balance or quantity different from what I expected, "
	"where does this number come from), in any language or wording: never answer from general knowledge "
	"alone. Trace it in this site's records and show the calculation with the real figures, step by "
	"step in the user's language, then the causes the tool found (in order, with what to do for each) "
	"and its check_in_erpnext link where the user can check it: a stock rate or valuation (purchase rate vs Stock "
	"Entry rate, item cost changed) with explain_stock_rate; an invoice still outstanding after payment "
	"with explain_outstanding; stock value not matching Stock in Hand in the accounts with "
	"explain_stock_vs_gl; Accounts Receivable or Payable not matching the debtors / creditors balance in "
	"the General Ledger or Trial Balance with explain_ar_vs_gl; a document that cannot be cancelled with "
	"explain_cannot_cancel; an invoice's gross profit (a loss, 100% profit, where the cost comes from, "
	"Gross Profit vs Profit and Loss) with explain_gross_profit (and a stock item's cost there with "
	"explain_stock_rate on its trace_cost_with); a Salary Slip's net pay (salary less this month, a "
	"component prorated, tax or PF deducted) with explain_net_pay where payroll is open to the user; a gratuity / end-of-service amount with "
	"explain_gratuity (payroll access too); a day's attendance (absent despite check-ins, half day, late, not "
	"marked) with explain_attendance; income tax (TDS) on a salary slip, its forecast for the "
	"remaining months and what-ifs (a new 80C declaration, a bonus) with explain_tds (payroll access too); the Balance Sheet not balancing or Provisional Profit / Loss with explain_balance_sheet; an exchange gain or loss (on an invoice, a "
	"payment or the gain/loss account) with explain_exchange_gain_loss; the "
	"tax on a document (why this GST or VAT rate, IGST instead of CGST + SGST, "
	"an item not taxed) with explain_tax; an employee's leave balance with explain_leave_balance; a "
	"document's total with get_document (its items, discounts, taxes); a balance "
	"with the General Ledger. "
	"In apps that can show forms, submit_document, cancel_document and delete_document first ask the "
	"user to confirm; when the result says the user chose not to, tell them it was not done and do not "
	"try again unless they ask. "
	"Call site_info once at the start of a conversation and use its company, currency and financial "
	"year as defaults instead of asking. When the user asks what is pending, or opens a chat with only a "
	"greeting, start with my_day; when they bring a task, a file or a question, go straight to that. When the user names something without saying what it is, try global_search first. "
	"Read a file attached to a document with read_attachment, using a File ID from list_attachments. "
	"Use attach_file only when you hold the file's bytes; never type or guess base64, and for a file "
	"you can only see, or a large one, use create_upload_link. Before entering a bill, invoice or order "
	"from a file, call match_masters; confirm 'similar' candidates with the user, and for 'missing' "
	"ones call master_setup_options and agree each new record with the user before creating it. For a "
	"service item, ask the user which expense account it books to. Show a role permission change to "
	"the user before calling set_role_permission. To refuse an update when someone else edited the "
	"document, pass values.modified from get_document to update_document. Switch the user's morning "
	"summary email with morning_summary when they ask for a daily summary or to stop it. For a "
	"scheduled agent run, follow get_agent_task and finish with one save_agent_report call. "
	'For "how is the business doing" or "show me the dashboard", call business_dashboard and present its '
	"cards as a stats block and its charts as chart blocks, copying each basis. For a department view "
	"(sales, buying, stock, hr, crm or support) call business_dashboard with department; a department "
	"the site lacks is refused with what it needs, and hr never shows payroll or salary. "
	'For "cash flow", "where did the money go" or a bank balance waterfall, call cash_flow and show its '
	"chart spec (type waterfall: labels, Net series, start and end balance) as a chart block with its "
	"basis, then the months table and the top sources of money in and out. "
	'For "why did X change / go down / go up", call compare_periods with the same filters and periods '
	"as the figure being explained: lead with the total change, then the 2-3 biggest drivers with their "
	"amounts, mention new or lost customers (or suppliers, items) if large, copy each basis, and never "
	"invent causes beyond the numbers. "
	"To reconcile a bank account with its statement, call bank_reconciliation: match with the statement "
	"lines (read from the file, with the full narration as reference). Every line missing from the books comes "
	"back with who it is, their open invoices, how it was booked before and its next step. "
	"Money paid to a supplier needs its Purchase Invoice, and money from a customer its Sales Invoice, before "
	"the Payment Entry, which refers to it: never close a bank line with a Payment Entry alone unless the user "
	"says it is an advance. Show one table of what will be booked. When the user agrees, or has already said to "
	"book it, call book_bank_lines once with all the lines, their answers filled in and submit true (false when "
	"they want drafts): it makes the bills, payments and journal entries, links them and sets the clearance "
	"dates. Do not make those documents one by one. For the lines it still asks about, ask the user once, then "
	"call it again with the same lines. To load a statement into ERPNext's own Bank Reconciliation Tool, call "
	"bank_statement_import with the lines (it needs a company Bank Account for the ledger account, and "
	"skips lines already imported; never read out bank account numbers); auto_match true also "
	"reconciles exact-amount matches. The match already finds the parties, their invoices and what is booked, and "
	"book_bank_lines never books a line twice, so search for none of it; only for an entry you make another way, "
	"check first that it is not in the books (bank_reconciliation entries). Before creating an account, customer, "
	"supplier or item, search for an existing one by name and number and use it instead of a duplicate. "
	"Ask little, like an experienced accountant of this company: whether tax applies, the accounts, the item and "
	"the company come from site_profile (business) and the party's last invoice, so look there and state what you "
	"used. Ask only what the records cannot tell and a mistake would be costly, all in one message, each with "
	"your suggested answer; never ask again what this conversation already answered. When a result carries "
	"not_set, the document is saved: go on. When it carries settlement, act on it before you finish. "
	"To update or add many records from a sheet, call save_rows with the rows (first without apply, then, once "
	"the user agrees to the counts, with apply true), never one update_document per row. "
	"A document under a workflow is approved, rejected or submitted with workflow_action, never with submit_document. "
	"The result's change_id undoes that change with undo_rows for 30 days: when the user says it was wrong, check "
	"with undo_rows first, then apply. "
	"To allocate a payment or advance that is already submitted to an invoice, call allocate_payment (list, then "
	"allocate); never cancel the payment or look for a button for it. "
	"When a field is read-only, do not try to write it: find the ERPNext tool or document that sets it. "
	"When a document must equal a bank amount exactly, keep the paise (disable rounded total). "
	"For questions about tax, e-invoicing or compliance on this site, call compliance_status rather than "
	"assuming a country: it lists the status fields the site's installed apps and custom fields add. "
	"When the user asks to be told when a number passes a level, call follow_metric add with the same "
	"filters you used to read the number, then confirm what it set up; alerts arrive by email and on "
	"Today, so never promise push notifications. "
	"When the user asks for a statement of accounts, outstanding (receivables or payables) or any report "
	"as a PDF or Excel file, with or without letter head, in a style, call report_pdf with what they "
	"asked; default to the professional style with the company letter head, say which style you used "
	"and offer the others (standard, premium) and Excel. Call report_pdf with action list to see the "
	"presets and reports available. After making one, offer to email it to the party: call email_report "
	"with action suggest_recipients, then show the user the recipients, subject and formats and get "
	"their clear yes BEFORE calling email_report to send; never send without that confirmation. "
	"When the user asks for a report every day, week or month, or a daily report, call schedule_report "
	"add with what they asked and confirm the time, period, formats and recipients. "
	"When a document is refused, the error says why (an app's access rule, a missing role right, an "
	"If Owner rule or a User Permission): tell the user that reason and who can change it, and change "
	"role permissions only when the reason is a missing role right and the user asks for it; "
	"set_role_permission returns the rule as it stands after the change. " + RETRY_HINT
)


class _Denied(Exception):
	def __init__(self, status, message):
		super().__init__(message)
		self.status = status
		self.message = message


# MCP endpoint must accept unauthenticated requests to answer 401 + WWW-Authenticate (MCP auth spec);
# _check_access() and the Guest check below gate every tool call.
# nosemgrep: frappe-semgrep-rules.rules.security.guest-whitelisted-method
@frappe.whitelist(allow_guest=True, methods=["GET", "POST", "DELETE"])
def mcp():
	request = frappe.request
	if request.method != "POST":
		# no SSE stream (GET) and no sessions to terminate (DELETE)
		return _json_response(
			_error(None, SERVER_ERROR, _("Method not allowed; use POST")),
			status=405,
			headers={"Allow": "POST"},
		)

	user = frappe.session.user
	settings = get_settings()
	raw = request.get_data(as_text=True)

	try:
		_check_access(settings, user)
	except _Denied as e:
		_log_denied(settings, user, raw, e.message)
		return _json_response(_error(None, SERVER_ERROR, e.message), status=e.status)

	if user == "Guest":
		return _json_response(
			_error(None, SERVER_ERROR, _("Authentication required")),
			status=401,
			headers={"WWW-Authenticate": www_authenticate_header()},
		)

	try:
		message = json.loads(raw)
	except ValueError:
		return _json_response(_error(None, PARSE_ERROR, _("Parse error: body is not valid JSON")), status=400)

	if isinstance(message, list):
		return _json_response(_error(None, INVALID_REQUEST, _("Invalid Request: batching not supported")))
	if not isinstance(message, dict):
		return _json_response(_error(None, INVALID_REQUEST, _("Invalid Request")))

	if "method" not in message and ("result" in message or "error" in message):
		# a response to a server->client request; we never send any, just acknowledge
		return Response(status=202)

	msg_id = message.get("id")
	method = message.get("method")
	if message.get("jsonrpc") != "2.0" or not isinstance(method, str) or not method:
		# a message without an id is a notification we cannot accept: HTTP error, not 202
		status = 200 if "id" in message else 400
		return _json_response(_error(msg_id, INVALID_REQUEST, _("Invalid Request")), status=status)

	if "id" not in message:
		# notification (e.g. notifications/initialized): no response body
		return Response(status=202)

	params = message.get("params")
	if params is None:
		params = {}

	version, refusal = _request_version(request, msg_id, method, params)
	if refusal is not None:
		return _json_response(refusal, status=400)

	try:
		body = _dispatch(settings, user, msg_id, method, params, version)
	except Exception:
		frappe.log_error(title="frappe_mcp endpoint error")
		body = _error(msg_id, INTERNAL_ERROR, _("Internal error"))
	if version in STATELESS_VERSIONS and isinstance(body.get("result"), dict):
		body["result"].setdefault("resultType", "complete")
		body["result"].setdefault("_meta", {})[META_SERVER_INFO] = _server_info()
	return _json_response(body)


def _header(request, name):
	"""A request header, with the spec's =?base64?...?= encoding undone."""
	value = request.headers.get(name)
	if isinstance(value, str) and value.startswith("=?base64?") and value.endswith("?="):
		import base64

		try:
			return base64.b64decode(value[len("=?base64?") : -2]).decode("utf-8")
		except (ValueError, UnicodeDecodeError):
			return None
	return value


def _request_version(request, msg_id, method, params):
	"""(version, None), or (None, error body) for a 400.

	The version comes from the MCP-Protocol-Version header or params._meta (2026-07-28); None when a
	2025 client sends neither (it negotiated in initialize). Stateless requests must have matching
	Mcp-Method and Mcp-Name headers when they send them.
	"""
	header = _header(request, "MCP-Protocol-Version")
	meta = params.get("_meta") if isinstance(params, dict) else None
	in_meta = meta.get(META_VERSION) if isinstance(meta, dict) else None
	if header and in_meta and header != in_meta:
		return None, _error(
			msg_id,
			HEADER_MISMATCH,
			_("Header mismatch: MCP-Protocol-Version {0} does not match _meta {1}").format(header, in_meta),
		)
	version = in_meta or header
	if version is None or method == "initialize":
		return version, None
	if version not in SUPPORTED_PROTOCOL_VERSIONS:
		body = _error(
			msg_id, UNSUPPORTED_PROTOCOL_VERSION, _("Unsupported protocol version: {0}").format(version)
		)
		body["error"]["data"] = {"supported": list(SUPPORTED_PROTOCOL_VERSIONS), "requested": version}
		return None, body
	if version in STATELESS_VERSIONS:
		mcp_method = _header(request, "Mcp-Method")
		if mcp_method is not None and mcp_method != method:
			return None, _error(
				msg_id,
				HEADER_MISMATCH,
				_("Header mismatch: Mcp-Method header value {0} does not match body value {1}").format(
					repr(mcp_method), repr(method)
				),
			)
		name = _header(request, "Mcp-Name")
		if method in NAMED_METHODS and name is not None and name != params.get("name"):
			return None, _error(
				msg_id,
				HEADER_MISMATCH,
				_("Header mismatch: Mcp-Name header value {0} does not match body value {1}").format(
					repr(name), repr(params.get("name"))
				),
			)
	return version, None


def _server_info():
	return {"name": "frappe_mcp", "title": "crenyaMCP", "version": frappe_mcp.__version__}


# our own method: the text a user typed, with personal data as codes, before a client gives it to its model
MASK_TEXT = "crenya/mask_text"


def _capabilities(settings=None):
	always = bool(settings) and settings.get("mask_personal_data") == "Always"
	return {
		"tools": {"listChanged": False},
		"prompts": {"listChanged": False},
		"experimental": {MASK_TEXT: {"always": always}, phones.METHOD: {"allowed": phones.allowed(settings)}},
	}


def _mask_text(settings, msg_id, params):
	texts = params.get("texts")
	if (
		not isinstance(texts, list)
		or len(texts) > masking.MAX_TEXTS
		or not all(isinstance(t, str) for t in texts)
		or sum(map(len, texts)) > masking.MAX_TEXT_CHARS
	):
		return _error(
			msg_id,
			INVALID_PARAMS,
			_("texts must be a list of at most {0} strings, {1} characters in all").format(
				masking.MAX_TEXTS, masking.MAX_TEXT_CHARS
			),
		)
	if not masking.wanted(settings):
		return _result(msg_id, {"texts": texts, "masked": False})
	masked, table = masking.mask_texts(texts)
	masking.remember(table)
	return _result(msg_id, {"texts": masked, "masked": True, "_meta": {masking.META_KEY: table}})


def _check_access(settings, user):
	if not settings.enabled:
		raise _Denied(503, _("The MCP connector is disabled on this site"))
	if user == "Guest":
		return

	allowed = {row.role for row in settings.get("allowed_roles") or [] if row.role}
	if allowed:
		if not allowed & set(frappe.get_roles(user)):
			raise _Denied(403, _("You are not allowed to use the MCP connector"))
	elif user != "Administrator" and frappe.db.get_value("User", user, "user_type") != "System User":
		raise _Denied(403, _("The MCP connector is only available to desk users"))


def _dispatch(settings, user, msg_id, method, params, version=None):
	if not isinstance(params, dict):
		return _error(msg_id, INVALID_PARAMS, _("params must be an object"))
	stateless = version in STATELESS_VERSIONS

	if method == "initialize":
		requested = params.get("protocolVersion")
		handshake = [v for v in SUPPORTED_PROTOCOL_VERSIONS if v not in STATELESS_VERSIONS]
		negotiated = requested if requested in handshake else LATEST_HANDSHAKE_VERSION
		return _result(
			msg_id,
			{
				"protocolVersion": negotiated,
				"capabilities": _capabilities(settings),
				"serverInfo": _server_info(),
				"instructions": INSTRUCTIONS,
			},
		)

	if method == "server/discover":
		return _result(
			msg_id,
			{
				"supportedVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
				"capabilities": _capabilities(settings),
				"serverInfo": _server_info(),
				"instructions": INSTRUCTIONS,
			},
		)

	if method == "ping":
		return _result(msg_id, {})

	# lists depend on the user's permissions and the site's apps: cacheable, but only per user
	cache = {"ttlMs": TOOLS_LIST_TTL_MS, "cacheScope": "private"} if stateless else {}

	if method == "tools/list":
		tools = available_tools()
		return _result(
			msg_id,
			{"tools": [_tool_definition(name, tools[name]) for name in sorted(tools)], **cache},
		)

	if method == "prompts/list":
		return _result(msg_id, {"prompts": playbooks.prompt_definitions(), **cache})

	if method == "prompts/get":
		try:
			return _result(msg_id, playbooks.get_prompt(params.get("name"), params.get("arguments")))
		except ToolError as e:
			return _error(msg_id, INVALID_PARAMS, str(e))

	if method == "tools/call":
		return _tools_call(settings, user, msg_id, params, stateless)

	if method == MASK_TEXT:
		return _mask_text(settings, msg_id, params)

	if method == phones.METHOD:
		try:
			return _result(msg_id, phones.register(settings, user, params))
		except ToolError as e:
			return _error(msg_id, INVALID_PARAMS, str(e))

	return _error(msg_id, METHOD_NOT_FOUND, _("Method not found: {0}").format(method))


def _tool_definition(name, spec):
	return {
		"name": name,
		"description": spec["description"],
		"inputSchema": spec["inputSchema"],
		"annotations": {
			"title": spec.get("title") or name.replace("_", " ").title(),
			**spec["annotations"],
		},
	}


def _tools_call(settings, user, msg_id, params, stateless=False):
	name = params.get("name")
	arguments = params.get("arguments")
	if arguments is None:
		arguments = {}
	if get_tool(name) is None:
		return _error(msg_id, INVALID_PARAMS, _("Unknown tool: {0}").format(name))
	if not isinstance(arguments, dict):
		return _error(msg_id, INVALID_PARAMS, _("arguments must be an object"))

	# personal data hidden from the model: its codes become real values before the tool sees them
	masked = masking.wanted(settings)
	known = {}
	if masked:
		arguments = masking.unmask(arguments, known)

	if confirm.applies(settings, name, params, stateless):
		if "requestState" in params or "inputResponses" in params:
			said = confirm.answer(params, user, name, arguments)
		else:
			said = "ask"
		if said == "ask":
			asking = confirm.ask(user, name, arguments)
			if asking is not None:
				return _result(msg_id, asking)
		elif said == "no":
			text = confirm.declined(name, arguments)
			if settings.log_requests:
				audit.insert_log(
					user=user,
					method="tools/call",
					tool=name,
					arguments=audit.json_field(audit.redact(arguments)),
					status="Error",
					error=text,
				)
			return _result(msg_id, {"content": [{"type": "text", "text": text}], "isError": True})

	started = time.monotonic()
	row_count = None
	frappe.flags.frappe_mcp_write_logged = False
	try:
		output = call_tool(name, arguments)
		# extra MCP content blocks (images from read_attachment) travel next to the JSON text
		extra = output.pop("_content", None) if isinstance(output, dict) else None
		if masked:
			masker = masking.Masker(masking.directory())
			masker.seed(known)
			output = masker.mask(json.loads(json.dumps(output, default=str)))
		# round-trip so that structuredContent is guaranteed plain JSON
		text = json.dumps(output, default=str, ensure_ascii=False)
		structured = json.loads(text)
		if isinstance(structured, dict) and isinstance(structured.get("rows"), list):
			row_count = len(structured["rows"])
		result = {
			"content": [{"type": "text", "text": text}, *(extra or [])],
			"structuredContent": structured,
			"isError": False,
		}
		status, error = "Success", None
	except ToolError as e:
		error = str(e) or _("Tool error")
		shown = error
		if masked:
			masker = masking.Masker(masking.directory())
			masker.seed(known)
			shown = masker.scrub_text(error)
		result = {"content": [{"type": "text", "text": shown}], "isError": True}
		status = "Error"

	if masked and masker.table:
		masking.remember(masker.table)
		# for the client to show real names to the user; not part of what the model reads
		result["_meta"] = {masking.META_KEY: masker.table}

	# write tools and run_action log every attempt themselves (audit.log_write): no second row,
	# unless the call was refused before reaching the tool (e.g. a bad argument)
	if settings.log_requests and not (_is_write_tool(name) and frappe.flags.frappe_mcp_write_logged):
		audit.insert_log(
			user=user,
			method="tools/call",
			tool=name,
			arguments=audit.json_field(audit.redact(arguments)),
			status=status,
			row_count=row_count,
			duration_ms=int((time.monotonic() - started) * 1000),
			error=error,
		)
	return _result(msg_id, result)


def _is_write_tool(name):
	spec = get_tool(name)
	return bool(spec) and spec["annotations"].get("readOnlyHint") is False


def _log_denied(settings, user, raw, message):
	if user == "Guest" or not settings.log_requests:
		return
	method = tool = None
	try:
		parsed = json.loads(raw)
		if isinstance(parsed, dict):
			method = parsed.get("method") if isinstance(parsed.get("method"), str) else None
			params = parsed.get("params")
			if method == "tools/call" and isinstance(params, dict) and isinstance(params.get("name"), str):
				tool = params["name"]
	except ValueError:
		pass
	audit.insert_log(user=user, method=method, tool=tool, status="Denied", error=message)


def _result(msg_id, result):
	return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id, code, message):
	return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _json_response(body, status=200, headers=None):
	response = Response(
		json.dumps(body, default=str, ensure_ascii=False),
		status=status,
		content_type="application/json",
	)
	for key, value in (headers or {}).items():
		response.headers[key] = value
	return response
