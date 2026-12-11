"""Why an employee's attendance on a day is what it is (absent, half day, late, not marked), traced through the
check-ins and the shift (HRMS).

explain_attendance: "I checked in, why am I absent?", "why half day?", "why late?", "why is attendance not
marked yet?". Auto attendance runs per Shift Type: it takes the day's check-ins of employees on that shift
(not skipped, not off-shift, not already linked), only after the shift's actual end is before the shift's
"Last Sync of Checkin" and on or after "Process Attendance After", works out the working hours (first in to
last out, or every in/out pair) and marks Absent below the absent threshold, Half Day below the half-day
threshold, else Present, with late entry / early exit past the grace periods. Days with no check-ins are
marked Absent, except holidays (unless the shift marks holidays) and approved leave.
"""

import datetime

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, get_datetime, getdate, today

from frappe_mcp.guards import ToolError, check_doctype
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import READ_ANNOTATIONS

MAX_SHOWN = 20


def _employee(employee):
	if not employee:
		found = frappe.db.get_value("Employee", {"user_id": frappe.session.user}, "name")
		if not found:
			raise ToolError(_("Which employee? Give the Employee ID or name."))
		return found
	if frappe.db.exists("Employee", employee):
		return employee
	matches = frappe.get_list(
		"Employee", filters={"employee_name": ["like", f"%{employee}%"]}, pluck="name", limit_page_length=5
	)
	if len(matches) == 1:
		return matches[0]
	raise ToolError(
		_("No employee found for {0}").format(employee)
		if not matches
		else _("More than one employee matches {0}: {1}. Which one?").format(employee, ", ".join(matches))
	)


def _shift(employee, date):
	from hrms.hr.doctype.shift_assignment.shift_assignment import get_employee_shift

	try:
		details = get_employee_shift(
			employee, datetime.datetime.combine(date, datetime.time(12)), consider_default_shift=True
		)
	except Exception:
		frappe.clear_last_message()
		details = {}
	return details or {}


def _holiday(employee, shift_type, date):
	holiday_list = shift_type.get("holiday_list") if shift_type else None
	if not holiday_list:
		try:
			from erpnext.setup.doctype.employee.employee import get_holiday_list_for_employee

			holiday_list = get_holiday_list_for_employee(employee, False)
		except Exception:
			frappe.clear_last_message()
			holiday_list = None
	if not holiday_list:
		return None, None
	row = frappe.db.get_value(
		"Holiday", {"parent": holiday_list, "holiday_date": date}, ["description", "weekly_off"], as_dict=True
	)
	return holiday_list, row


def _hours(value):
	value = flt(value)
	whole = int(value)
	return f"{whole}:{round((value - whole) * 60):02d}"


def explain_attendance(*, employee=None, date=None):
	check_doctype("Attendance")
	emp = _employee(employee)
	if not frappe.has_permission("Employee", "read", emp):
		raise ToolError(_("No permission to read Employee {0}").format(emp))
	date = getdate(date or today())

	attendance = frappe.get_list(
		"Attendance",
		filters={"employee": emp, "attendance_date": date, "docstatus": ["<", 2]},
		fields=[
			"name",
			"status",
			"docstatus",
			"working_hours",
			"in_time",
			"out_time",
			"late_entry",
			"early_exit",
			"shift",
			"leave_type",
			"leave_application",
			"attendance_request",
			"modified_by",
			"owner",
		],
		limit_page_length=5,
	)
	att = attendance[0] if attendance else None

	details = _shift(emp, date)
	shift_type = None
	if details.get("shift_type"):
		st = details["shift_type"]
		shift_type = frappe.get_cached_doc("Shift Type", st.name if hasattr(st, "name") else st)
	elif att and att.shift:
		shift_type = frappe.get_cached_doc("Shift Type", att.shift)

	window_start = details.get("actual_start") or get_datetime(date)
	window_end = details.get("actual_end") or get_datetime(add_days(date, 1))
	checkins, elsewhere = [], []
	if frappe.db.exists("DocType", "Employee Checkin"):
		checkins = frappe.get_list(
			"Employee Checkin",
			filters={
				"employee": emp,
				"time": ["between", [get_datetime(add_days(date, -1)), get_datetime(add_days(date, 2))]],
			},
			fields=[
				"name",
				"time",
				"log_type",
				"shift",
				"skip_auto_attendance",
				"attendance",
				"offshift",
				"shift_actual_start",
				"shift_actual_end",
				"device_id",
			],
			order_by="time asc",
			limit_page_length=50,
		)
		in_window = [
			c
			for c in checkins
			if (c.shift_actual_start and getdate(c.shift_actual_start) == date)
			or (window_start <= get_datetime(c.time) <= window_end)
		]
		elsewhere = [c for c in checkins if c not in in_window and getdate(c.time) == date]
		checkins = in_window

	holiday_list, holiday = _holiday(emp, shift_type, date)
	leave = (
		frappe.get_list(
			"Leave Application",
			filters={
				"employee": emp,
				"from_date": ["<=", date],
				"to_date": [">=", date],
				"docstatus": ["<", 2],
			},
			fields=["name", "status", "docstatus", "leave_type", "half_day", "half_day_date"],
			limit_page_length=5,
		)
		if frappe.db.exists("DocType", "Leave Application")
		else []
	)

	steps, causes = [], []
	if att:
		steps.append(
			_("Attendance {0} on {1}: {2}{3}, working hours {4}{5}{6}.").format(
				att.name,
				date,
				att.status,
				_(" (draft)") if att.docstatus == 0 else "",
				_hours(att.working_hours),
				_(", late entry") if att.late_entry else "",
				_(", early exit") if att.early_exit else "",
			)
		)
	else:
		steps.append(_("No attendance is marked for {0} on {1}.").format(emp, date))
	if shift_type:
		steps.append(
			_(
				"Shift {0}: {1} to {2}; check-ins counted from {3} before the start to {4} after the end; auto "
				"attendance {5}; absent below {6} h, half day below {7} h."
			).format(
				shift_type.name,
				shift_type.start_time,
				shift_type.end_time,
				_("{0} min").format(cint(shift_type.begin_check_in_before_shift_start_time)),
				_("{0} min").format(cint(shift_type.allow_check_out_after_shift_end_time)),
				_("on") if shift_type.enable_auto_attendance else _("off"),
				flt(shift_type.working_hours_threshold_for_absent) or "-",
				flt(shift_type.working_hours_threshold_for_half_day) or "-",
			)
		)
	if checkins:
		steps.append(
			_("Check-ins: {0}.").format(
				"; ".join(
					f"{get_datetime(c.time).strftime('%H:%M')} {c.log_type or '-'}"
					+ (_(" (shift {0})").format(c.shift) if c.shift else _(" (no shift)"))
					for c in checkins[:MAX_SHOWN]
				)
			)
		)
	else:
		steps.append(_("No check-ins for this shift / day."))

	if holiday:
		causes.append(
			{
				"cause": "holiday",
				"detail": _("{0} is a holiday in {1} ({2}): auto attendance {3}.").format(
					date,
					holiday_list,
					holiday.description or (_("weekly off") if holiday.weekly_off else _("holiday")),
					_("still marks it (Mark Auto Attendance on Holidays)")
					if shift_type and shift_type.mark_auto_attendance_on_holidays
					else _("skips it, so no attendance is expected"),
				),
			}
		)
	for la in leave:
		approved = la.status == "Approved" and la.docstatus == 1
		causes.append(
			{
				"cause": "on_leave" if approved else "leave_not_approved",
				"detail": (
					_("Approved leave {0} ({1}) covers the day: attendance is On Leave{2}.").format(
						la.name, la.leave_type, _(" for half a day") if la.half_day else ""
					)
					if approved
					else _(
						"Leave {0} ({1}) is {2}{3}: until it is approved and submitted the day counts as absent."
					).format(
						la.name, la.leave_type, la.status, _(", not submitted") if la.docstatus == 0 else ""
					)
				),
			}
		)

	if not shift_type:
		causes.append(
			{
				"cause": "no_shift",
				"detail": _(
					"The employee has no Shift Assignment on {0} and no default shift: check-ins are not linked to a "
					"shift and auto attendance does not mark this day. Assign a shift (Shift Assignment or the "
					"Employee's Default Shift)."
				).format(date),
			}
		)
	else:
		if not shift_type.enable_auto_attendance:
			causes.append(
				{
					"cause": "auto_attendance_off",
					"detail": _(
						"Auto attendance is off on Shift Type {0}: attendance is marked by hand."
					).format(shift_type.name),
				}
			)
		if (
			not att
			and shift_type.process_attendance_after
			and getdate(shift_type.process_attendance_after) > date
		):
			causes.append(
				{
					"cause": "before_process_after",
					"detail": _("Shift Type {0} processes attendance only after {1}.").format(
						shift_type.name, shift_type.process_attendance_after
					),
				}
			)
		shift_end = details.get("actual_end")
		if (
			shift_type.enable_auto_attendance
			and not att
			and shift_end
			and (
				not shift_type.last_sync_of_checkin
				or get_datetime(shift_type.last_sync_of_checkin) <= shift_end
			)
		):
			causes.append(
				{
					"cause": "not_processed_yet",
					"detail": _(
						"The shift ends (with the check-out allowance) at {0}, but Last Sync of Checkin on Shift Type "
						"{1} is {2}: the day is processed only when the last sync is after the shift's end. The sync "
						"time is set by the attendance device integration (or Auto Update Last Sync)."
					).format(shift_end, shift_type.name, shift_type.last_sync_of_checkin or _("not set")),
				}
			)

	if elsewhere:
		causes.append(
			{
				"cause": "checkin_in_other_shift_day",
				"detail": _(
					"Check-ins on {0} that belong to another day's shift (this shift runs {1} to {2}): {3}."
				).format(
					date,
					details.get("actual_start") or "-",
					details.get("actual_end") or "-",
					", ".join(
						f"{get_datetime(c.time).strftime('%H:%M')} {c.log_type or ''}".strip()
						for c in elsewhere[:MAX_SHOWN]
					),
				),
			}
		)
	other = [c for c in checkins if shift_type and c.shift and c.shift != shift_type.name]
	unlinked = [c for c in checkins if not c.shift]
	skipped = [c for c in checkins if c.skip_auto_attendance]
	off = [c for c in checkins if c.offshift]
	if unlinked and shift_type:
		causes.append(
			{
				"cause": "checkin_without_shift",
				"detail": _(
					"{0} check-in(s) have no shift ({1}): they were outside the shift window ({2} min before start, "
					"{3} min after end) or made before the shift was assigned, so auto attendance ignores them."
				).format(
					len(unlinked),
					", ".join(get_datetime(c.time).strftime("%H:%M") for c in unlinked[:MAX_SHOWN]),
					cint(shift_type.begin_check_in_before_shift_start_time),
					cint(shift_type.allow_check_out_after_shift_end_time),
				),
			}
		)
	if other:
		causes.append(
			{
				"cause": "checkin_other_shift",
				"detail": _("{0} check-in(s) belong to another shift ({1}).").format(
					len(other), ", ".join(sorted({c.shift for c in other}))
				),
			}
		)
	if skipped:
		causes.append(
			{
				"cause": "skip_auto_attendance",
				"detail": _("{0} check-in(s) are marked Skip Auto Attendance.").format(len(skipped)),
			}
		)
	if off:
		causes.append(
			{"cause": "offshift", "detail": _("{0} check-in(s) are marked off-shift.").format(len(off))}
		)

	valid = [
		c for c in checkins if c not in unlinked and c not in skipped and c not in off and c not in other
	]
	if shift_type and valid:
		from hrms.hr.doctype.employee_checkin.employee_checkin import calculate_working_hours

		hours, in_time, out_time = calculate_working_hours(
			valid, shift_type.determine_check_in_and_check_out, shift_type.working_hours_calculation_based_on
		)
		absent_below = flt(shift_type.working_hours_threshold_for_absent)
		half_below = flt(shift_type.working_hours_threshold_for_half_day)
		expected = "Present"
		if absent_below and hours < absent_below:
			expected = "Absent"
		elif half_below and hours < half_below:
			expected = "Half Day"
		steps.append(
			_("Worked {0} ({1}, {2}) by {3}: {4}.").format(
				_hours(hours),
				in_time.strftime("%H:%M") if in_time else "-",
				out_time.strftime("%H:%M") if out_time else "-",
				shift_type.working_hours_calculation_based_on or "",
				expected,
			)
		)
		if expected != "Present":
			causes.append(
				{
					"cause": "below_threshold",
					"detail": _(
						"Working hours {0} are below the {1} threshold of {2} h on Shift Type {3}. A missing check-out "
						"(only one check-in, or two of the same type) gives 0 hours."
					).format(
						_hours(hours),
						_("absent") if expected == "Absent" else _("half day"),
						absent_below if expected == "Absent" else half_below,
						shift_type.name,
					),
				}
			)
		if len(valid) == 1:
			causes.append(
				{
					"cause": "single_checkin",
					"detail": _("Only one check-in: there is no check-out, so the working hours are 0."),
				}
			)
		start = details.get("start_datetime")
		if (
			shift_type.enable_late_entry_marking
			and in_time
			and start
			and in_time > start + datetime.timedelta(minutes=cint(shift_type.late_entry_grace_period))
		):
			causes.append(
				{
					"cause": "late_entry",
					"detail": _("First check-in {0} is after the shift start {1} plus {2} min grace.").format(
						in_time.strftime("%H:%M"),
						start.strftime("%H:%M"),
						cint(shift_type.late_entry_grace_period),
					),
				}
			)
		end = details.get("end_datetime")
		if (
			shift_type.enable_early_exit_marking
			and out_time
			and end
			and out_time < end - datetime.timedelta(minutes=cint(shift_type.early_exit_grace_period))
		):
			causes.append(
				{
					"cause": "early_exit",
					"detail": _("Last check-out {0} is before the shift end {1} less {2} min grace.").format(
						out_time.strftime("%H:%M"),
						end.strftime("%H:%M"),
						cint(shift_type.early_exit_grace_period),
					),
				}
			)
	elif shift_type and not checkins and not holiday and not any(la.status == "Approved" for la in leave):
		causes.append(
			{
				"cause": "no_checkins",
				"detail": _(
					"No check-in reached the site for this day: auto attendance marks a working day with no check-ins "
					"as Absent. Check the device sync, or make an Attendance Request."
				),
			}
		)
	if att and att.attendance_request:
		causes.append(
			{
				"cause": "attendance_request",
				"detail": _("Marked from Attendance Request {0}.").format(att.attendance_request),
			}
		)
	elif (
		att
		and not any(c.attendance == att.name for c in checkins)
		and att.owner not in ("Administrator", "Guest")
	):
		causes.append(
			{
				"cause": "marked_by_hand",
				"detail": _(
					"Attendance {0} is not linked to any check-in: it was marked by hand (by {1}) or in bulk."
				).format(att.name, att.owner),
			}
		)

	return jsonable(
		{
			"employee": emp,
			"date": str(date),
			"attendance": dict(att) if att else None,
			"shift_type": shift_type.name if shift_type else None,
			"shift": {
				"start": details.get("start_datetime"),
				"end": details.get("end_datetime"),
				"actual_start": details.get("actual_start"),
				"actual_end": details.get("actual_end"),
				"last_sync_of_checkin": shift_type.last_sync_of_checkin if shift_type else None,
			},
			"checkins": [dict(c) for c in checkins[:MAX_SHOWN]],
			"holiday_list": holiday_list,
			"steps": steps,
			"causes": causes,
			"check_in_erpnext": {
				"attendance": f"/app/attendance/{att.name}" if att else f"/app/attendance?employee={emp}",
				"checkins": f"/app/employee-checkin?employee={emp}",
				"shift_type": f"/app/shift-type/{shift_type.name}" if shift_type else None,
			},
			"rule": _(
				"Auto attendance runs per Shift Type after the shift ends and the check-ins are synced: it takes the "
				"check-ins inside the shift window, works out the working hours and marks Absent / Half Day below "
				"the thresholds, else Present, with late entry and early exit past the grace periods. A working day "
				"with no check-ins is marked Absent; holidays are skipped unless the shift marks them; approved leave "
				"is On Leave."
			),
		}
	)


ATTENDANCE_TOOLS = {
	"explain_attendance": {
		"func": explain_attendance,
		"requires": ["Attendance", "Shift Type"],
		"annotations": READ_ANNOTATIONS,
		"title": "Explain Attendance",
		"description": (
			'Why an employee\'s attendance on a day is what it is ("I checked in, why am I absent?", "why half day?", '
			'"why late?", "why is attendance not marked?"): the attendance record, the shift and its rules (window, '
			"thresholds, grace periods, auto attendance, last sync), the day's check-ins and the working hours "
			"they give; then the causes: no shift, check-ins outside the shift or skipped, a single check-in, hours "
			"below the absent / half-day threshold, late entry / early exit, not processed yet (last sync before the "
			"shift end), no check-ins, holiday, leave not approved, marked by hand. Without employee, the user's own; "
			"without date, today. Answer with the steps in the user's language, the causes and the check_in_erpnext "
			"link."
		),
		"inputSchema": schema(
			{
				"employee": {"type": "string", "description": "Employee ID or name; default the user's own"},
				"date": {"type": "string", "description": "YYYY-MM-DD, default today"},
			}
		),
	},
}
