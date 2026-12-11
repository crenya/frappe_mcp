"""Why a Salary Slip's net pay is what it is, traced through the slip itself (HRMS).

explain_net_pay: "why is my salary less this month?", "why is basic 64,615 and not 70,000?", "why was PF / tax
deducted?". Net pay is gross pay (the earnings) minus the deductions. A component marked "Depends on Payment
Days" is prorated: its full amount x payment days / working days. Payment days are the working days minus leave
without pay and absent days, and are cut by a joining or relieving date inside the period. Additional Salary
adds one-off earnings or deductions (bonus, arrears, recovery); the income tax row is the projected annual tax
spread over the remaining periods. A draft slip is not recalculated when attendance or leave changes later.

Salary Slip is often blocked in MCP Settings: then this tool refuses, like every other tool.
"""

import frappe
from frappe import _
from frappe.utils import flt, getdate, today

from frappe_mcp.guards import ToolError, check_doctype
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.valuation_tools import _n, _q
from frappe_mcp.write_tools import READ_ANNOTATIONS

MAX_SHOWN = 10


def _slip_name(salary_slip, employee, date):
	if salary_slip:
		if not frappe.db.exists("Salary Slip", salary_slip):
			raise ToolError(_("Salary Slip {0} not found").format(salary_slip))
		return salary_slip
	if not employee:
		employee = frappe.db.get_value("Employee", {"user_id": frappe.session.user}, "name")
		if not employee:
			raise ToolError(_("Which employee or Salary Slip?"))
	filters = {"employee": employee, "docstatus": ["<", 2]}
	if date:
		filters.update({"start_date": ["<=", date], "end_date": [">=", date]})
	rows = frappe.get_list(
		"Salary Slip", filters=filters, pluck="name", order_by="start_date desc", limit_page_length=1
	)
	if not rows:
		raise ToolError(
			_("No Salary Slip for {0}{1}").format(employee, _(" covering {0}").format(date) if date else "")
		)
	return rows[0]


def _row(d, ratio, prorate):
	full = flt(d.default_amount)
	amount = flt(d.amount)
	row = {
		"component": d.salary_component,
		"abbr": d.abbr,
		"amount": amount,
		"full_amount": full,
		"depends_on_payment_days": bool(d.depends_on_payment_days),
		"formula": d.formula if d.amount_based_on_formula else None,
		"condition": d.condition or None,
		"additional_salary": d.additional_salary or None,
		"additional_amount": flt(d.additional_amount),
		"in_total": not (d.do_not_include_in_total or d.statistical_component),
		"tax_on_salary": bool(d.variable_based_on_taxable_salary),
	}
	if d.depends_on_payment_days and prorate and full:
		row["how"] = _("{0} x {1} = {2}").format(_n(full), ratio, _n(full * prorate))
	elif d.additional_salary:
		row["how"] = _("Additional Salary {0}").format(d.additional_salary)
	elif d.variable_based_on_taxable_salary:
		row["how"] = _("income tax on the projected annual taxable salary, spread over the remaining periods")
	elif d.amount_based_on_formula and d.formula:
		row["how"] = _("formula {0}").format(d.formula)
	return row


def explain_net_pay(*, salary_slip=None, employee=None, date=None):
	check_doctype("Salary Slip")
	name = _slip_name(salary_slip, employee, getdate(date) if date else None)
	if not frappe.has_permission("Salary Slip", "read", name):
		raise ToolError(_("No permission to read Salary Slip {0}").format(name))
	slip = frappe.get_doc("Salary Slip", name)
	emp = (
		frappe.db.get_value(
			"Employee", slip.employee, ["employee_name", "date_of_joining", "relieving_date"], as_dict=True
		)
		or frappe._dict()
	)
	settings = frappe.get_cached_doc("Payroll Settings")
	currency = slip.currency

	working, payment = flt(slip.total_working_days), flt(slip.payment_days)
	lwp, absent = flt(slip.leave_without_pay), flt(slip.absent_days)
	prorate = payment / working if working else 0
	ratio = f"{_q(payment)} / {_q(working)}"
	start, end = getdate(slip.start_date), getdate(slip.end_date)

	steps = [
		_("Salary Slip {0} for {1} ({2}), {3} to {4}{5}.").format(
			name,
			slip.employee,
			emp.employee_name or slip.employee_name,
			start,
			end,
			_(", draft") if slip.docstatus == 0 else "",
		),
		_("Working days {0} ({1}); leave without pay {2}; absent {3}; payment days {4}.").format(
			_q(working),
			_("holidays counted")
			if settings.get("include_holidays_in_total_working_days")
			else _("holidays not counted"),
			_q(lwp),
			_q(absent),
			_q(payment),
		),
	]
	earnings = [_row(d, ratio, prorate) for d in slip.earnings]
	deductions = [_row(d, ratio, prorate) for d in slip.deductions]
	for kind, rows in ((_("Earning"), earnings), (_("Deduction"), deductions)):
		for r in rows:
			if not r["in_total"]:
				continue
			steps.append(
				f"{kind} {r['component']}: {currency} {_n(r['amount'])}"
				+ (f" ({r['how']})" if r.get("how") else "")
			)
	steps.append(
		_("Gross {0} {1} - deductions {0} {2} = net pay {0} {3}{4}.").format(
			currency,
			_n(slip.gross_pay),
			_n(slip.total_deduction),
			_n(slip.net_pay),
			_(", rounded {0}").format(_n(slip.rounded_total))
			if flt(slip.rounded_total) and abs(flt(slip.rounded_total) - flt(slip.net_pay)) > 0.005
			else "",
		)
	)

	causes = []
	if payment < working:
		parts = []
		if lwp:
			parts.append(_("{0} day(s) of leave without pay").format(_q(lwp)))
		if absent:
			parts.append(
				_("{0} day(s) absent ({1})").format(
					_q(absent),
					_("from attendance")
					if settings.get("payroll_based_on") == "Attendance"
					else _("from leave applications"),
				)
			)
		joined = emp.date_of_joining and start < getdate(emp.date_of_joining) <= end
		left = emp.relieving_date and start <= getdate(emp.relieving_date) < end
		if joined:
			parts.append(_("joined on {0}").format(emp.date_of_joining))
		if left:
			parts.append(_("relieved on {0}").format(emp.relieving_date))
		if flt(slip.unmarked_days):
			parts.append(
				_("{0} unmarked day(s), counted as {1} (Payroll Settings)").format(
					_q(slip.unmarked_days), settings.get("consider_unmarked_attendance_as") or _("Present")
				)
			)
		prorated = [r["component"] for r in earnings if r["depends_on_payment_days"] and r["full_amount"]]
		causes.append(
			{
				"cause": "fewer_payment_days",
				"detail": _(
					"Paid for {0} of {1} days: {2}. Components marked Depends on Payment Days are paid x {3}: {4}."
				).format(
					_q(payment),
					_q(working),
					"; ".join(parts) or _("days outside the employee's dates"),
					ratio,
					", ".join(prorated) or _("none"),
				),
			}
		)
		fixed = [
			r["component"]
			for r in earnings
			if not r["depends_on_payment_days"] and r["in_total"] and r["amount"]
		]
		if fixed:
			causes.append(
				{
					"cause": "not_prorated",
					"detail": _(
						"These earnings are paid in full whatever the payment days, because their Salary Component "
						"is not marked Depends on Payment Days: {0}."
					).format(", ".join(fixed)),
				}
			)
	extra = [r for r in earnings + deductions if r["additional_salary"]]
	if extra:
		causes.append(
			{
				"cause": "additional_salary",
				"detail": _("One-off amounts from Additional Salary: {0}.").format(
					"; ".join(f"{r['component']} {_n(r['amount'])} ({r['additional_salary']})" for r in extra)
				),
			}
		)
	tax = [r for r in deductions if r["tax_on_salary"] and r["amount"]]
	if tax:
		causes.append(
			{
				"cause": "income_tax",
				"detail": _(
					"Income tax {0} this period: the tax on the projected annual taxable salary (Income Tax Slab of "
					"the Salary Structure Assignment) minus the tax deducted so far ({1}), spread over the remaining "
					"periods. The Income Tax Computation report shows the projection."
				).format(_n(sum(r["amount"] for r in tax)), _n(slip.income_tax_deducted_till_date)),
			}
		)
	if slip.docstatus == 0:
		changed = []
		for dt, date_field in (("Attendance", "attendance_date"), ("Leave Application", "from_date")):
			if not frappe.db.exists("DocType", dt):
				continue
			changed += frappe.get_all(
				dt,
				filters={
					"employee": slip.employee,
					date_field: ["between", [start, end]],
					"modified": [">", slip.modified],
				},
				fields=["name"],
				limit=MAX_SHOWN,
			)
		if changed:
			causes.append(
				{
					"cause": "slip_out_of_date",
					"detail": _(
						"Attendance or leave of this period changed after the draft slip was made ({0}): the slip is "
						"not recalculated by itself. Save it again (or recreate it from the Payroll Entry) before "
						"submitting."
					).format(", ".join(c.name for c in changed)),
				}
			)

	return jsonable(
		{
			"salary_slip": name,
			"employee": slip.employee,
			"employee_name": emp.employee_name or slip.employee_name,
			"period": {"from": str(start), "to": str(end)},
			"status": slip.status,
			"currency": currency,
			"working_days": working,
			"payment_days": payment,
			"leave_without_pay": lwp,
			"absent_days": absent,
			"gross_pay": flt(slip.gross_pay),
			"total_deduction": flt(slip.total_deduction),
			"net_pay": flt(slip.net_pay),
			"rounded_total": flt(slip.rounded_total),
			"earnings": earnings,
			"deductions": deductions,
			"steps": steps,
			"causes": causes,
			"check_in_erpnext": {
				"salary_slip": f"/app/salary-slip/{name}",
				"salary_structure": f"/app/salary-structure/{slip.salary_structure}"
				if slip.salary_structure
				else None,
			},
			"rule": _(
				"Net pay = earnings - deductions. A component marked Depends on Payment Days is paid in proportion "
				"to payment days / working days; payment days are working days minus leave without pay and absent "
				"days, from the joining date and up to the relieving date. Additional Salary adds one-off amounts; "
				"income tax spreads the projected annual tax over the remaining periods."
			),
		}
	)


PAYROLL_TOOLS = {
	"explain_net_pay": {
		"func": explain_net_pay,
		"requires": ["Salary Slip"],
		"annotations": READ_ANNOTATIONS,
		"title": "Explain Net Pay",
		"description": (
			'Why a Salary Slip\'s net pay is what it is ("why is my salary less this month?", "why is basic 64,615 '
			'and not 70,000?", "why was tax / PF deducted?"): working days, leave without pay, absent days and '
			"payment days; every earning and deduction with its full amount and how it was paid (prorated by "
			"payment days, formula, Additional Salary, income tax); gross - deductions = net; then the causes: "
			"fewer payment days (and why: leave without pay, absence, joining or relieving date, unmarked days), "
			"components not prorated, one-off additional salary, income tax, a draft slip older than later "
			"attendance or leave. By slip, or by employee (default the user's own) and a date in the period. "
			"Answer with the steps in the user's language, the causes and the check_in_erpnext link."
		),
		"inputSchema": schema(
			{
				"salary_slip": {"type": "string", "description": "The Salary Slip ID"},
				"employee": {"type": "string", "description": "Employee ID; default the user's own"},
				"date": {
					"type": "string",
					"description": "YYYY-MM-DD inside the pay period; default the latest slip",
				},
			}
		),
	},
}
