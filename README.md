# Frappe MCP

Version 0.1.0 · Frappe v15 · MIT

Read-only [MCP](https://modelcontextprotocol.io) connector so Claude can query Frappe / ERPNext with each user's own permissions.

Users on claude.ai (Pro, Max, Team, Enterprise) add your site as a custom connector, sign in with their normal ERPNext login through OAuth, and then ask Claude questions such as "show me overdue sales invoices for customer X". Every query runs as that user, so roles, user permissions and field-level permissions apply exactly as in the desk. Nothing is written: the connector exposes read-only tools only.

## Requirements

- Frappe v15 (ERPNext is optional).
- A publicly reachable site served over HTTPS (claude.ai connects from Anthropic's servers).
- `host_name` set in `site_config.json` to the public URL, for example `bench --site <site> set-config host_name https://erp.example.com`. OAuth discovery and metadata URLs are built from it.

## Install

Frappe Cloud:

1. On a private bench, add the app from GitHub: `https://github.com/crenya/frappe_mcp`.
2. Deploy, then install `frappe_mcp` on the site.

Self-hosted:

```bash
bench get-app https://github.com/crenya/frappe_mcp
bench --site <site> install-app frappe_mcp
```

## Configure

Open **MCP Settings**:

- **Enabled**: master switch for the endpoint and dynamic client registration.
- **Max rows**: upper bound for rows returned per tool call (hard cap 1000).
- **Log requests**: write an **MCP Request Log** row for every tool call and every denied request (see Audit log).
- **Allowed roles**: only users with one of these roles can use the connector. Left empty, every System (desk) user can use it and website users get 403. Restrict it to the roles you trust.
- **Blocked doctypes**: never readable through MCP, whatever the user's permissions. On install this list is filled with defaults (users and roles, OAuth and token doctypes, logs, email queue, webhooks and integration settings, Version, Deleted Document, DocShare, payroll and bank doctypes when ERPNext/HRMS is installed, and so on). Review it for your site. Each default is added once, the first time its DocType exists on the site: defaults added in later versions, or belonging to apps you install later, are added on the next `bench migrate`. A default you remove stays removed, and an emptied list stays empty.
- **Allowed redirect URIs**: OAuth redirect allowlist for dynamic registration. Defaults to the claude.ai and claude.com callbacks.

Open **OAuth Provider Settings** and set **Skip Authorization** to **Force**. With "Auto" the consent screen is skipped and any client is silently authorised for a logged-in user. "Force" shows the Allow/Deny screen every time.

## Connect from claude.ai

1. claude.ai: Settings, Connectors, Add custom connector.
2. URL: `https://<site>/api/method/frappe_mcp.api.mcp`
3. Click Connect, sign in with your ERPNext login, then click Allow.

Fallback if dynamic registration fails: create an **OAuth Client** manually (grant type Authorization Code, response type Code, scopes `all openid`, redirect URIs `https://claude.ai/api/mcp/auth_callback` and `https://claude.com/api/mcp/auth_callback`, skip authorization off), then enter its Client ID and Client Secret under Advanced settings when adding the connector.

## Tools

| Tool | Purpose |
| --- | --- |
| `list_doctypes` | DocTypes the user can read |
| `describe_doctype` | Fields, links and options of a DocType |
| `search_documents` | Filtered list queries with field selection and ordering |
| `get_document` | One full record including child tables |
| `count_documents` | Count records matching filters |
| `aggregate` | Grouped counts / sums / averages / min / max |
| `list_reports` | Reports the user may run |
| `run_report` | Run a Query or Script report with filters |

## Read-only guarantees

- Only the eight tools above exist; none creates, updates, submits, cancels or deletes anything.
- All reads go through Frappe permission checks as the signed-in user.
- Blocked doctypes, row caps and role restrictions from MCP Settings are enforced server side.

## Audit log

When **Log requests** is ticked in MCP Settings, **MCP Request Log** stores every `tools/call` (user, tool, arguments, status, row count, duration, error) and every denied request from a signed-in user (connector disabled, role not allowed, website user). Other MCP methods (`initialize`, `tools/list`, pings) and unauthenticated requests are not logged. The log is registered in Log Settings with 30-day retention, so old entries are cleared automatically by the Log Settings scheduled job.

## Revoking access

- One user: delete their rows in **OAuth Bearer Token** (and remove the role from Allowed roles if needed).
- A client: dynamic registrations are **OAuth Client** records named `<client_name> (MCP)` (for example "Claude (MCP)"). Delete that client's **OAuth Bearer Token** and **OAuth Authorization Code** rows first, then the OAuth Client itself; deleting only the tokens already cuts off access.
- Everything: untick **Enabled** in MCP Settings.

## Security model

- Authentication is Frappe OAuth 2.0 (authorization code with PKCE). Dynamic Client Registration only accepts redirect URIs on the allowlist and is rate limited (10 per hour per IP, 50 per day globally).
- Authorisation is the user's own Frappe permissions plus the MCP Settings roles and blocked doctypes.
- The bearer token has scope `all`. "Read-only" applies to the MCP tools only: the same token can call the normal Frappe REST API as that user. Treat connector tokens as full user credentials and revoke them when no longer needed.

## Known limitations

- Query and Script reports run arbitrary SQL / code written by report authors; they can read tables on the blocked list. Only grant report access you trust, and review which reports users can run.
- Secrets stored in ordinary Data/Small Text fields are returned like any other field. Use Password fields for secrets (those are masked).
- DocType and report names given to the tools must match exactly. The block check ignores case and surrounding whitespace but not accents, while the database collation is also accent-insensitive: custom Query or Script reports can still reach a blocked doctype through such a variant in their own SQL. Keep the blocked list to canonical DocType names.
- The "reference" filter protection only covers five named fields; custom link fields to blocked doctypes are not inspected.
- Frappe's token endpoint does not verify `client_secret`; do not rely on client secrets as a security boundary.
- The per-IP registration limit relies on Frappe seeing the real client IP. Behind a proxy, make sure `X-Forwarded-For` is set correctly by your proxy only.
- A malformed `application/json` body makes Frappe return a 500 with a traceback while System Settings "Show Full Error and Allow Reporting of Issues to the Developer" is ticked. Untick it in production.
- The connector URL's host must equal the site's `host_name`: the OAuth metadata `resource` is built from `host_name` and claude.ai checks that it matches the URL you entered. Redirects from `http://` to `https://` or to another host come from your proxy or Frappe Cloud, not from this app, and can make that check fail; always enter the exact HTTPS `host_name` URL.
- Prepared reports (reports set to run in the background) can't be run through the connector and are not listed.
- Virtual DocTypes (RQ Job, Recorder, and so on) are not exposed.

## Production checklist

- [ ] Site on HTTPS with `host_name` set to the public URL.
- [ ] OAuth Provider Settings: Skip Authorization = Force.
- [ ] MCP Settings: reviewed blocked doctypes, allowed roles and max rows.
- [ ] System Settings: "Show Full Error and Allow Reporting of Issues to the Developer" unticked.
- [ ] Proxy forwards the real client IP (`X-Forwarded-For`) and strips client-supplied values.
- [ ] Only trusted roles can run Query / Script reports.
- [ ] Log Settings includes MCP Request Log (added automatically) and someone reviews it.
- [ ] Redirect URI allowlist contains only claude.ai / claude.com callbacks.

## Running tests

```bash
bench --site <site> set-config allow_tests true
bench --site <site> run-tests --app frappe_mcp
```

## Contributing

Uses `pre-commit` (ruff, eslint, prettier):

```bash
cd apps/frappe_mcp
pre-commit install
```

CI (`.github/workflows/ci.yml`) installs the app on Frappe `version-15` and runs the unit tests on every push to `main` and on pull requests.

## License

MIT
