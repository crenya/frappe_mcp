"""Why the income tax (TDS on salary) on a Salary Slip is this amount, from the breakup HRMS stores on it.

explain_tds: "why is TDS 4,200 this month?", "why did my tax go up?", "why no tax?". HRMS projects the year:
earnings paid so far in the payroll period + this month + this month's structure for the remaining months +
other income, less non-taxable earnings, deductions before tax, exemption declarations and the standard
exemption = the annual taxable amount. The Income Tax Slab (from the Salary Structure Assignment) turns it into
the tax for the year (slab by slab, plus cess / surcharge, nothing up to the tax relief limit). This slip
deducts (tax for the year - tax already deducted this period) / the periods left, so a raise, leave without pay,
a bonus or a late declaration changes every later month.

Salary Slip is blocked by default: this tool needs payroll access like the slip itself.
"""

import frappe
from frappe import _
from frappe.utils import cstr, flt, getdate

from frappe_mcp.guards import ToolError, check_doctype
from frappe_mcp.payroll_tools import _slip_name
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.valuation_tools import _n, _q
from frappe_mcp.write_tools import READ_ANNOTATIONS


def _slab_function():
	try:  # v16
		from hrms.payroll.doctype.income_tax_slab.income_tax_slab import calculate_tax_by_tax_slab
	except ImportError:  # v15
		from hrms.payroll.doctype.salary_slip.salary_slip import calculate_tax_by_tax_slab
	return calculate_tax_by_tax_slab


def _tax_slab(slip):
	row = frappe.get_all(
		"Salary Structure Assignment",
		filters={"employee": slip.employee, "docstatus": 1, "from_date": ["<=", slip.start_date]},
		fields=["name", "income_tax_slab", "from_date"],
		order_by="from_date desc",
		limit=1,
	)
	return (row[0].name, row[0].income_tax_slab) if row else (None, None)


def _payroll_period(slip):
	if not frappe.db.exists("DocType", "Payroll Period"):
		return None
	rows = frappe.get_all(
		"Payroll Period",
		filters={
			"company": slip.company,
			"start_date": ["<=", slip.start_date],
			"end_date": [">=", slip.end_date],
		},
		fields=["name", "start_date", "end_date"],
		limit=1,
	)
	return rows[0] if rows else None


def _slab_lines(slab, annual):
	"""The plain slabs (no condition) as HRMS adds them; conditional slabs are listed, not evaluated."""
	lines, tax, skipped = [], 0.0, []
	for s in slab.slabs:
		if cstr(s.condition).strip():
			skipped.append(s)
			continue
		frm, to, pct = flt(s.from_amount), flt(s.to_amount), flt(s.percent_deduction)
		if annual < frm:
			continue
		top = annual if (not to or annual < to) else to
		part = (top - frm + 1) * pct * 0.01 if pct else 0.0
		tax += part
		lines.append(
			{"from": frm, "to": to or None, "percent": pct, "taxed": top - frm + 1, "tax": round(part, 2)}
		)
	return lines, tax, skipped


def explain_tds(*, salary_slip=None, employee=None, date=None):
	check_doctype("Salary Slip")
	name = _slip_name(salary_slip, employee, getdate(date) if date else None)
	if not frappe.has_permission("Salary Slip", "read", name):
		raise ToolError(_("No permission to read Salary Slip {0}").format(name))
	slip = frappe.get_doc("Salary Slip", name)
	currency = slip.currency
	tax_rows = [d for d in slip.deductions if d.variable_based_on_taxable_salary]
	this_month = round(sum(flt(d.amount) for d in tax_rows), 2) or flt(slip.current_month_income_tax)
	steps, causes = [], []
	period = _payroll_period(slip)
	assignment, slab_name = _tax_slab(slip)

	if not tax_rows:
		causes.append(
			{
				"cause": "no_tax_component",
				"detail": _(
					'The salary structure has no deduction component marked "Variable Based On Taxable Salary": '
					"no income tax is calculated on the slip."
				),
			}
		)
	if not period:
		causes.append(
			{
				"cause": "no_payroll_period",
				"detail": _(
					"No Payroll Period covers {0} to {1}: HRMS cannot project the year, so no tax is calculated."
				).format(slip.start_date, slip.end_date),
			}
		)
	if not slab_name:
		causes.append(
			{
				"cause": "no_tax_slab",
				"detail": _(
					"The Salary Structure Assignment{0} has no Income Tax Slab: no tax is calculated."
				).format(f" {assignment}" if assignment else ""),
			}
		)

	annual = flt(slip.annual_taxable_amount)
	steps.append(
		_("Salary Slip {0}, {1} to {2}{3}.").format(
			name,
			slip.start_date,
			slip.end_date,
			_(" (payroll period {0})").format(period.name) if period else "",
		)
	)
	steps.append(
		_(
			"Projected year: earnings {0} {1} (paid so far, this month and the rest of the period at this month's "
			"structure) + other income {2} = {3}."
		).format(currency, _n(slip.ctc), _n(slip.income_from_other_sources), _n(slip.total_earnings))
	)
	less = [
		(_("non-taxable earnings"), flt(slip.non_taxable_earnings)),
		(_("deductions before tax"), flt(slip.deductions_before_tax_calculation)),
		(_("exemption declarations"), flt(slip.tax_exemption_declaration)),
		(_("standard exemption"), flt(slip.standard_tax_exemption_amount)),
	]
	steps.append(
		_("Less {0} = annual taxable amount {1} {2}.").format(
			", ".join(f"{label} {_n(v)}" for label, v in less if v) or _("nothing"), currency, _n(annual)
		)
	)

	slab_out, year_tax = None, flt(slip.total_income_tax)
	if slab_name:
		slab = frappe.get_doc("Income Tax Slab", slab_name)
		lines, plain_tax, skipped = _slab_lines(slab, annual)
		relief = flt(slab.tax_relief_limit)
		official = None
		try:
			eval_locals = frappe._dict(slip.as_dict())
			official, other = _slab_function()(annual, slab, None, eval_locals)
		except Exception:
			frappe.clear_last_message()
			other = 0.0
		if relief and annual <= relief:
			steps.append(
				_("Income Tax Slab {0}: {1} is within the tax relief limit of {2}, so the tax is 0.").format(
					slab_name, _n(annual), _n(relief)
				)
			)
			causes.append(
				{
					"cause": "within_relief_limit",
					"detail": _(
						"The annual taxable amount {0} is not above the relief limit {1} on {2}: no tax."
					).format(_n(annual), _n(relief), slab_name),
				}
			)
		else:
			for ln in lines:
				steps.append(
					_("{0} to {1} at {2}%: {3}.").format(
						_n(ln["from"]),
						_n(ln["to"]) if ln["to"] else _("above"),
						_q(ln["percent"]),
						_n(ln["tax"]),
					)
				)
			if flt(other):
				steps.append(_("Cess / other charges: {0}.").format(_n(other)))
			if official is not None:
				steps.append(
					_("Tax for the year by Income Tax Slab {0}: {1}.").format(slab_name, _n(official))
				)
				if abs(flt(official) - flt(other) - plain_tax) > 1 and not skipped:
					causes.append(
						{
							"cause": "marginal_relief",
							"detail": _(
								"The slabs alone give {0}, the slab with relief gives {1}: a marginal relief rule "
								"(regional) lowered it."
							).format(_n(plain_tax), _n(flt(official) - flt(other))),
						}
					)
		if skipped:
			causes.append(
				{
					"cause": "conditional_slabs",
					"detail": _(
						"Income Tax Slab {0} has slabs with conditions (for example by age or regime): {1}."
					).format(
						slab_name,
						"; ".join(
							f"{_n(s.from_amount)}+ {_q(s.percent_deduction)}% if {s.condition}"
							for s in skipped[:5]
						),
					),
				}
			)
		slab_out = {
			"name": slab_name,
			"allow_tax_exemption": bool(slab.allow_tax_exemption),
			"tax_relief_limit": relief,
			"slabs": lines,
			"tax_for_year": official,
		}
		if slab.allow_tax_exemption and not flt(slip.tax_exemption_declaration):
			causes.append(
				{
					"cause": "no_exemption_declared",
					"detail": _(
						"The slab allows exemptions but none are declared for this period (Employee Tax Exemption "
						"Declaration): the tax is on the full amount. In the last period undeclared or unproven "
						"exemptions are taxed in full."
					),
				}
			)

	before = round(flt(slip.income_tax_deducted_till_date) - this_month, 2)
	future = flt(slip.future_income_tax_deductions)
	if this_month:
		left = round((year_tax - before) / this_month) if year_tax and this_month else None
		steps.append(
			_(
				"This slip: (tax for the year {0} - deducted earlier this period {1}) / {2} period(s) left = {3}."
			).format(_n(year_tax), _n(before), left if left else "?", _n(this_month))
		)
	else:
		steps.append(_("No income tax on this slip."))
	steps.append(_("Still to deduct after this slip: {0}.").format(_n(future)))

	earlier = []
	if period:
		earlier = frappe.get_all(
			"Salary Slip",
			filters={
				"employee": slip.employee,
				"docstatus": 1,
				"start_date": ["between", [period.start_date, slip.start_date]],
				"name": ["!=", name],
			},
			fields=["name", "start_date", "current_month_income_tax", "annual_taxable_amount"],
			order_by="start_date asc",
		)
	if earlier:
		last = earlier[-1]
		if flt(last.annual_taxable_amount) and abs(flt(last.annual_taxable_amount) - annual) > 1:
			causes.append(
				{
					"cause": "projection_changed",
					"detail": _(
						"The projected annual taxable amount moved from {0} (slip {1}) to {2}: a raise, leave without "
						"pay, a bonus or a new declaration changes the projection, and the tax still due is spread over "
						"the periods left."
					).format(_n(last.annual_taxable_amount), last.name, _n(annual)),
				}
			)
		if this_month and any(not flt(e.current_month_income_tax) for e in earlier):
			causes.append(
				{
					"cause": "catch_up",
					"detail": _(
						"Earlier slips of this period deducted no tax ({0}): the year's tax is now spread over fewer "
						"periods, so each is higher."
					).format(", ".join(e.name for e in earlier if not flt(e.current_month_income_tax))),
				}
			)
	extra = [d for d in slip.earnings if d.additional_salary and flt(d.amount)]
	if extra and this_month:
		causes.append(
			{
				"cause": "additional_earnings",
				"detail": _("One-off earnings this period are taxed too: {0}.").format(
					", ".join(f"{d.salary_component} {_n(d.amount)}" for d in extra)
				),
			}
		)

	return jsonable(
		{
			"salary_slip": name,
			"employee": slip.employee,
			"currency": currency,
			"payroll_period": period.name if period else None,
			"salary_structure_assignment": assignment,
			"income_tax_slab": slab_out,
			"annual_taxable_amount": annual,
			"breakup": {
				"projected_earnings": flt(slip.ctc),
				"other_income": flt(slip.income_from_other_sources),
				"total_earnings": flt(slip.total_earnings),
				"non_taxable_earnings": flt(slip.non_taxable_earnings),
				"deductions_before_tax": flt(slip.deductions_before_tax_calculation),
				"exemption_declarations": flt(slip.tax_exemption_declaration),
				"standard_exemption": flt(slip.standard_tax_exemption_amount),
			},
			"tax_for_year": year_tax,
			"deducted_before_this_slip": before,
			"this_slip": this_month,
			"still_to_deduct": future,
			"steps": steps,
			"causes": causes,
			"check_in_erpnext": {
				"salary_slip": f"/app/salary-slip/{name}",
				"income_tax_computation": f"/app/query-report/Income Tax Computation?company={slip.company}&employee={slip.employee}"
				+ (f"&payroll_period={period.name}" if period else ""),
				"income_tax_slab": f"/app/income-tax-slab/{slab_name}" if slab_name else None,
			},
			"rule": _(
				"Income tax on salary is projected for the payroll period: earnings so far + this month + this month's "
				"structure for the months left + other income, less non-taxable earnings, deductions before tax and "
				"exemptions, taxed by the Income Tax Slab; each slip deducts the year's tax not yet deducted divided "
				"by the periods left."
			),
		}
	)


TDS_TOOLS = {
	"explain_tds": {
		"func": explain_tds,
		"requires": ["Salary Slip", "Income Tax Slab"],
		"annotations": READ_ANNOTATIONS,
		"title": "Explain Income Tax on Salary",
		"description": (
			'Why the income tax (TDS) on a Salary Slip is this amount ("why is TDS 4,200 this month?", "why did my '
			'tax go up?", "why no tax?"), from the breakup HRMS stores on the slip: the projected year\'s earnings '
			"and other income, less non-taxable earnings, deductions before tax and exemptions = the annual taxable "
			"amount; the Income Tax Slab slab by slab with cess and the relief limit; this slip = (tax for the year "
			"- deducted earlier) / periods left; what is still to deduct. Causes: no tax component, payroll period "
			"or slab, within the relief limit, marginal relief, conditional slabs, no exemption declared, the "
			"projection changed, catch-up after months with no tax, one-off earnings. By slip, or employee (default "
			"the user's own) and a date. Answer with the steps in the user's language, the causes and the "
			"check_in_erpnext link."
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
