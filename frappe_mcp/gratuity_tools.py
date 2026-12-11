"""Why a gratuity (end-of-service benefit) amount is what it is, calculated the way HRMS calculates it.

explain_gratuity: "why is my gratuity this much?", "why no gratuity?", "EOSB calculation?". HRMS takes the
Gratuity Rule: years of service = (relieving date - joining date - leave without pay or absent days) / working
days per year (rounded, or exact), at least the rule's minimum years; the applicable earnings = the full
amounts of the rule's salary components on the employee's last submitted Salary Slip; then the slabs: with
"Current Slab" the slab the years fall in x all years; with "Sum of all previous slabs" each slab's years at its
own fraction. The rule is the site's own: it is not the law of any country, so a Gulf site's rule may differ
from the labour law and this tool says what the rule does, not what the law says.

It reads salary data, so it needs payroll access like Salary Slip itself.
"""

import frappe
from frappe import _
from frappe.utils import date_diff, flt, getdate, today

from frappe_mcp.guards import ToolError, check_doctype
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.valuation_tools import _n, _q
from frappe_mcp.write_tools import READ_ANNOTATIONS


def _rule_for(employee, gratuity_rule):
	if gratuity_rule:
		if not frappe.db.exists("Gratuity Rule", gratuity_rule):
			raise ToolError(_("Gratuity Rule {0} not found").format(gratuity_rule))
		return gratuity_rule
	used = frappe.get_all(
		"Gratuity", filters={"employee": employee, "docstatus": ["<", 2]}, pluck="gratuity_rule", limit=1
	)
	if used:
		return used[0]
	rules = frappe.get_all("Gratuity Rule", filters={"disable": 0}, pluck="name")
	if len(rules) == 1:
		return rules[0]
	if not rules:
		raise ToolError(_("No Gratuity Rule is set up on this site"))
	raise ToolError(_("Which Gratuity Rule? This site has: {0}").format(", ".join(rules)))


def _non_working_days(employee, relieving, payroll_based_on):
	filters = {"docstatus": 1, "employee": employee, "attendance_date": ["<=", relieving]}
	if payroll_based_on == "Attendance":
		filters["status"] = "Absent"
	else:
		lwp = frappe.get_all("Leave Type", filters={"is_lwp": 1}, pluck="name")
		if not lwp:
			return 0
		filters.update({"status": "On Leave", "leave_type": ["in", lwp]})
	return frappe.db.count("Attendance", filters)


def _slab_amounts(slabs, method, years, base):
	"""[(slab, years counted, amount)] as HRMS adds them up."""
	out, left = [], years
	for s in slabs:
		frm, to, fraction = flt(s.from_year), flt(s.to_year), flt(s.fraction_of_applicable_earnings)
		within = frm <= years and (years <= to or to == 0)
		if method == "Current Slab":
			if within and fraction:
				out.append((s, years, base * years * fraction))
				break
		else:
			if to == 0 and frm == 0:
				out.append((s, left, left * base * fraction))
				break
			if frm < years and to < years and to != 0:
				out.append((s, to - frm, (to - frm) * base * fraction))
				left -= to - frm
			elif within:
				out.append((s, left, left * base * fraction))
				break
	return out


def explain_gratuity(*, gratuity=None, employee=None, gratuity_rule=None, relieving_date=None):
	check_doctype("Gratuity Rule")
	check_doctype("Salary Slip")
	doc = None
	if gratuity:
		check_doctype("Gratuity")
		if not frappe.db.exists("Gratuity", gratuity):
			raise ToolError(_("Gratuity {0} not found").format(gratuity))
		if not frappe.has_permission("Gratuity", "read", gratuity):
			raise ToolError(_("No permission to read Gratuity {0}").format(gratuity))
		doc = frappe.get_doc("Gratuity", gratuity)
		employee, gratuity_rule = doc.employee, doc.gratuity_rule
	if not employee:
		employee = frappe.db.get_value("Employee", {"user_id": frappe.session.user}, "name")
		if not employee:
			raise ToolError(_("Which employee or Gratuity?"))
	if not frappe.db.exists("Employee", employee) or not frappe.has_permission("Employee", "read", employee):
		raise ToolError(_("Employee {0} not found").format(employee))
	rule_name = _rule_for(employee, gratuity_rule)
	rule = frappe.get_doc("Gratuity Rule", rule_name)
	emp = frappe.db.get_value(
		"Employee", employee, ["employee_name", "date_of_joining", "relieving_date", "company"], as_dict=True
	)
	steps, causes = [], []
	relieving = getdate(relieving_date or emp.relieving_date or today())
	if not emp.relieving_date and not relieving_date:
		causes.append(
			{
				"cause": "not_relieved",
				"detail": _(
					"The employee has no relieving date: HRMS will not calculate a gratuity until it is set. These "
					"figures assume they leave on {0}."
				).format(relieving),
			}
		)

	payroll_based_on = frappe.db.get_single_value("Payroll Settings", "payroll_based_on") or "Leave"
	total_days = date_diff(relieving, emp.date_of_joining)
	off = _non_working_days(employee, relieving, payroll_based_on)
	days = total_days - off
	per_year = flt(rule.total_working_days_per_year) or 1
	method = rule.work_experience_calculation_function
	exact = days / per_year
	if method == "Manual" and doc:
		years = flt(doc.current_work_experience)
	elif method == "Round off Work Experience":
		years = round(exact)
	else:
		years = flt(exact, 2)
	steps.append(
		_("Service {0} to {1}: {2} days{3} = {4} days / {5} days a year = {6} years{7}.").format(
			emp.date_of_joining,
			relieving,
			total_days,
			_(" - {0} {1}").format(
				off, _("absent days") if payroll_based_on == "Attendance" else _("leave without pay days")
			)
			if off
			else "",
			days,
			_q(per_year),
			_q(round(exact, 2)),
			_(", rounded to {0}").format(_q(years))
			if method == "Round off Work Experience"
			else (_(", entered by hand: {0}").format(_q(years)) if method == "Manual" and doc else ""),
		)
	)
	if off:
		causes.append(
			{
				"cause": "unpaid_days_excluded",
				"detail": _(
					"{0} {1} are taken out of the service (Payroll Settings: payroll based on {2})."
				).format(
					off,
					_("absent days") if payroll_based_on == "Attendance" else _("leave without pay days"),
					payroll_based_on,
				),
			}
		)
	if years < flt(rule.minimum_year_for_gratuity):
		causes.append(
			{
				"cause": "below_minimum_years",
				"detail": _("{0} years is below the rule's minimum of {1} years: no gratuity.").format(
					_q(years), _q(rule.minimum_year_for_gratuity)
				),
			}
		)

	components = [r.salary_component for r in rule.applicable_earnings_component]
	slip_name = frappe.db.get_value(
		"Salary Slip", {"employee": employee, "docstatus": 1}, "name", order_by="start_date desc"
	)
	# the earnings come from this slip: the user must be allowed to read it, as in the desk
	if slip_name and not frappe.has_permission("Salary Slip", "read", slip_name):
		raise ToolError(_("No permission to read the Salary Slip the gratuity is based on"))
	base, used = 0.0, []
	if not components:
		causes.append(
			{
				"cause": "no_components",
				"detail": _("Gratuity Rule {0} lists no salary components.").format(rule_name),
			}
		)
	elif not slip_name:
		causes.append(
			{
				"cause": "no_salary_slip",
				"detail": _(
					"There is no submitted Salary Slip for {0}: the applicable earnings are taken from it."
				).format(employee),
			}
		)
	else:
		slip = frappe.get_doc("Salary Slip", slip_name)
		for r in slip.earnings:
			if r.salary_component in components:
				base += flt(r.default_amount)
				used.append({"component": r.salary_component, "amount": flt(r.default_amount)})
		missing = sorted(set(components) - {u["component"] for u in used})
		steps.append(
			_(
				"Applicable earnings from the last Salary Slip {0} ({1} to {2}), full amounts: {3} = {4}."
			).format(
				slip_name,
				slip.start_date,
				slip.end_date,
				" + ".join(f"{u['component']} {_n(u['amount'])}" for u in used) or "-",
				_n(base),
			)
		)
		if missing:
			causes.append(
				{
					"cause": "component_not_on_slip",
					"detail": _(
						"The rule counts {0}, which is not on the last Salary Slip, so it adds nothing."
					).format(", ".join(missing)),
				}
			)

	slabs = list(rule.gratuity_rule_slabs)
	eligible = base > 0 and years >= flt(rule.minimum_year_for_gratuity)
	parts = _slab_amounts(slabs, rule.calculate_gratuity_amount_based_on, years, base) if eligible else []
	amount = round(sum(p[2] for p in parts), 2)
	for s, counted, value in parts:
		steps.append(
			_("Slab {0}-{1} years at {2}: {3} x {4} years x {2} = {5}.").format(
				_q(s.from_year),
				_q(s.to_year) if flt(s.to_year) else _("any"),
				_q(s.fraction_of_applicable_earnings),
				_n(base),
				_q(counted),
				_n(value),
			)
		)
	if eligible and not parts:
		causes.append(
			{
				"cause": "no_slab",
				"detail": _("No slab of Gratuity Rule {0} with a fraction above 0 covers {1} years.").format(
					rule_name, _q(years)
				),
			}
		)
	steps.append(_("Gratuity ({0}): {1}.").format(rule.calculate_gratuity_amount_based_on, _n(amount)))
	if rule.calculate_gratuity_amount_based_on == "Current Slab" and parts and len(slabs) > 1:
		causes.append(
			{
				"cause": "current_slab",
				"detail": _(
					'"Current Slab": the fraction of the slab the years fall in applies to all the years, not slab by '
					"slab."
				),
			}
		)

	stored = None
	if doc:
		stored = flt(doc.amount)
		if abs(stored - amount) > 0.5:
			causes.append(
				{
					"cause": "stored_amount_differs",
					"detail": _(
						"Gratuity {0} shows {1}, the rule gives {2} today: the last salary slip, attendance or the "
						"rule changed after it was saved. Save the draft again to recalculate, or amend it."
					).format(doc.name, _n(stored), _n(amount)),
				}
			)
		if flt(doc.paid_amount):
			steps.append(_("Paid so far {0}, status {1}.").format(_n(doc.paid_amount), doc.status))

	return jsonable(
		{
			"employee": employee,
			"employee_name": emp.employee_name,
			"gratuity": doc.name if doc else None,
			"gratuity_rule": rule_name,
			"relieving_date": str(relieving),
			"service_days": days,
			"years": years,
			"applicable_earnings": base,
			"components": used,
			"slabs": [
				{
					"from_year": flt(s.from_year),
					"to_year": flt(s.to_year),
					"fraction": flt(s.fraction_of_applicable_earnings),
					"years": counted,
					"amount": round(value, 2),
				}
				for s, counted, value in parts
			],
			"amount": amount,
			"stored_amount": stored,
			"steps": steps,
			"causes": causes,
			"check_in_erpnext": {
				"gratuity_rule": f"/app/gratuity-rule/{rule_name}",
				"gratuity": f"/app/gratuity/{doc.name}" if doc else None,
				"salary_slip": f"/app/salary-slip/{slip_name}" if slip_name else None,
			},
			"rule": _(
				"Gratuity follows the site's Gratuity Rule: years of service from joining to relieving, less unpaid "
				"days, over the working days a year; the full amounts of the rule's components on the last salary "
				"slip; times the slab fraction (the current slab for all years, or each slab for its years). It is "
				"the site's rule, not a statement of labour law."
			),
		}
	)


GRATUITY_TOOLS = {
	"explain_gratuity": {
		"func": explain_gratuity,
		"requires": ["Gratuity Rule"],
		"annotations": READ_ANNOTATIONS,
		"title": "Explain Gratuity",
		"description": (
			'Why a gratuity / end-of-service benefit (EOSB) is this amount, or none ("why is my gratuity this '
			'much?", "why no gratuity?"), calculated as HRMS does with the site\'s Gratuity Rule: years of service '
			"(joining to relieving, less leave without pay or absent days, over working days a year, rounded or "
			"exact), the rule's components from the last Salary Slip, each slab's fraction and amount; then the "
			"causes: not relieved yet (figures for a date), below the minimum years, unpaid days taken out, a "
			'component missing from the slip, no slab, "current slab" applied to all years, a saved amount that '
			"no longer matches. For a Gratuity, or an employee (default the user's own) with an optional rule and "
			"relieving date. Answer with the steps in the user's language, the causes and the check_in_erpnext "
			"link; it is the site's rule, not the law."
		),
		"inputSchema": schema(
			{
				"gratuity": {"type": "string", "description": "A Gratuity ID"},
				"employee": {"type": "string", "description": "Employee ID; default the user's own"},
				"gratuity_rule": {
					"type": "string",
					"description": "Default the rule already used, or the only one",
				},
				"relieving_date": {
					"type": "string",
					"description": "YYYY-MM-DD to estimate before the employee leaves",
				},
			}
		),
	},
}
