"""Read-only "what needs me today" for the signed-in user, across departments.

Each check runs only when its DocTypes exist and the user may read them, and every query goes through
the user's permissions, so a manager sees their whole team and an employee sees only their own
records. A check the user may not read is skipped (and named in `skipped`), never an error. No
language model is involved: clients show the items as they are, or phrase them in the user's language.
"""

import frappe
from frappe import _
from frappe.utils import add_days, date_diff, flt, fmt_money, getdate

from frappe_mcp.business_tools import _as_of, query
from frappe_mcp.guards import ToolError, clamp_limit
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import READ_ANNOTATIONS

SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
RECORDS_PER_ITEM = 5


def _item(department, key, title, count, severity, prompt, records=(), detail=None):
	return {
		"department": department,
		"key": key,
		"title": title,
		"count": count,
		"severity": severity,
		"detail": detail,
		"prompt": prompt,
		"records": list(records)[:RECORDS_PER_ITEM],
	}


def _ref(doctype, name, label=None):
	return {"doctype": doctype, "name": name, "label": label or name}


def _exists(*doctypes):
	return all(frappe.db.exists("DocType", dt) for dt in doctypes)


def _money(totals):
	"""{"INR": 1200.0, "USD": 50.0} -> "₹1,200.00, $50.00" (largest first)."""
	parts = sorted(totals.items(), key=lambda kv: -kv[1])
	return ", ".join(fmt_money(amount, currency=cur) for cur, amount in parts)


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
	for r in rows:
		totals[r.currency] = totals.get(r.currency, 0) + flt(r.outstanding_amount)
		customers.add(r.customer)
		if date_diff(as_of, r.due_date) > 60:
			old[r.currency] = old.get(r.currency, 0) + flt(r.outstanding_amount)
	return [
		_item(
			"Accounts",
			"overdue_receivables",
			_("{0} overdue from {1} customers").format(_money(totals), len(customers)),
			len(rows),
			"high" if old else "medium",
			_("Which customers owe us past their due date? Oldest and largest first, and draft reminders."),
			[_ref("Sales Invoice", r.name, f"{r.customer} · {r.name}") for r in rows],
			_("{0} is more than 60 days late").format(_money(old)) if old else None,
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
		)
	]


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
)


def my_day(*, as_of=None, limit=None):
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
	items.sort(key=lambda i: (SEVERITY_ORDER[i["severity"]], -i["count"]))
	full_name = frappe.utils.get_fullname(user)
	return jsonable(
		{
			"as_of": as_of,
			"user": {"id": user, "full_name": full_name, "first_name": (full_name or user).split(" ")[0]},
			"items": items[:limit],
			"item_count": len(items),
			"checked": checked,
			"skipped": skipped,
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
			"late purchase orders and stock to reorder. Items come most urgent first, each with a ready "
			"follow-up prompt. Call this first when the user asks what is pending or opens a new chat."
		),
		"inputSchema": schema(
			{
				"as_of": {"type": "string", "description": "YYYY-MM-DD, default today"},
				"limit": {
					"type": "integer",
					"minimum": 1,
					"description": "Max items (capped by MCP Settings)",
				},
			}
		),
	},
}
