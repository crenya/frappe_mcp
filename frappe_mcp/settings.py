import frappe

MAX_ROWS_CAP = 1000

DEFAULT_BLOCKED = [
	"User",
	"Has Role",
	"User Permission",
	"Role Profile",
	"OAuth Client",
	"OAuth Bearer Token",
	"OAuth Authorization Code",
	"OAuth Provider Settings",
	"Email Account",
	"Access Log",
	"Activity Log",
	"Error Log",
	"Request Log",
	"Session Default Settings",
	"Social Login Key",
	"Connected App",
	"Token Cache",
	"MCP Settings",
	"MCP Request Log",
	# indirect leakage: these hold copies/diffs/payloads of arbitrary documents
	"Deleted Document",
	"Version",
	"DocShare",
	"Prepared Report",
	"Data Import",
	"Data Export",
	"Scheduled Job Log",
	"Integration Request",
	"Webhook Request Log",
	# ERPNext / HRMS (only applied when installed)
	"Salary Slip",
	"Salary Structure Assignment",
	"Salary Structure",
	"Bank Account",
	"Plaid Settings",
]

DEFAULT_REDIRECT_URIS = [
	"https://claude.ai/api/mcp/auth_callback",
	"https://claude.com/api/mcp/auth_callback",
]


def get_settings():
	return frappe.get_cached_doc("MCP Settings")
