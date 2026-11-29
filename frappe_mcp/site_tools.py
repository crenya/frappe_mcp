"""site_info: what an assistant should know about the site before the first question, in one call.

The user, their language and roles; the installed Frappe apps with versions (so the assistant knows
whether ERPNext, Frappe HR, Frappe CRM, Helpdesk, India Compliance, Lending, Healthcare, Education, LMS
and the rest are there); the companies the user may read with currency and country; their default
company; and the current financial year. Everything respects the user's permissions.
"""

import frappe
from frappe.utils import today

from frappe_mcp.guards import is_blocked
from frappe_mcp.utils import jsonable, schema
from frappe_mcp.write_tools import READ_ANNOTATIONS

# roles worth telling the assistant about (what the user may do), not every role they hold
NOTABLE_ROLES = (
	"System Manager",
	"Accounts Manager",
	"Accounts User",
	"HR Manager",
	"HR User",
	"Sales Manager",
	"Sales User",
	"Purchase Manager",
	"Purchase User",
	"Stock Manager",
	"Stock User",
	"Manufacturing Manager",
	"Projects Manager",
	"Support Team",
	"Agent",
	"Sales Master Manager",
	"Employee",
)


def _app_versions():
	out = []
	for app in frappe.get_installed_apps():
		try:
			version = getattr(frappe.get_module(app), "__version__", None)
		except Exception:
			version = None
		out.append({"app": app, "version": version})
	return out


def _companies():
	if not frappe.db.exists("DocType", "Company") or is_blocked("Company"):
		return []
	if not frappe.has_permission("Company", "read"):
		return []
	return frappe.get_list(
		"Company", fields=["name", "default_currency", "country", "abbr"], limit_page_length=20
	)


def _fiscal_year(company):
	try:
		from erpnext.accounts.utils import get_fiscal_year

		name, start, end = get_fiscal_year(today(), company=company)[:3]
		return {"name": name, "start": str(start), "end": str(end)}
	except Exception:
		return None


def site_info():
	user = frappe.session.user
	roles = set(frappe.get_roles(user))
	companies = _companies()
	default_company = frappe.defaults.get_user_default("Company") or (
		companies[0].name if len(companies) == 1 else None
	)
	return jsonable(
		{
			"user": {
				"id": user,
				"full_name": frappe.utils.get_fullname(user),
				"language": frappe.get_cached_value("User", user, "language")
				or frappe.db.get_default("lang"),
				"roles": sorted(r for r in NOTABLE_ROLES if r in roles),
			},
			"apps": _app_versions(),
			"companies": companies,
			"default_company": default_company,
			"fiscal_year": _fiscal_year(default_company) if default_company else None,
			"currency": frappe.db.get_default("currency"),
			"date_format": frappe.db.get_default("date_format"),
			"time_zone": frappe.utils.get_system_timezone(),
			"today": today(),
		}
	)


SITE_TOOLS = {
	"site_info": {
		"func": site_info,
		"annotations": READ_ANNOTATIONS,
		"title": "Site Info",
		"description": (
			"Call once at the start of a conversation: who the user is (name, language, main roles), which "
			"Frappe apps the site runs with versions (ERPNext, Frappe HR, Frappe CRM, Helpdesk, India "
			"Compliance, Lending, Healthcare, Education, LMS, ...), the companies the user may read with "
			"currency, their default company and the current financial year. Use these as defaults instead "
			"of asking the user."
		),
		"inputSchema": schema({}),
	},
}
