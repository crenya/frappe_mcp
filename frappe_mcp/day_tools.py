"""Read-only "what needs me today" for the signed-in user, across departments.

Each check runs only when its DocTypes exist and the user may read them, and every query goes through
the user's permissions, so a manager sees their whole team and an employee sees only their own
records. A check the user may not read is skipped (and named in `skipped`), never an error. No
language model is involved: clients show the items as they are, or phrase them in the user's language.
"""

import json
from urllib.parse import urlencode

import frappe
from frappe import _
from frappe.utils import add_days, add_to_date, date_diff, flt, fmt_money, getdate, now_datetime

from frappe_mcp.business_tools import _as_of, query
from frappe_mcp.compliance_status import FINANCIAL, WAITING_HOURS, WINDOW_DAYS, discover, rows_for
from frappe_mcp.guards import ToolError, clamp_limit
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import READ_ANNOTATIONS

SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
RECORDS_PER_ITEM = 5
MAX_STATUS_ITEMS = 10


def _item(department, key, title, count, severity, prompt, records=(), detail=None, actions=(), amount=None):
	"""`prompt` is the main fix, asked as a question; `actions` are buttons: {label, do} asks the
	assistant to do a step, {label, open} opens a page on the site (a /app/ path). `amount` is the
	money or quantity behind the count, when there is one number for it."""
	item = {
		"department": department,
		"key": key,
		"title": title,
		"count": count,
		"severity": severity,
		"detail": detail,
		"prompt": prompt,
		"records": list(records)[:RECORDS_PER_ITEM],
		"actions": list(actions),
	}
	if amount is not None:
		item["amount"] = amount
	return item


def _do(label, prompt):
	return {"label": label, "do": prompt}


def _open(label, path):
	return {"label": label, "open": path.replace(" ", "%20")}


def _ref(doctype, name, label=None):
	return {"doctype": doctype, "name": name, "label": label or name}


def _exists(*doctypes):
	return all(frappe.db.exists("DocType", dt) for dt in doctypes)


def _money(totals):
	"""{"INR": 1200.0, "USD": 50.0} -> "₹1,200.00, $50.00" (largest first)."""
	parts = sorted(totals.items(), key=lambda kv: -kv[1])
	return ", ".join(fmt_money(amount, currency=cur) for cur, amount in parts)


def _single_amount(totals):
	"""The total when it is in one currency; amounts in different currencies are not added up."""
	return round(next(iter(totals.values())), 2) if len(totals) == 1 else None


# ------------------------------------------------------------------ checks
# Each check returns a list of items. Checks fail and are skipped one by one, so a DocType that is
# blocked or not readable hides only its own item.


def _workflow_actions(user, as_of):
	rows = query(
		"Workflow Action",
		[["status", "=", "Open"]],
		["name", "reference_doctype", "reference_name", "workflow_state", "creation"],
		"creation asc",
	)
	if not rows:
		return []
	oldest = date_diff(as_of, getdate(rows[0].creation))
	return [
		_item(
			"Approvals",
			"workflow_actions",
			_("{0} documents wait for your workflow action").format(len(rows)),
			len(rows),
			"high" if oldest > 2 else "medium",
			_("Show the documents waiting for my workflow approval, oldest first."),
			[
				_ref(r.reference_doctype, r.reference_name, f"{r.reference_doctype} {r.reference_name}")
				for r in rows
			],
			_("Oldest waiting {0} days").format(oldest) if oldest else None,
		)
	]


def _leave_to_approve(user, as_of):
	rows = query(
		"Leave Application",
		[["status", "=", "Open"], ["docstatus", "=", 0], ["leave_approver", "=", user]],
		["name", "employee_name", "leave_type", "from_date", "to_date", "posting_date"],
		"from_date asc",
	)
	if not rows:
		return []
	soonest = date_diff(rows[0].from_date, as_of)
	return [
		_item(
			"Approvals",
			"leave_to_approve",
			_("{0} leave applications wait for your approval").format(len(rows)),
			len(rows),
			"high" if soonest <= 2 else "medium",
			_("Show the leave applications waiting for my approval and whether anyone overlaps."),
			[_ref("Leave Application", r.name, f"{r.employee_name} · {r.leave_type}") for r in rows],
			_("The first starts in {0} days").format(soonest)
			if soonest > 0
			else _("One has already started"),
		)
	]


def _expenses_to_approve(user, as_of):
	rows = query(
		"Expense Claim",
		[["approval_status", "=", "Draft"], ["docstatus", "=", 0], ["expense_approver", "=", user]],
		["name", "employee_name", "total_claimed_amount", "posting_date"],
		"posting_date asc",
	)
	if not rows:
		return []
	return [
		_item(
			"Approvals",
			"expenses_to_approve",
			_("{0} expense claims wait for your approval").format(len(rows)),
			len(rows),
			"medium",
			_("Show the expense claims waiting for my approval."),
			[_ref("Expense Claim", r.name, r.employee_name) for r in rows],
		)
	]


def _todos(user, as_of):
	rows = query(
		"ToDo",
		[["status", "=", "Open"], ["allocated_to", "=", user], ["date", "<=", as_of]],
		["name", "description", "date", "reference_type", "reference_name"],
		"date asc",
	)
	if not rows:
		return []
	overdue = [r for r in rows if getdate(r.date) < as_of]
	return [
		_item(
			"My tasks",
			"todos_due",
			_("{0} of your tasks are due or overdue").format(len(rows)),
			len(rows),
			"high" if overdue else "medium",
			_("List my open ToDos that are due or overdue, with what each one is about."),
			[
				_ref(
					r.reference_type or "ToDo",
					r.reference_name or r.name,
					frappe.utils.strip_html(r.description or "")[:80],
				)
				for r in rows
			],
			_("{0} overdue").format(len(overdue)) if overdue else None,
		)
	]


def _receivables(user, as_of):
	rows = query(
		"Sales Invoice",
		[["docstatus", "=", 1], ["outstanding_amount", ">", 0], ["due_date", "<", as_of]],
		["name", "customer", "currency", "outstanding_amount", "due_date"],
		"due_date asc",
	)
	if not rows:
		return []
	totals, old, customers = {}, {}, set()
	newly = 0
	for r in rows:
		totals[r.currency] = totals.get(r.currency, 0) + flt(r.outstanding_amount)
		customers.add(r.customer)
		if date_diff(as_of, r.due_date) > 60:
			old[r.currency] = old.get(r.currency, 0) + flt(r.outstanding_amount)
		if date_diff(as_of, r.due_date) <= 7:
			newly += 1
	details = [
		d
		for d in (
			_("{0} is more than 60 days late").format(_money(old)) if old else None,
			_("{0} became overdue in the last 7 days").format(newly) if newly else None,
		)
		if d
	]
	return [
		_item(
			"Accounts",
			"overdue_receivables",
			_("{0} overdue from {1} customers").format(_money(totals), len(customers)),
			len(rows),
			"high" if old else "medium",
			_("Which customers owe us past their due date? Oldest and largest first, and draft reminders."),
			[_ref("Sales Invoice", r.name, f"{r.customer} · {r.name}") for r in rows],
			"; ".join(details) or None,
			[
				_do(
					_("Draft reminders"),
					_("Draft a payment reminder for each customer with overdue invoices, oldest first."),
				),
				_open(_("Receivables report"), "/app/query-report/Accounts Receivable"),
			],
			amount=_single_amount(totals),
		)
	]


def _payables(user, as_of):
	rows = query(
		"Purchase Invoice",
		[["docstatus", "=", 1], ["outstanding_amount", ">", 0], ["due_date", "<=", add_days(as_of, 7)]],
		["name", "supplier", "currency", "outstanding_amount", "due_date"],
		"due_date asc",
	)
	if not rows:
		return []
	totals = {}
	for r in rows:
		totals[r.currency] = totals.get(r.currency, 0) + flt(r.outstanding_amount)
	late = sum(1 for r in rows if getdate(r.due_date) < as_of)
	return [
		_item(
			"Accounts",
			"payables_due",
			_("{0} to pay suppliers this week").format(_money(totals)),
			len(rows),
			"high" if late else "medium",
			_("Which supplier invoices are due this week or already overdue?"),
			[_ref("Purchase Invoice", r.name, f"{r.supplier} · {r.name}") for r in rows],
			_("{0} already past due").format(late) if late else None,
			[
				_do(
					_("Plan payments"),
					_(
						"Which supplier invoices should I pay this week? Suggest a payment plan, oldest first."
					),
				),
				_open(_("Payables report"), "/app/query-report/Accounts Payable"),
			],
			amount=_single_amount(totals),
		)
	]


def _open_leave(user, as_of):
	rows = query(
		"Leave Application",
		[["status", "=", "Open"], ["docstatus", "=", 0], ["leave_approver", "!=", user]],
		["name", "employee_name", "leave_type", "posting_date"],
		"posting_date asc",
	)
	if not rows:
		return []
	return [
		_item(
			"HR",
			"leave_pending",
			_("{0} leave applications are still open").format(len(rows)),
			len(rows),
			"low",
			_("Show open leave applications, oldest first, with their approvers."),
			[_ref("Leave Application", r.name, f"{r.employee_name} · {r.leave_type}") for r in rows],
			_("Oldest waiting {0} days").format(date_diff(as_of, rows[0].posting_date)),
		)
	]


def _active_employees():
	return query(
		"Employee", [["status", "=", "Active"]], ["name", "employee_name", "company", "holiday_list"]
	)


def _salary_structures(user, as_of):
	# assignments first: a user who may not read them is skipped even when there are no employees yet
	assigned = {
		r.employee
		for r in query(
			"Salary Structure Assignment",
			[["docstatus", "=", 1], ["from_date", "<=", as_of]],
			["employee"],
		)
	}
	employees = _active_employees()
	if not employees:
		return []
	missing = [e for e in employees if e.name not in assigned]
	if not missing:
		return []
	return [
		_item(
			"HR",
			"no_salary_structure",
			_("{0} active employees have no salary structure").format(len(missing)),
			len(missing),
			"high",
			_("Which active employees have no salary structure assignment? Group them by company."),
			[_ref("Employee", e.name, e.employee_name) for e in missing],
			_("Payroll will skip them"),
		)
	]


def _holidays(user, as_of):
	return _holiday_lists(_active_employees(), as_of)


def _holiday_lists(employees, as_of):
	used = {e.holiday_list for e in employees if e.get("holiday_list")}
	companies = {e.company for e in employees if e.get("company")}
	if companies:
		used |= {
			c.default_holiday_list
			for c in query("Company", [["name", "in", list(companies)]], ["name", "default_holiday_list"])
			if c.get("default_holiday_list")
		}
	if not used:
		return []
	# sorted here: Frappe's query guard rejects "order by to_date" (also a SQL function name)
	ending = sorted(
		(
			h
			for h in query("Holiday List", [["name", "in", list(used)]], ["name", "to_date"])
			if h.to_date and getdate(h.to_date) <= add_days(as_of, 45)
		),
		key=lambda h: getdate(h.to_date),
	)
	if not ending:
		return []
	first = ending[0]
	return [
		_item(
			"HR",
			"holiday_list_ending",
			_("Holiday list {0} ends on {1}").format(first.name, frappe.format(first.to_date, "Date"))
			if len(ending) == 1
			else _("{0} holiday lists end within 45 days").format(len(ending)),
			len(ending),
			"high" if getdate(first.to_date) < as_of else "medium",
			_("Which holiday lists end soon, and who uses them? Help me set up next year's holidays."),
			[_ref("Holiday List", h.name) for h in ending],
			_("Attendance and payroll need next year's holidays"),
		)
	]


def _ticket_label(row):
	return f"{row['name']} · {row.get('subject') or ''}"[:80]


def _support(user, as_of):
	from frappe_mcp.support_tools import support_queue

	queue = support_queue(limit=RECORDS_PER_ITEM)
	doctype = queue["doctype"]
	items = []
	breached = queue["sla_breached"]
	if breached:
		items.append(
			_item(
				"Support",
				"sla_breached",
				_("{0} tickets are past their SLA").format(len(breached)),
				len(breached),
				"high",
				_("Run the helpdesk triage: SLA breaches first, with draft replies."),
				[_ref(doctype, r["name"], _ticket_label(r)) for r in breached],
			)
		)
	if queue["unassigned"]:
		items.append(
			_item(
				"Support",
				"unassigned_tickets",
				_("{0} open tickets have nobody assigned").format(len(queue["unassigned"])),
				len(queue["unassigned"]),
				"medium",
				_("Show unassigned open tickets and suggest who should take each one."),
				[_ref(doctype, r["name"], _ticket_label(r)) for r in queue["unassigned"]],
			)
		)
	mine = support_queue(assigned_to=user, limit=RECORDS_PER_ITEM)
	if mine["open_count"]:
		items.append(
			_item(
				"Support",
				"my_tickets",
				_("{0} open tickets are assigned to you").format(mine["open_count"]),
				mine["open_count"],
				"medium",
				_("Show my open tickets, most urgent first, with draft replies."),
				[_ref(doctype, r["name"], _ticket_label(r)) for r in mine["oldest"]],
			)
		)
	# HD Ticket or Issue, whichever the queue read
	for item in items:
		item["actions"] = [_open(_("Open tickets"), f"/app/{doctype.lower().replace(' ', '-')}?status=Open")]
	return items


def _buying(user, as_of):
	rows = query(
		"Purchase Order",
		[
			["docstatus", "=", 1],
			["per_received", "<", 100],
			["status", "not in", ["Closed", "Completed", "On Hold", "Delivered"]],
			["schedule_date", "<", as_of],
		],
		["name", "supplier_name", "schedule_date"],
		"schedule_date asc",
	)
	if not rows:
		return []
	return [
		_item(
			"Procurement",
			"late_purchase_orders",
			_("{0} purchase orders are past their required date").format(len(rows)),
			len(rows),
			"medium",
			_("Which purchase orders are late? Group by supplier and draft chaser emails."),
			[_ref("Purchase Order", r.name, f"{r.supplier_name} · {r.name}") for r in rows],
			_("Oldest {0} days late").format(date_diff(as_of, rows[0].schedule_date)),
			[
				_do(
					_("Draft chaser emails"),
					_("Draft one chaser email per supplier for their late purchase orders."),
				),
				_open(_("Open purchase orders"), "/app/purchase-order?status=To Receive and Bill"),
			],
		)
	]


def _stock(user, as_of):
	from frappe_mcp.stock_tools import stock_reorder

	result = stock_reorder(limit=RECORDS_PER_ITEM)
	if not result["line_count"]:
		return []
	below_zero = sum(1 for r in result["rows"] if flt(r.get("projected_qty")) < 0)
	return [
		_item(
			"Stock",
			"reorder",
			_("{0} stock lines are below their reorder level").format(result["line_count"]),
			result["line_count"],
			"high" if below_zero else "medium",
			_("Which items need reordering? Prepare draft material requests."),
			[
				_ref("Item", r["item_code"], f"{r['item_code']} · {r.get('warehouse') or ''}")
				for r in result["rows"]
			],
			_("{0} already below zero").format(below_zero) if below_zero else None,
			[
				_do(
					_("Draft material requests"),
					_(
						"Prepare draft material requests for the items below their reorder level, by warehouse."
					),
				),
				_open(_("Stock report"), "/app/query-report/Stock Projected Qty"),
			],
		)
	]


def _bill_lines_without_item(user, as_of):
	"""Draft bills with lines not linked to an item yet: usually an item missing from the records."""
	rows = query(
		"Purchase Invoice",
		[["docstatus", "=", 0], ["Purchase Invoice Item", "item_code", "is", "not set"]],
		["name", "supplier", "bill_no"],
		"`tabPurchase Invoice`.modified desc",  # the item join makes a bare "modified" ambiguous
	)
	if not rows:
		return []
	names = list(dict.fromkeys(r.name for r in rows))
	first = names[0]
	return [
		_item(
			"Accounts",
			"bill_lines_without_item",
			_("{0} draft bills have lines without an item").format(len(names)),
			len(names),
			"medium",
			_(
				"Draft purchase invoice {0} has lines that are not linked to an item. Check them with match_masters and set up the missing items properly."
			).format(first),
			[_ref("Purchase Invoice", n) for n in names],
			_("The items are probably not in your records yet"),
			[
				_do(
					_("Set up the missing items"),
					_(
						"For the draft purchase invoices with lines without an item, find or set up each missing item properly, then update the bills."
					),
				),
				_open(_("Open draft bills"), "/app/purchase-invoice?docstatus=0"),
			],
		)
	]


DRAFT_DOCTYPES = (
	"Sales Invoice",
	"Purchase Invoice",
	"Payment Entry",
	"Journal Entry",
	"Delivery Note",
	"Purchase Receipt",
)


def _drafts_to_finish(user, as_of):
	"""Drafts left for more than 2 days: posted late or forgotten."""
	items = []
	cutoff = add_days(as_of, -2)
	for doctype in DRAFT_DOCTYPES:
		if not _exists(doctype) or not frappe.has_permission(doctype, "read"):
			continue
		rows = query(
			doctype, [["docstatus", "=", 0], ["modified", "<", cutoff]], ["name", "modified"], "modified asc"
		)
		if rows:
			items.append((doctype, rows))
	if not items:
		return []
	total = sum(len(r) for _dt, r in items)
	return [
		_item(
			"Accounts",
			"stale_drafts",
			_("{0} drafts have waited more than 2 days").format(total),
			total,
			"low",
			_(
				"Show the drafts older than 2 days by type, and say for each whether it looks ready to submit."
			),
			[_ref(dt, r.name, f"{dt} · {r.name}") for dt, rows in items for r in rows],
			", ".join(f"{len(rows)} {dt}" for dt, rows in items),
			[
				_do(
					_("Review drafts"),
					_(
						"Review the drafts older than 2 days: which are ready to submit and what is missing in the rest?"
					),
				)
			],
		)
	]


def _late_deliveries(user, as_of):
	rows = query(
		"Sales Order",
		[
			["docstatus", "=", 1],
			["per_delivered", "<", 100],
			["status", "not in", ["Closed", "Completed", "On Hold"]],
			["delivery_date", "<", as_of],
		],
		["name", "customer_name", "delivery_date"],
		"delivery_date asc",
	)
	if not rows:
		return []
	return [
		_item(
			"Sales",
			"late_deliveries",
			_("{0} sales orders are past their delivery date").format(len(rows)),
			len(rows),
			"high" if date_diff(as_of, rows[0].delivery_date) > 7 else "medium",
			_("Which sales orders are late to deliver? Group by customer, with what is still to deliver."),
			[_ref("Sales Order", r.name, f"{r.customer_name} · {r.name}") for r in rows],
			_("Oldest {0} days late").format(date_diff(as_of, rows[0].delivery_date)),
			[
				_do(
					_("Plan deliveries"),
					_(
						"Plan the late deliveries: which sales orders can be delivered from current stock? Prepare draft delivery notes for those."
					),
				),
				_open(_("Orders to deliver"), "/app/sales-order?status=To Deliver and Bill"),
			],
		)
	]


def _bank_unreconciled(user, as_of):
	rows = query(
		"Bank Transaction",
		[["docstatus", "=", 1], ["status", "=", "Unreconciled"]],
		["name", "date", "bank_account"],
		"date asc",
	)
	if not rows:
		return []
	return [
		_item(
			"Accounts",
			"bank_unreconciled",
			_("{0} bank transactions are not reconciled").format(len(rows)),
			len(rows),
			"medium" if date_diff(as_of, rows[0].date) > 30 else "low",
			_("Match the unreconciled bank transactions to payments and journal entries, oldest first."),
			[_ref("Bank Transaction", r.name, f"{r.date} · {r.name}") for r in rows],
			_("Oldest from {0}").format(rows[0].date),
			[_open(_("Bank reconciliation"), "/app/bank-reconciliation-tool")],
		)
	]


def _metric_alerts(user, as_of):
	"""Metric alerts of this user that have crossed their level, as of the last hourly check."""
	from frappe_mcp.basis import answer_basis
	from frappe_mcp.metric_alerts import DOCTYPE, condition_text, number_text

	rows = frappe.get_list(
		DOCTYPE,
		filters={"user": user, "enabled": 1, "state": "crossed"},
		fields=[
			"name",
			"label",
			"reference_doctype",
			"measure",
			"field",
			"filters",
			"op",
			"threshold",
			"last_value",
		],
		order_by="creation asc",
	)
	items = []
	for r in rows:
		actions = []
		if frappe.has_permission(r.reference_doctype, "read"):
			try:
				filters = json.loads(r.filters) if r.filters else None
				path = answer_basis(frappe.get_meta(r.reference_doctype), filters)["open"]
				actions.append(_open(_("Open the list"), path))
			except Exception:
				frappe.clear_last_message()
		item = _item(
			"Metrics",
			"metric_alert",
			_("{0} is {1}").format(r.label, number_text(r.last_value)),
			1,
			"high",
			_("Why is {0} at {1}? Show what is behind it.").format(r.label, number_text(r.last_value)),
			detail=_("You asked to be told when it is {0}").format(condition_text(r)),
			actions=actions,
			amount=r.last_value,
		)
		item["ref"] = r.name
		items.append(item)
	return items


def _failed_schedules(user, as_of):
	"""Scheduled reports of this user whose last send failed."""
	rows = frappe.get_list(
		"MCP Report Schedule",
		filters={"user": user, "enabled": 1, "last_error": ["is", "set"]},
		fields=["name", "title", "last_error"],
		order_by="creation asc",
	)
	items = []
	for r in rows:
		item = _item(
			"Reports",
			"report_schedule_failed",
			_("Scheduled report {0} failed: {1}").format(r.title, r.last_error),
			1,
			"medium",
			_("Why did my scheduled report {0} fail, and how do I fix it?").format(r.title),
			actions=[_open(_("Open the schedule"), f"/app/mcp-report-schedule/{r.name}")],
		)
		item["ref"] = r.name
		items.append(item)
	return items


def _list_open(doctype, filters):
	return f"/app/{doctype.lower().replace(' ', '-')}?" + urlencode(
		{k: json.dumps(v) if isinstance(v, list) else v for k, v in filters.items()}
	)


def _plural(doctype, count):
	if count == 1:
		return doctype
	return f"{doctype[:-1]}ies" if doctype.endswith("y") else f"{doctype}s"


def _status_item(rec, kind, rows, listing, as_of):
	parent = rec["parent_doctype"]
	shown = sorted({r["value"] for r in rows if r["value"]})
	title = _("{0} {1}: {2} is {3} ({4})").format(
		len(rows),
		_plural(parent, len(rows)),
		rec["label"],
		_(" or ").join(shown),
		rec["app_title"] or _("this site's own field"),
	)
	problem = kind == "problem"
	oldest = getdate(rows[0]["date"]) if rows[0]["date"] else None
	item = _item(
		"Accounts" if parent in FINANCIAL else frappe.get_meta(parent).module,
		f"doc_status_{kind}:{parent}:{rec['field']}",
		title,
		len(rows),
		"high" if problem else "medium",
		_("Which {0} have {1} {2}, and why? Group by party.").format(
			_plural(parent, 2), rec["label"], _(" or ").join(shown)
		),
		[
			_ref(parent, r["name"], f"{r['party']} \u00b7 {r['name']}" if r["party"] else r["name"])
			for r in rows
		],
		(
			_("Last {0} days; oldest {1}").format(WINDOW_DAYS, oldest)
			if problem
			else _("Still waiting after {0} hours; oldest {1}").format(WAITING_HOURS, oldest)
		),
		[_open(_("Open the list"), _list_open(*listing))],
	)
	item["ref"] = f"{rec['doctype']}:{rec['field']}"
	return item


def _doc_status(user, as_of):
	"""Compliance and integration statuses found on this site (see compliance_status): one item per
	status field with submitted documents in a problem status in the last 30 days, or still waiting
	after 24 hours. Nothing here names an app or a country."""
	items = []
	for rec in discover():
		if not (_exists(rec["parent_doctype"], rec["doctype"])):
			continue
		for kind in ("problem", "waiting"):
			if not rec[f"{kind}_values"]:
				continue
			try:
				rows, listing = rows_for(rec, kind, as_of)
			except (ToolError, frappe.PermissionError):
				frappe.clear_last_message()
				continue  # a DocType this user may not read
			if rows:
				items.append(_status_item(rec, kind, rows, listing, as_of))
	items.sort(key=lambda i: (SEVERITY_ORDER[i["severity"]], -i["count"]))
	return items[:MAX_STATUS_ITEMS]


def _default_actions():
	"""Buttons for items whose check does not set its own."""
	return {
		"workflow_actions": [
			_do(
				_("Review approvals"),
				_(
					"Show the documents waiting for my workflow action, oldest first, with what each one needs."
				),
			),
			_open(_("Open my approvals"), "/app/workflow-action?status=Open"),
		],
		"leave_to_approve": [
			_do(
				_("Review leave"),
				_(
					"Show the leave applications waiting for my approval, with each person's balance and overlaps."
				),
			),
			_open(_("Open leave applications"), "/app/leave-application?status=Open"),
		],
		"expenses_to_approve": [
			_do(
				_("Review expenses"),
				_("Show the expense claims waiting for my approval, with anything unusual."),
			),
			_open(_("Open expense claims"), "/app/expense-claim?approval_status=Draft"),
		],
		"todos_due": [_open(_("Open my to-dos"), "/app/todo?status=Open")],
		"leave_pending": [_open(_("Open leave applications"), "/app/leave-application?status=Open")],
		"no_salary_structure": [_open(_("Salary structure assignments"), "/app/salary-structure-assignment")],
		"holiday_list_ending": [
			_do(
				_("Draft next year's holidays"),
				_(
					"Draft next year's holiday list, copying the weekly offs and asking me for the festival dates."
				),
			),
			_open(_("Holiday lists"), "/app/holiday-list"),
		],
	}


# (check, DocTypes it needs, at least one of)
CHECKS = (
	(_workflow_actions, ("Workflow Action",), ()),
	(_leave_to_approve, ("Leave Application",), ()),
	(_expenses_to_approve, ("Expense Claim",), ()),
	(_todos, ("ToDo",), ()),
	(_receivables, ("Sales Invoice",), ()),
	(_payables, ("Purchase Invoice",), ()),
	(_open_leave, ("Leave Application",), ()),
	(_salary_structures, ("Employee", "Salary Structure Assignment"), ()),
	(_holidays, ("Employee", "Holiday List"), ()),
	(_support, (), ("HD Ticket", "Issue")),
	(_buying, ("Purchase Order",), ()),
	(_stock, ("Bin", "Item", "Stock Ledger Entry"), ()),
	(_bill_lines_without_item, ("Purchase Invoice",), ()),
	(_drafts_to_finish, (), ()),
	(_late_deliveries, ("Sales Order",), ()),
	(_bank_unreconciled, ("Bank Transaction",), ()),
	(_metric_alerts, ("MCP Metric Alert",), ()),
	(_failed_schedules, ("MCP Report Schedule",), ()),
	(_doc_status, (), ()),
)


# ------------------------------------------------------------------ since the last summary


def snapshot_key(item):
	"""One key per item; items that come in several (a metric alert each) carry a `ref`."""
	return f"{item['key']}:{item['ref']}" if item.get("ref") else item["key"]


def snapshot_of(items):
	"""What a morning summary remembers of each item: its count, its amount when it has one, and
	its title (to say what cleared)."""
	return {
		snapshot_key(i): {"count": i.get("count") or 0, "amount": i.get("amount"), "title": i.get("title")}
		for i in items
		if i.get("key")
	}


def changes_since(previous, items):
	"""Compare today's items with an earlier snapshot.

	Returns ({snapshot key: {"status": new|up|down|same, "delta": count change}}, cleared), where
	cleared lists the items that were in the snapshot and are gone. With no snapshot (None) nothing is
	compared, so the first summary does not call everything new."""
	if previous is None:
		return {}, []
	changes, seen = {}, set()
	for item in items:
		key = snapshot_key(item)
		seen.add(key)
		before = previous.get(key)
		if before is None:
			changes[key] = {"status": "new", "delta": item["count"]}
			continue
		delta = item["count"] - (before.get("count") or 0)
		changes[key] = {"status": "up" if delta > 0 else "down" if delta < 0 else "same", "delta": delta}
	cleared = [
		{"key": key, "title": before.get("title") or key}
		for key, before in previous.items()
		if key not in seen
	]
	return changes, cleared


def my_day(*, as_of=None, limit=None, since=None):
	as_of = _as_of(as_of)
	limit = clamp_limit(limit)
	user = frappe.session.user
	items, checked, skipped = [], [], []
	for check, needs, any_of in CHECKS:
		name = check.__name__.lstrip("_")
		if not _exists(*needs) or (any_of and not any(_exists(dt) for dt in any_of)):
			continue
		try:
			items.extend(check(user, as_of))
			checked.append(name)
		except (ToolError, frappe.PermissionError):
			frappe.clear_last_message()
			skipped.append(name)
		except Exception:
			# one broken check (a site's customisation, a version difference) must not hide the rest
			frappe.log_error(title=f"frappe_mcp my_day check {name}")
			frappe.clear_last_message()
			skipped.append(name)
	defaults = _default_actions()
	for item in items:
		if not item["actions"]:
			item["actions"] = defaults.get(item["key"], [])
	items.sort(key=lambda i: (SEVERITY_ORDER[i["severity"]], -i["count"]))
	extra = {}
	if since is not None:
		changes, cleared = changes_since(since, items)
		for item in items:
			item["change"] = changes[snapshot_key(item)] if changes else None
		extra["cleared"] = cleared
	full_name = frappe.utils.get_fullname(user)
	return jsonable(
		{
			"as_of": as_of,
			"user": {"id": user, "full_name": full_name, "first_name": (full_name or user).split(" ")[0]},
			"items": items[:limit],
			"item_count": len(items),
			"checked": checked,
			"skipped": skipped,
			**extra,
			"note": _(
				"Only what this user may read is checked. Each item's prompt is a ready question to ask "
				"next; its records are the first few documents behind it."
			),
		}
	)


DAY_TOOLS = {
	"my_day": {
		"func": my_day,
		"annotations": READ_ANNOTATIONS,
		"title": "My Day",
		"description": (
			"What needs the signed-in user today, across departments, limited to what they may read: "
			"documents waiting for their approval (workflow, leave, expenses), their due tasks, overdue "
			"receivables and payables due this week, HR gaps (open leave, employees without a salary "
			"structure, holiday lists ending), support tickets past SLA or unassigned or assigned to them, "
			"late purchase orders and sales deliveries, stock to reorder, draft bills with lines missing an "
			"item, drafts left unfinished and unreconciled bank transactions, crossed metric alerts the user follows and, on sites "
			"and, from whatever tax or e-invoicing apps and custom fields the site has, submitted documents whose integration or compliance status is failed or rejected, or still pending after a day. "
			"Items come most urgent first, "
			"each with a ready follow-up prompt and fix buttons (actions: {label, do} for a step to carry "
			"out, {label, open} to open a page on the site)."
		),
		"inputSchema": schema(
			{
				"as_of": {"type": "string", "description": "YYYY-MM-DD, default today"},
				"limit": {
					"type": "integer",
					"minimum": 1,
					"description": "Max items (capped by MCP Settings)",
				},
				"since": {
					"type": "object",
					"description": (
						"An earlier snapshot ({item key: {count, amount, title}}); each item then says what "
						"changed (change: new, up, down or same, with the count difference) and cleared "
						"lists what is gone."
					),
				},
			}
		),
	},
}
