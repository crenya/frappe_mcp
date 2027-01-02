app_name = "frappe_mcp"
app_title = "crenyaMCP"  # also the name at the top of the v16 desk rail
app_publisher = "sammish"
app_description = "MCP connector so AI assistants (any MCP client) can read and act in Frappe / ERPNext with each user's own permissions"
app_email = "sammish.thundiyil@gmail.com"
app_license = "mit"

# Apps
# ------------------

# required_apps = []

# Each item in the list will be shown as an app in the apps page
app_logo_url = "/assets/frappe_mcp/images/crenyamcp.svg"

from importlib.util import find_spec as _find_spec

# Frappe 16.5x and later import the app's desk sidebar (frappe_mcp/frappe_mcp/sidebar, dock, desktop_icon)
# and route /desk/crenyamcp to it. Frappe 15 and earlier v16 builds have no Dock DocType, ignore those
# files and would answer "Page crenyamcp not found", so they keep opening MCP Settings.
_DESK_ROUTE = "/desk/crenyamcp" if _find_spec("frappe.desk.doctype.dock") is not None else "/app/mcp-settings"

add_to_apps_screen = [
	{
		"name": "frappe_mcp",
		"logo": "/assets/frappe_mcp/images/crenyamcp.svg",
		"title": "crenyaMCP",
		"route": _DESK_ROUTE,
		"has_permission": "frappe_mcp.apps_screen.has_app_permission",
	}
]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/frappe_mcp/css/frappe_mcp.css"
# app_include_js = "/assets/frappe_mcp/js/frappe_mcp.js"

# include js, css files in header of web template
# web_include_css = "/assets/frappe_mcp/css/frappe_mcp.css"
# web_include_js = "/assets/frappe_mcp/js/frappe_mcp.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "frappe_mcp/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
# doctype_js = {"doctype" : "public/js/doctype.js"}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "frappe_mcp/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "frappe_mcp.utils.jinja_methods",
# 	"filters": "frappe_mcp.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "frappe_mcp.install.before_install"
after_install = "frappe_mcp.install.after_install"
after_migrate = "frappe_mcp.install.after_migrate"

# Uninstallation
# ------------

# before_uninstall = "frappe_mcp.uninstall.before_uninstall"
# after_uninstall = "frappe_mcp.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "frappe_mcp.utils.before_app_install"
# after_app_install = "frappe_mcp.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "frappe_mcp.utils.before_app_uninstall"
# after_app_uninstall = "frappe_mcp.utils.after_app_uninstall"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "frappe_mcp.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# DocType Class
# ---------------
# Override standard doctype classes

# override_doctype_class = {
# 	"ToDo": "custom_app.overrides.CustomToDo"
# }

# Document Events
# ---------------
# Hook on document methods and events

# doc_events = {
# 	"*": {
# 		"on_update": "method",
# 		"on_cancel": "method",
# 		"on_trash": "method"
# 	}
# }

# Scheduled Tasks
# ---------------

# scheduler_events = {
# 	"all": [
# 		"frappe_mcp.tasks.all"
# 	],
# 	"daily": [
# 		"frappe_mcp.tasks.daily"
# 	],
# 	"hourly": [
# 		"frappe_mcp.tasks.hourly"
# 	],
# 	"weekly": [
# 		"frappe_mcp.tasks.weekly"
# 	],
# 	"monthly": [
# 		"frappe_mcp.tasks.monthly"
# 	],
# }

# Testing
# -------

# before_tests = "frappe_mcp.install.before_tests"

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "frappe_mcp.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "frappe_mcp.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
# before_request = ["frappe_mcp.utils.before_request"]
# after_request = ["frappe_mcp.utils.after_request"]

# Job Events
# ----------
# before_job = ["frappe_mcp.utils.before_job"]
# after_job = ["frappe_mcp.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"frappe_mcp.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# audit log retention, registered in Log Settings (days)
default_log_clearing_doctypes = {
	"MCP Request Log": 30,
	"MCP Agent Run": 90,
	"MCP Bulk Change": 30,
}

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []


# MCP connector OAuth discovery
# ------------------------------
# Same mechanism Frappe uses for /.well-known/openid-configuration (frappe/hooks.py).

website_redirects = [
	{
		"source": "/.well-known/oauth-protected-resource",
		"target": "/api/method/frappe_mcp.oauth.protected_resource",
	},
	{
		"source": "/.well-known/oauth-protected-resource/api/method/frappe_mcp.api.mcp",
		"target": "/api/method/frappe_mcp.oauth.protected_resource",
	},
	{
		"source": "/.well-known/oauth-authorization-server",
		"target": "/api/method/frappe_mcp.oauth.authorization_server",
	},
]

# adds WWW-Authenticate to 401s Frappe raises on the MCP endpoint before it runs
before_request = ["frappe_mcp.oauth.before_request"]
# add_to_page puts the crenyaMCP desk chat on desk pages and takes Flow's launcher off them (v16)
after_request = ["frappe_mcp.oauth.after_request", "frappe_mcp.desk_chat.add_to_page"]

# write-safety rules for documents saved while an MCP tool runs (no-ops otherwise)
doc_events = {
	"Custom Field": {
		"on_update": "frappe_mcp.compliance_status.clear_cache",
		"on_trash": "frappe_mcp.compliance_status.clear_cache",
	},
	# an approval that starts to wait rings the phones of those who can decide it
	"Workflow Action": {"after_insert": "frappe_mcp.phones.on_workflow_action"},
	"Leave Application": {"on_update": "frappe_mcp.phones.on_hr_document"},
	"Expense Claim": {"on_update": "frappe_mcp.phones.on_hr_document"},
	"*": {
		"validate": "frappe_mcp.safety.validate",
		"before_submit": "frappe_mcp.safety.before_submit",
		"before_cancel": "frappe_mcp.safety.before_cancel",
		"before_update_after_submit": "frappe_mcp.safety.check_workflow",
	},
}

scheduler_events = {
	"all": [
		"frappe_mcp.phones.send_waiting",
	],
	"hourly": [
		"frappe_mcp.digests.send_due_digests",
		"frappe_mcp.metric_alerts.evaluate_all",
		"frappe_mcp.report_delivery.send_due_reports",
	],
	# refills the error index after a deploy or a cache restart (a no-op when it is already built)
	"hourly_long": [
		"frappe_mcp.error_tools.warm_error_index",
	],
}

# people see and change only their own metric alerts
has_permission = {
	"MCP Metric Alert": "frappe_mcp.metric_alerts.has_permission",
	"MCP Report Schedule": "frappe_mcp.report_delivery.has_permission",
}

# Frappe 16.60 and later: the explain tools for agents made in Flow. Flow's own assistant and clients of
# Frappe's MCP server find them through skills/explain-erpnext-numbers instead.
flow_tools = [
	"frappe_mcp.flow_tools.explain_ar_vs_gl",
	"frappe_mcp.flow_tools.explain_attendance",
	"frappe_mcp.flow_tools.explain_balance_sheet",
	"frappe_mcp.flow_tools.explain_cannot_cancel",
	"frappe_mcp.flow_tools.explain_error",
	"frappe_mcp.flow_tools.explain_exchange_gain_loss",
	"frappe_mcp.flow_tools.explain_gratuity",
	"frappe_mcp.flow_tools.explain_gross_profit",
	"frappe_mcp.flow_tools.explain_leave_balance",
	"frappe_mcp.flow_tools.explain_net_pay",
	"frappe_mcp.flow_tools.explain_outstanding",
	"frappe_mcp.flow_tools.explain_stock_rate",
	"frappe_mcp.flow_tools.explain_stock_vs_gl",
	"frappe_mcp.flow_tools.explain_tax",
	"frappe_mcp.flow_tools.explain_tds",
]
