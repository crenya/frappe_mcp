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
from frappe.utils import add_days, add_months, cstr, flt, getdate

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


STEP = {"Monthly": (1, 0), "Bimonthly": (2, 0), "Fortnightly": (0, 14), "Weekly": (0, 7), "Daily": (0, 1)}


def _periods_left(slip, period):
	"""The pay periods after this slip up to the payroll period's end, by the slip's payroll frequency."""
	if not period:
		return []
	months, days = STEP.get(slip.payroll_frequency or "Monthly", (1, 0))
	out, start, end_of_year = [], add_days(slip.end_date, 1), getdate(period.end_date)
	while getdate(start) <= end_of_year and len(out) < 60:
		nxt = add_months(start, months) if months else add_days(start, days)
		out.append((getdate(start), min(getdate(add_days(nxt, -1)), end_of_year)))
		start = nxt
	return out


def _counts_first_rupee() -> bool:
	"""Whether this site's HRMS taxes `to - from + 1` in each slab (v15, early v16) or exactly
	`to - from` (v16.62). Asked of HRMS itself: 100 at 100% gives 101 or 100."""
	probe = frappe._dict(
		tax_relief_limit=0,
		slabs=[frappe._dict(from_amount=0, to_amount=0, percent_deduction=100, condition="")],
		other_taxes_and_charges=[],
	)
	try:
		tax, _other = _slab_function()(100, probe, None, frappe._dict())
	except Exception:
		frappe.clear_last_message()
		return True
	return flt(tax) != 100


def _slab_lines(slab, annual):
	"""The plain slabs (no condition) as HRMS adds them; conditional slabs are listed, not evaluated."""
	lines, tax, skipped = [], 0.0, []
	extra = 1 if _counts_first_rupee() else 0
	rows = slab.slabs if extra else sorted(slab.slabs, key=lambda s: flt(s.from_amount))
	previous_to = None
	for s in rows:
		if cstr(s.condition).strip():
			skipped.append(s)
			continue
		frm, to, pct = flt(s.from_amount), flt(s.to_amount), flt(s.percent_deduction)
		# without the extra rupee HRMS reads 0-250000, 250001-400000 as one continuous scale
		start = previous_to if not extra and previous_to and frm == previous_to + 1 else frm
		previous_to = to
		if annual < start or (not extra and annual == start):
			continue
		top = annual if (not to or annual < to) else to
		taxed = top - start + extra
		part = taxed * pct * 0.01
		tax += part
		lines.append({"from": frm, "to": to or None, "percent": pct, "taxed": taxed, "tax": round(part, 2)})
	return lines, tax, skipped


def explain_tds(*, salary_slip=None, employee=None, date=None, extra_exemption=None, extra_income=None):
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

	slab_out, year_tax, slab = None, flt(slip.total_income_tax), None
	eval_locals = frappe._dict(slip.as_dict())
	if slab_name:
		slab = frappe.get_doc("Income Tax Slab", slab_name)
		lines, plain_tax, skipped = _slab_lines(slab, annual)
		relief = flt(slab.tax_relief_limit)
		official = None
		try:
			official, other = _slab_function()(annual, slab, None, frappe._dict(eval_locals))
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

	periods = _periods_left(slip, period)
	forecast = []
	if periods:
		each = round(future / len(periods), 2)
		for i, (start, end) in enumerate(periods):
			amount = each if i < len(periods) - 1 else round(future - each * (len(periods) - 1), 2)
			forecast.append({"from": str(start), "to": str(end), "tds": amount})
		steps.append(
			_(
				"Forecast: {0} more period(s) to {1}, about {2} each if pay and declarations stay as they are; the year's tax {3} = deducted so far {4} + still to deduct {5}."
			).format(
				len(periods),
				period.end_date,
				_n(each),
				_n(year_tax),
				_n(slip.income_tax_deducted_till_date),
				_n(future),
			)
		)
	elif period and future:
		steps.append(
			_("This is the last period of the payroll period: nothing is left to spread {0} over.").format(
				_n(future)
			)
		)

	what_if = None
	if extra_exemption or extra_income:
		if not slab:
			raise ToolError(_("A what-if needs the employee's Income Tax Slab, which is not set"))
		exemption = flt(extra_exemption)
		if exemption and not slab.allow_tax_exemption:
			exemption = 0.0
			causes.append(
				{
					"cause": "exemption_not_allowed",
					"detail": _(
						"Income Tax Slab {0} does not allow exemptions (for example the new regime): a declaration "
						"would not lower the tax."
					).format(slab.name),
				}
			)
		new_annual = annual - exemption + flt(extra_income)
		f = _slab_function()
		try:
			old_tax = flt(f(annual, slab, None, frappe._dict(eval_locals))[0])
			new_tax = flt(f(new_annual, slab, None, frappe._dict(eval_locals))[0])
		except Exception:
			frappe.clear_last_message()
			raise ToolError(
				_("Income Tax Slab {0} could not be applied for the what-if").format(slab.name)
			) from None
		delta = round(new_tax - old_tax, 2)
		new_future = max(0.0, round(future + delta, 2))
		per = round(new_future / len(periods), 2) if periods else None
		what_if = {
			"extra_exemption": exemption,
			"extra_income": flt(extra_income),
			"annual_taxable_amount": round(new_annual, 2),
			"tax_for_year": round(new_tax, 2),
			"change_in_tax": delta,
			"still_to_deduct": new_future,
			"per_period": per,
		}
		steps.append(
			_(
				"What if{0}{1}: annual taxable {2} -> tax for the year {3} ({4}{5}); still to deduct {6}{7}."
			).format(
				_(" {0} more exemption").format(_n(exemption)) if exemption else "",
				_(" {0} more income").format(_n(extra_income)) if flt(extra_income) else "",
				_n(new_annual),
				_n(new_tax),
				"+" if delta >= 0 else "-",
				_n(abs(delta)),
				_n(new_future),
				_(", about {0} per period over the {1} left").format(_n(per), len(periods))
				if periods
				else "",
			)
		)
		if flt(extra_income):
			causes.append(
				{
					"cause": "bonus_full_tax",
					"detail": _(
						"If the extra income is paid as Additional Salary on a component set to deduct full tax, the "
						"whole tax on it is taken in the month it is paid instead of being spread."
					),
				}
			)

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
			"forecast": forecast,
			"what_if": what_if,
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
			"- deducted earlier) / periods left; what is still to deduct; a forecast of the TDS for each remaining "
			"period; and a what-if with extra_exemption (a new declaration, e.g. 80C) and / or extra_income (a "
			"bonus): the new annual tax and the new TDS per remaining period. Causes: no tax component, payroll period "
			"or slab, within the relief limit, marginal relief, conditional slabs, no exemption declared, the "
			"projection changed, catch-up after months with no tax, one-off earnings. By slip, or employee (default "
			"the user's own) and a date."
		),
		"inputSchema": schema(
			{
				"salary_slip": {"type": "string", "description": "The Salary Slip ID"},
				"employee": {"type": "string", "description": "Employee ID; default the user's own"},
				"date": {
					"type": "string",
					"description": "YYYY-MM-DD inside the pay period; default the latest slip",
				},
				"extra_exemption": {
					"type": "number",
					"minimum": 0,
					"description": "What-if: more exemption declared for the year (e.g. 150000 under 80C)",
				},
				"extra_income": {
					"type": "number",
					"minimum": 0,
					"description": "What-if: more taxable income in the year (e.g. a bonus)",
				},
			}
		),
	},
}
