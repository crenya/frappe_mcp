"""Default filters for ERPNext's accounting reports.

ERPNext fills these filters in the report form's JavaScript (company, financial year, periodicity,
ageing ranges), so a report run with only the filters the assistant names can fail inside ERPNext
(Profit and Loss without `periodicity` raises KeyError). `fill` adds the form's defaults for the
filters that were not given; a filter the caller gave is never changed.
"""

import frappe
from frappe.utils import getdate, today

FINANCIAL_STATEMENTS = {"Profit and Loss Statement", "Balance Sheet", "Cash Flow"}
AGEING_REPORTS = {
	"Accounts Receivable",
	"Accounts Receivable Summary",
	"Accounts Payable",
	"Accounts Payable Summary",
}
DATE_RANGE_REPORTS = {"General Ledger", "Trial Balance", "Gross Profit"}


def _company(filters):
	return (
		filters.get("company")
		or frappe.defaults.get_user_default("Company")
		or frappe.db.get_single_value("Global Defaults", "default_company")
	)


def _fiscal_year(date, company):
	"""(name, start, end) of the financial year holding `date`, or None."""
	try:
		from erpnext.accounts.utils import get_fiscal_year

		return get_fiscal_year(date, company=company)
	except Exception:
		return None


def fill(report_name, filters):
	"""`filters` plus the report form's defaults for the ones not given."""
	if report_name not in FINANCIAL_STATEMENTS | AGEING_REPORTS | DATE_RANGE_REPORTS:
		return filters
	out = dict(filters)
	company = _company(out)
	if company:
		out.setdefault("company", company)

	if report_name in AGEING_REPORTS:
		out.setdefault("report_date", today())
		out.setdefault("ageing_based_on", "Due Date")
		out.setdefault("calculate_ageing_with", "Report Date")
		out.setdefault("range", "30, 60, 90, 120")
		return out

	fy = _fiscal_year(out.get("period_end_date") or out.get("to_date") or today(), company)
	if report_name in FINANCIAL_STATEMENTS:
		dates_given = out.get("period_start_date") or out.get("period_end_date")
		out.setdefault("filter_based_on", "Date Range" if dates_given else "Fiscal Year")
		out.setdefault("periodicity", "Yearly")
		if report_name == "Balance Sheet":
			out.setdefault("accumulated_values", 1)
		if fy:
			out.setdefault("from_fiscal_year", fy[0])
			out.setdefault("to_fiscal_year", fy[0])
			out.setdefault("period_start_date", str(getdate(fy[1])))
			out.setdefault("period_end_date", str(getdate(fy[2])))
		return out

	# General Ledger, Trial Balance, Gross Profit: this financial year to date
	if fy:
		if report_name == "Trial Balance":
			out.setdefault("fiscal_year", fy[0])
		out.setdefault("from_date", str(getdate(fy[1])))
	out.setdefault("to_date", today())
	if report_name == "General Ledger":
		out.setdefault("group_by", "Group by Voucher (Consolidated)")
	if report_name == "Gross Profit":
		out.setdefault("group_by", "Invoice")
	return out
