"""Why an employee's leave balance is what it is, traced through the leave ledger (HRMS).

explain_leave_balance: "why is my leave balance 4 and not 6?", "where did my casual leave go?", "why can't I
apply for leave?". A leave balance is the Leave Ledger Entry rows of the allocation period: the
allocation (+, new and carried forward), each submitted leave application (-), encashments (-) and
expired carry-forward. HRMS counts the leave booked in the whole allocation period, also after today. A
leave application that is still Open, or Approved but not submitted, is not in the ledger yet. Earned
leave grows by a scheduled allocation each month or quarter.

The official figures come from HRMS's own get_leave_details, so the answer matches the Leave Application
form and the Employee Leave Balance report.
"""

import frappe
from frappe import _
from frappe.utils import flt, getdate, today

from frappe_mcp.guards import ToolError, check_doctype
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.valuation_tools import _q
from frappe_mcp.write_tools import READ_ANNOTATIONS

MAX_TYPES = 10
MAX_ROWS = 200
MAX_SHOWN = 10


def _url(path, **query):
	from urllib.parse import urlencode

	query = {k: v for k, v in query.items() if v not in (None, "")}
	return f"{path}?{urlencode(query)}" if query else path


def _employee(employee):
	if not employee:
		found = frappe.db.get_value("Employee", {"user_id": frappe.session.user}, "name")
		if not found:
			raise ToolError(_("Which employee? Give the Employee ID or name."))
		return found
	if frappe.db.exists("Employee", employee):
		return employee
	matches = frappe.get_list(
		"Employee",
		filters={"employee_name": ["like", f"%{employee}%"]},
		fields=["name", "employee_name", "department"],
		limit_page_length=MAX_SHOWN,
	)
	if len(matches) == 1:
		return matches[0].name
	if not matches:
		raise ToolError(_("No employee found for {0}").format(employee))
	raise ToolError(
		_("More than one employee matches {0}: {1}. Which one?").format(
			employee, "; ".join(f"{m.name} {m.employee_name}" for m in matches)
		)
	)


def _official(employee, date):
	"""HRMS's own figures (as the Leave Application form shows them), or None when HRMS cannot compute them."""
	from hrms.hr.doctype.leave_application.leave_application import get_leave_details

	try:
		return get_leave_details(employee=employee, date=date).get("leave_allocation") or {}
	except frappe.PermissionError:
		frappe.clear_last_message()
		raise ToolError(_("No permission to see the leave of {0}").format(employee)) from None
	except Exception:
		frappe.clear_last_message()
		return None


def _ledger_figures(employee, date, leave_type=None):
	"""The same figures added up from the leave ledger, for each leave type allocated on `date`."""
	filters = {"employee": employee, "docstatus": 1, "from_date": ["<=", date], "to_date": [">=", date]}
	if leave_type:
		filters["leave_type"] = leave_type
	figures = {}
	for alloc in frappe.get_list(
		"Leave Allocation",
		filters=filters,
		fields=["leave_type", "from_date", "to_date"],
		order_by="from_date desc",
		limit_page_length=MAX_TYPES,
	):
		if alloc.leave_type in figures:
			continue
		rows = _ledger(employee, alloc.leave_type, alloc.from_date, alloc.to_date)
		total = sum(
			flt(r.leaves) for r in rows if r.transaction_type == "Leave Allocation" and flt(r.leaves) > 0
		)
		taken = -sum(
			flt(r.leaves) for r in rows if r.transaction_type in ("Leave Application", "Leave Encashment")
		)
		expired = -sum(flt(r.leaves) for r in rows if r.is_expired and flt(r.leaves) < 0)
		pending = sum(
			flt(a.total_leave_days)
			for a in _applications(employee, alloc.leave_type, alloc.from_date, alloc.to_date, 0, "Open")
		)
		figures[alloc.leave_type] = {
			"total_leaves": total,
			"leaves_taken": taken,
			"expired_leaves": expired,
			"leaves_pending_approval": pending,
			"remaining_leaves": total - taken - expired,
		}
	return figures


def _allocation(employee, leave_type, date):
	rows = frappe.get_list(
		"Leave Allocation",
		filters={
			"employee": employee,
			"leave_type": leave_type,
			"docstatus": 1,
			"from_date": ["<=", date],
			"to_date": [">=", date],
		},
		fields=[
			"name",
			"from_date",
			"to_date",
			"new_leaves_allocated",
			"carry_forwarded_leaves_count",
			"total_leaves_allocated",
			"leave_policy_assignment",
		],
		order_by="from_date desc",
		limit_page_length=1,
	)
	return rows[0] if rows else None


def _ledger(employee, leave_type, start, end):
	return frappe.get_list(
		"Leave Ledger Entry",
		filters={
			"employee": employee,
			"leave_type": leave_type,
			"docstatus": 1,
			"from_date": ["between", [start, end]],
		},
		fields=[
			"transaction_type",
			"transaction_name",
			"leaves",
			"from_date",
			"to_date",
			"is_carry_forward",
			"is_expired",
		],
		order_by="from_date asc, creation asc",
		limit_page_length=MAX_ROWS,
	)


def _applications(employee, leave_type, start, end, docstatus, status=None):
	filters = {
		"employee": employee,
		"leave_type": leave_type,
		"docstatus": docstatus,
		"from_date": ["<=", end],
		"to_date": [">=", start],
	}
	if status:
		filters["status"] = status
	return frappe.get_list(
		"Leave Application",
		filters=filters,
		fields=["name", "from_date", "to_date", "total_leave_days", "status"],
		order_by="from_date asc",
		limit_page_length=MAX_SHOWN,
	)


def _no_allocation(employee, leave_type, date):
	causes = []
	drafts = frappe.get_list(
		"Leave Allocation",
		filters={
			"employee": employee,
			"leave_type": leave_type,
			"docstatus": 0,
			"from_date": ["<=", date],
			"to_date": [">=", date],
		},
		fields=["name", "from_date", "to_date", "new_leaves_allocated"],
		limit_page_length=MAX_SHOWN,
	)
	if drafts:
		causes.append(
			{
				"cause": "allocation_not_submitted",
				"detail": _("The leave allocation for this period is still a draft: {0}. Submit it.").format(
					", ".join(f"{d.name} ({_q(d.new_leaves_allocated)})" for d in drafts)
				),
				"vouchers": [d.name for d in drafts],
			}
		)
	last = frappe.get_list(
		"Leave Allocation",
		filters={"employee": employee, "leave_type": leave_type, "docstatus": 1},
		fields=["name", "from_date", "to_date", "total_leaves_allocated"],
		order_by="`to_date` desc",
		limit_page_length=1,
	)
	causes.append(
		{
			"cause": "no_allocation",
			"detail": (
				_("No submitted {0} allocation covers {1}; the last one ran {2} to {3} ({4}).").format(
					leave_type, date, last[0].from_date, last[0].to_date, last[0].name
				)
				if last
				else _("{0} was never allocated to this employee.").format(leave_type)
			)
			+ " "
			+ _(
				"Without an allocation the balance is 0: allocate it (Leave Allocation or a Leave Policy Assignment)."
			),
		}
	)
	return causes


def _explain_type(employee, leave_type, date, official, lt):
	steps, causes, movements = [], [], []
	if lt.get("is_lwp"):
		causes.append(
			{
				"cause": "leave_without_pay",
				"detail": _(
					"{0} is Leave Without Pay: it has no balance and is deducted from salary."
				).format(leave_type),
			}
		)
		return {"leave_type": leave_type, "balance": 0, "steps": steps, "causes": causes, "movements": []}
	if not official:
		causes.extend(_no_allocation(employee, leave_type, date))
		return {"leave_type": leave_type, "balance": 0, "steps": steps, "causes": causes, "movements": []}

	alloc = _allocation(employee, leave_type, date)
	start = alloc.from_date if alloc else date
	end = alloc.to_date if alloc else date
	if alloc:
		steps.append(
			_("Allocation {0} for {1} to {2}: {3} new + {4} carried forward = {5}.").format(
				alloc.name,
				alloc.from_date,
				alloc.to_date,
				_q(alloc.new_leaves_allocated),
				_q(alloc.carry_forwarded_leaves_count),
				_q(alloc.total_leaves_allocated),
			)
		)
	running = 0.0
	for r in _ledger(employee, leave_type, start, end):
		running += flt(r.leaves)
		movements.append(
			{
				"date": str(r.from_date),
				"to_date": str(r.to_date),
				"transaction_type": r.transaction_type,
				"transaction_name": r.transaction_name,
				"leaves": flt(r.leaves),
				"carry_forward": bool(r.is_carry_forward),
				"expired": bool(r.is_expired),
				"balance_after": round(running, 3),
			}
		)
		if r.transaction_type != "Leave Allocation" or flt(r.leaves) < 0:
			steps.append(
				_("{0} {1} ({2} to {3}): {4}, balance {5}.").format(
					r.transaction_type,
					r.transaction_name,
					r.from_date,
					r.to_date,
					("+" if flt(r.leaves) > 0 else "") + _q(r.leaves),
					_q(running),
				)
			)

	balance = flt(official.get("remaining_leaves"))
	steps.append(
		_("Balance: {0} allocated - {1} taken - {2} expired = {3}.").format(
			_q(official.get("total_leaves")),
			_q(official.get("leaves_taken")),
			_q(official.get("expired_leaves")),
			_q(balance),
		)
	)

	later = [
		m
		for m in movements
		if m["transaction_type"] == "Leave Application" and getdate(m["date"]) > getdate(date)
	]
	if later:
		causes.append(
			{
				"cause": "future_leave_counted",
				"detail": _(
					"Leave booked later in this period already counts against the balance: {0}."
				).format(
					", ".join(f"{m['transaction_name']} ({m['date']}, {_q(-m['leaves'])})" for m in later)
				),
			}
		)
	pending = _applications(employee, leave_type, start, end, 0, "Open")
	if pending:
		days = sum(flt(p.total_leave_days) for p in pending)
		causes.append(
			{
				"cause": "pending_approval",
				"detail": _(
					"{0} day(s) are waiting for approval and are not deducted yet: {1}. Once approved and submitted "
					"the balance becomes {2}."
				).format(
					_q(days),
					", ".join(f"{p.name} ({p.from_date} to {p.to_date})" for p in pending),
					_q(balance - days),
				),
				"vouchers": [p.name for p in pending],
			}
		)
	approved = _applications(employee, leave_type, start, end, 0, "Approved")
	if approved:
		causes.append(
			{
				"cause": "approved_not_submitted",
				"detail": _(
					"Approved but not submitted, so not deducted: {0}. Submit them to update the balance."
				).format(
					", ".join(
						f"{p.name} ({p.from_date} to {p.to_date}, {_q(p.total_leave_days)})" for p in approved
					)
				),
				"vouchers": [p.name for p in approved],
			}
		)
	if flt(official.get("expired_leaves")) > 0:
		causes.append(
			{
				"cause": "carry_forward_expired",
				"detail": _(
					"{0} carried-forward day(s) expired (Leave Type: expire carry forwarded leaves after {1} days)."
				).format(
					_q(official.get("expired_leaves")),
					lt.get("expire_carry_forwarded_leaves_after_days") or "-",
				),
			}
		)
	if lt.get("is_earned_leave"):
		accruals = [
			m for m in movements if m["transaction_type"] == "Leave Allocation" and not m["carry_forward"]
		]
		causes.append(
			{
				"cause": "earned_leave",
				"detail": _(
					"{0} is earned leave: it is added {1} by a scheduled allocation (on the {2} day), not all at the "
					"start. Earned so far in this period: {3}."
				).format(
					leave_type,
					(lt.get("earned_leave_frequency") or "").lower() or _("periodically"),
					(lt.get("allocate_on_day") or "").lower() or "-",
					_q(alloc.new_leaves_allocated if alloc else sum(m["leaves"] for m in accruals)),
				),
			}
		)
	if balance < 0 and lt.get("allow_negative"):
		causes.append(
			{
				"cause": "negative_allowed",
				"detail": _("{0} allows a negative balance, so more leave than allocated was taken.").format(
					leave_type
				),
			}
		)

	return {
		"leave_type": leave_type,
		"period": {"from": str(start), "to": str(end)},
		"allocated": flt(official.get("total_leaves")),
		"taken": flt(official.get("leaves_taken")),
		"expired": flt(official.get("expired_leaves")),
		"pending_approval": flt(official.get("leaves_pending_approval")),
		"balance": balance,
		"movements": movements,
		"steps": steps,
		"causes": causes,
		"leave_type_settings": {
			k: lt.get(k)
			for k in (
				"is_earned_leave",
				"earned_leave_frequency",
				"is_carry_forward",
				"max_leaves_allowed",
				"expire_carry_forwarded_leaves_after_days",
				"allow_negative",
				"include_holiday",
				"is_lwp",
			)
		},
	}


def explain_leave_balance(*, employee=None, leave_type=None, date=None):
	check_doctype("Leave Ledger Entry")
	emp = _employee(employee)
	if not frappe.has_permission("Employee", "read", emp):
		raise ToolError(_("No permission to read Employee {0}").format(emp))
	date = getdate(date or today())
	if leave_type and not frappe.db.exists("Leave Type", leave_type):
		raise ToolError(_("Leave Type {0} not found").format(leave_type))
	official, source = _official(emp, date), "hrms"
	if official is None:
		official, source = _ledger_figures(emp, date), "leave_ledger"
	types = [leave_type] if leave_type else list(official)[:MAX_TYPES]
	if not types:
		raise ToolError(
			_(
				"{0} has no submitted leave allocation covering {1}: the balance of every leave type is 0."
			).format(emp, date)
		)
	emp_row = frappe.db.get_value("Employee", emp, ["employee_name", "company"], as_dict=True)
	settings_fields = [
		"is_lwp",
		"is_earned_leave",
		"earned_leave_frequency",
		"allocate_on_day",
		"is_carry_forward",
		"max_leaves_allowed",
		"expire_carry_forwarded_leaves_after_days",
		"allow_negative",
		"include_holiday",
	]
	result = []
	for lt_name in types:
		lt = frappe.db.get_value("Leave Type", lt_name, settings_fields, as_dict=True) or {}
		result.append(_explain_type(emp, lt_name, date, official.get(lt_name), lt))

	return jsonable(
		{
			"employee": emp,
			"employee_name": emp_row.employee_name if emp_row else None,
			"date": str(date),
			"computed_by": source,
			"leave_types": result,
			"check_in_erpnext": {
				"employee_leave_balance": _url(
					"/app/query-report/Employee Leave Balance",
					company=emp_row.company if emp_row else None,
					employee=emp,
					from_date=result[0].get("period", {}).get("from") if result else None,
					to_date=result[0].get("period", {}).get("to") if result else None,
				),
				"leave_ledger": _url("/app/leave-ledger-entry", employee=emp, leave_type=leave_type),
			},
			"rule": _(
				"A leave balance is the allocation of the period (new + carried forward) minus the submitted leave "
				"applications of the whole period (also the ones after today), encashments and expired carried-"
				"forward days. Open applications, and approved ones not yet submitted, are not deducted. Holidays "
				"inside a leave count only when the Leave Type includes holidays."
			),
		}
	)


LEAVE_TOOLS = {
	"explain_leave_balance": {
		"func": explain_leave_balance,
		"requires": ["Leave Ledger Entry"],
		"annotations": READ_ANNOTATIONS,
		"title": "Explain Leave Balance",
		"description": (
			'Why an employee\'s leave balance is what it is ("why is my leave balance 4?", "where did my leave go?", '
			'"why can\'t I apply for leave?", "why is earned leave only 1.5?"), traced in the leave ledger: the '
			"allocation (new + carried forward), every leave application, encashment and expiry with the running "
			"balance, and the balance as HRMS computes it; then the causes: leave booked later in the period, "
			"applications waiting for approval or approved but not submitted, expired carry-forward, earned leave "
			"that accrues monthly, no allocation (or a draft one), leave without pay. Without employee, the session "
			"user's own employee. Answer with the steps in the user's language, the causes and the check_in_erpnext "
			"link."
		),
		"inputSchema": schema(
			{
				"employee": {"type": "string", "description": "Employee ID or name; default the user's own"},
				"leave_type": {
					"type": "string",
					"description": "e.g. Casual Leave; default every type allocated",
				},
				"date": {"type": "string", "description": "YYYY-MM-DD, default today"},
			}
		),
	},
}
