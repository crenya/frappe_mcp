"""Read-only HR answer: who is out, what waits for approval, attendance gaps and upcoming dates.

Employee comes with ERPNext; leave, attendance and expense claims come with the HRMS app. Each part
is permission-checked on its own, and a part the user may not read (or whose app is not installed)
is returned as {"error": ...} instead of failing the whole call.
"""

import calendar

import frappe
from frappe import _
from frappe.utils import add_days, date_diff, flt, getdate, today

from frappe_mcp.business_tools import _as_of, query, readable_fields, section
from frappe_mcp.guards import ToolError, clamp_limit
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import READ_ANNOTATIONS

# Employee date field -> event name; birthdays and work anniversaries repeat every year
YEARLY_EVENTS = {"date_of_birth": "birthday", "date_of_joining": "work_anniversary"}
ONE_OFF_EVENTS = {
	"final_confirmation_date": "confirmation_due",
	"contract_end_date": "contract_end",
	"relieving_date": "relieving",
}


def next_yearly(date, as_of):
	"""The next occurrence of `date`'s month and day on or after `as_of` (29 Feb -> 28 Feb)."""
	date, as_of = getdate(date), getdate(as_of)
	for year in (as_of.year, as_of.year + 1):
		day = min(date.day, calendar.monthrange(year, date.month)[1])
		candidate = date.replace(year=year, day=day)
		if candidate >= as_of:
			return candidate


def upcoming_events(employees, as_of, days):
	"""Birthdays, work anniversaries, confirmations, contract ends and relievings within `days`."""
	end = add_days(as_of, days)
	events = []
	for emp in employees:
		for field, event in {**YEARLY_EVENTS, **ONE_OFF_EVENTS}.items():
			value = emp.get(field)
			if not value:
				continue
			on = next_yearly(value, as_of) if field in YEARLY_EVENTS else getdate(value)
			if not (as_of <= on <= getdate(end)):
				continue
			row = {
				"event": event,
				"date": on,
				"in_days": date_diff(on, as_of),
				"employee": emp.name,
				"employee_name": emp.get("employee_name"),
				"department": emp.get("department"),
			}
			if event == "work_anniversary":
				row["years"] = on.year - getdate(value).year
				if row["years"] < 1:
					continue
			events.append(row)
	return sorted(events, key=lambda e: (e["date"], e["event"]))


def _department_filter(doctype, department):
	if department and readable_fields(doctype, ["department"]):
		return [["department", "descendants of (inclusive)", department]]
	return []


def _filters(doctype, company, department):
	filters = _department_filter(doctype, department)
	if company:
		filters.append(["company", "=", company])
	return filters


def _employees(company, department):
	return query(
		"Employee",
		[["status", "=", "Active"], *_filters("Employee", company, department)],
		[
			"name",
			"employee_name",
			"department",
			"designation",
			"date_of_joining",
			"date_of_birth",
			"final_confirmation_date",
			"contract_end_date",
			"relieving_date",
		],
		"employee_name asc",
	)


def _headcount(employees):
	by_department = {}
	for emp in employees:
		dept = emp.get("department") or _("(no department)")
		by_department[dept] = by_department.get(dept, 0) + 1
	return {
		"active": len(employees),
		"by_department": [
			{"department": k, "count": v} for k, v in sorted(by_department.items(), key=lambda kv: -kv[1])
		],
	}


def _leave(company, department, as_of, days, limit):
	end = add_days(as_of, days)
	fields = [
		"name",
		"employee",
		"employee_name",
		"department",
		"leave_type",
		"from_date",
		"to_date",
		"total_leave_days",
		"half_day",
		"status",
		"leave_approver",
		"posting_date",
	]
	scope = _filters("Leave Application", company, department)
	approved = query(
		"Leave Application",
		[
			["status", "=", "Approved"],
			["docstatus", "=", 1],
			["from_date", "<=", end],
			["to_date", ">=", as_of],
			*scope,
		],
		fields,
		"from_date asc",
	)
	pending = query(
		"Leave Application",
		[["status", "=", "Open"], ["docstatus", "=", 0], *scope],
		fields,
		"posting_date asc",
	)
	for row in pending:
		row.days_waiting = date_diff(as_of, row.posting_date)
		row.starts_in_days = date_diff(row.from_date, as_of)
	on_leave = [r for r in approved if getdate(r.from_date) <= as_of]
	return {
		"on_leave_ids": {r.employee for r in on_leave},
		"on_leave_today": on_leave[:limit],
		"on_leave_today_count": len(on_leave),
		"starting_soon": [r for r in approved if getdate(r.from_date) > as_of][:limit],
		"pending_approval": pending[:limit],
		"pending_approval_count": len(pending),
	}


def _attendance(company, department, as_of, employees, on_leave, limit):
	rows = query(
		"Attendance",
		[
			["attendance_date", "=", as_of],
			["docstatus", "=", 1],
			*_filters("Attendance", company, department),
		],
		["employee", "status", "late_entry"],
	)
	by_status = {}
	for row in rows:
		by_status[row.status] = by_status.get(row.status, 0) + 1
	result = {
		"date": as_of,
		"by_status": by_status,
		"late_entries": sum(1 for r in rows if r.get("late_entry")),
	}
	if as_of <= getdate(today()):
		marked = {r.employee for r in rows} | on_leave
		missing = [
			{"employee": e.name, "employee_name": e.get("employee_name"), "department": e.get("department")}
			for e in employees
			if e.name not in marked
		]
		result["not_marked_count"] = len(missing)
		result["not_marked"] = missing[:limit]
		result["note"] = _("not_marked excludes employees on approved leave; holidays are not checked")
	return result


def _expense_claims(company, department, as_of, limit):
	rows = query(
		"Expense Claim",
		[
			["approval_status", "=", "Draft"],
			["docstatus", "=", 0],
			*_filters("Expense Claim", company, department),
		],
		[
			"name",
			"employee",
			"employee_name",
			"department",
			"expense_approver",
			"posting_date",
			"total_claimed_amount",
			"company",
		],
		"posting_date asc",
	)
	totals = {}
	for row in rows:
		row.days_waiting = date_diff(as_of, row.posting_date)
		key = row.get("company") or ""
		totals[key] = totals.get(key, 0.0) + flt(row.get("total_claimed_amount"))
	return {
		"pending_count": len(rows),
		"total_claimed_by_company": totals,
		"oldest": rows[:limit],
	}


def hr_overview(*, company=None, department=None, as_of=None, days=None, limit=None):
	as_of = _as_of(as_of)
	limit = clamp_limit(limit)
	try:
		days = 14 if days in (None, "") else int(days)
	except (TypeError, ValueError):
		raise ToolError(_("days must be an integer"))
	if not 1 <= days <= 366:
		raise ToolError(_("days must be between 1 and 366"))

	employees = _employees(company, department)
	leave = section(_leave, company, department, as_of, days, limit)
	on_leave = leave.pop("on_leave_ids", set())
	return jsonable(
		{
			"as_of": as_of,
			"days_ahead": days,
			"headcount": _headcount(employees),
			"leave": leave,
			"attendance": section(_attendance, company, department, as_of, employees, on_leave, limit),
			"expense_claims": section(_expense_claims, company, department, as_of, limit),
			"upcoming": upcoming_events(employees, as_of, days)[: limit * 2],
		}
	)


HR_TOOLS = {
	"hr_overview": {
		"func": hr_overview,
		"requires": ["Employee"],
		"annotations": READ_ANNOTATIONS,
		"title": "HR Overview",
		"description": (
			"HR at a glance for a company or department: active headcount by department; who is on leave "
			"today and in the next `days`; leave applications and expense claims waiting for approval, "
			"oldest first; today's attendance and active employees not marked; and upcoming birthdays, "
			"work anniversaries, confirmations, contract ends and relievings. Parts the user may not "
			"read (or HRMS not installed) come back as {error}."
		),
		"inputSchema": schema(
			{
				"company": {"type": "string"},
				"department": {"type": "string", "description": "Department, including its sub-departments"},
				"as_of": {"type": "string", "description": "YYYY-MM-DD, default today"},
				"days": {
					"type": "integer",
					"minimum": 1,
					"maximum": 366,
					"description": "Look-ahead, default 14",
				},
				"limit": {
					"type": "integer",
					"minimum": 1,
					"description": "Max rows per list (capped by MCP Settings)",
				},
			}
		),
	},
}
