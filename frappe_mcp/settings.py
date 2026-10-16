import frappe

MAX_ROWS_CAP = 1000

# Seeded into MCP Settings > Blocked DocTypes by install.ensure_defaults, only for DocTypes that
# exist on the site (so app-specific entries apply once their app is installed).
DEFAULT_BLOCKED = [
	# users, roles and sessions
	"User",
	"Has Role",
	"User Permission",
	"Role Profile",
	"Session Default Settings",
	# OAuth, login and stored credentials
	"OAuth Client",
	"OAuth Bearer Token",
	"OAuth Authorization Code",
	"OAuth Provider Settings",
	"Social Login Key",
	"Connected App",
	"Token Cache",
	"LDAP Settings",
	# this app
	"MCP Settings",
	"MCP Request Log",
	# logs and system internals
	"Access Log",
	"Activity Log",
	"Console Log",
	"Error Log",
	"Request Log",
	"Scheduled Job Log",
	"RQ Job",
	"RQ Worker",
	"Recorder",
	# email and outgoing messages (full message bodies, recipients)
	"Email Account",
	"Email Queue",
	"Email Queue Recipient",
	"SMS Settings",
	"SMS Parameter",
	# integrations: secrets, endpoints and request payloads
	"Webhook",
	"Webhook Header",
	"Webhook Request Log",
	"Integration Request",
	"Google Settings",
	"Dropbox Settings",
	"S3 Backup Settings",
	"Woocommerce Settings",
	# indirect leakage: copies, diffs or exports of arbitrary documents
	"Deleted Document",
	"Version",
	"DocShare",
	"Prepared Report",
	"Data Import",
	"Data Export",
	# ERPNext / HRMS payroll and banking (only applied when installed)
	"Salary Slip",
	"Salary Structure Assignment",
	"Salary Structure",
	"Bank Account",
	"Plaid Settings",
]

DEFAULT_BLOCKED_METHODS = [
	"frappe.client.*",
	"frappe.core.doctype.user.*",
	"frappe.core.doctype.role.*",
	"frappe.core.doctype.user_permission.*",
	"frappe.core.page.permission_manager.*",
	"frappe.permissions.*",
	"frappe.utils.backups.*",
	"frappe.desk.page.backups.*",
	"frappe.core.doctype.data_import.*",
	"frappe.core.doctype.data_export.*",
	"frappe.desk.reportview.delete_items",
	"frappe.model.rename_doc.*",
	"frappe.desk.doctype.bulk_update.*",
	"frappe.installer.*",
	"frappe.utils.scheduler.*",
	"frappe.core.doctype.rq_job.*",
	"frappe.core.doctype.system_settings.*",
	"frappe.integrations.oauth2.*",
	"frappe_mcp.*",
	# generic dispatchers that bypass MCP's own policy
	"frappe.desk.form.*",
	"frappe.handler.*",
	"frappe.desk.reportview.*",
	"frappe.share.*",
	"frappe.desk.query_report.*",
]

DEFAULT_REDIRECT_URIS = [
	"https://claude.ai/api/mcp/auth_callback",
	"https://claude.com/api/mcp/auth_callback",
]


def get_settings():
	return frappe.get_cached_doc("MCP Settings")


# Seeded into MCP Settings > Write Blocked DocTypes (same seed-once rule): readable by Claude, but
# never changed by the write tools, because they configure the system itself.
DEFAULT_WRITE_BLOCKED = [
	"System Settings",
	"DocType",
	"DocField",
	"DocPerm",
	"Custom DocPerm",
	"Role",
	"Role Profile",
	"Module Profile",
	"User Type",
	"Server Script",
	"Client Script",
	"Custom Field",
	"Property Setter",
	"Customize Form",
	"Report",
	"Print Format",
	"Notification",
	"Auto Email Report",
	"Workflow",
	"Workflow State",
	"Workflow Action Master",
	"Assignment Rule",
	"Scheduled Job Type",
	"Website Script",
	"Web Form",
	"Web Page",
	"Website Settings",
	"Website Theme",
	"Workspace",
	"Translation",
	"Domain Settings",
	"Print Settings",
	"Navbar Settings",
	"Installed Applications",
	"Package",
	"Module Def",
]
