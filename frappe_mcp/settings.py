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
	"MCP Phone",
	"MCP Bulk Change",
	"MCP Playbook",
	"MCP Digest",
	"MCP Agent",
	"MCP Agent Run",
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
	"frappe.desk.treeview.get_all_nodes",
	"frappe.model.mapper.map_docs",
	# run queries / counts for a DocType named inside their arguments
	"frappe.desk.doctype.dashboard_chart.*",
	"frappe.desk.doctype.number_card.*",
	"frappe.desk.notifications.*",
	# code execution, profiling, second factor, credentials, outgoing email
	"frappe.desk.doctype.system_console.*",
	"frappe.recorder.*",
	"frappe.twofactor.*",
	"frappe.integrations.doctype.ldap_settings.*",
	"frappe.integrations.doctype.s3_backup_settings.*",
	"frappe.integrations.doctype.dropbox_settings.*",
	"frappe.integrations.doctype.google_drive.*",
	"frappe.core.doctype.communication.email.make",
	# outgoing email, mailbox actions and email accounts; templates, groups and contact lookups stay usable
	"frappe.email.inbox.*",
	"frappe.email.queue.*",
	"frappe.email.doctype.email_queue.*",
	"frappe.email.doctype.email_account.*",
	"frappe.email.doctype.auto_email_report.*",
	"frappe.email.doctype.newsletter.*",
]

DEFAULT_REDIRECT_URIS = [
	"https://claude.ai/api/mcp/auth_callback",
	"https://claude.com/api/mcp/auth_callback",
]


def get_settings():
	return frappe.get_cached_doc("MCP Settings")


# Seeded into MCP Settings > Write Blocked DocTypes (same seed-once rule): readable by the assistant, but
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
	"File",
	"Custom HTML Block",
	"Page",
]
