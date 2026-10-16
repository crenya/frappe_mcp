# Frappe MCP — Read-only Claude connector for Frappe / ERPNext

**Date:** 2026-10-16 · **Repo:** github.com/crenya/frappe_mcp · **License:** MIT · **Target:** Frappe v15 (ERPNext optional), runs on Frappe Cloud (no extra services)

## 1. Goal

Any company on Frappe/ERPNext installs this app and its users connect **claude.ai** (Pro/Max/Team/Enterprise, web/desktop/mobile) via *Settings → Connectors → Add custom connector* with one URL. Each user logs in with **their own ERPNext account (OAuth)** and Claude can **read** whatever that user may read — never write.

## 2. Non-goals

Write/create/submit/cancel tools; file downloads; realtime/SSE streams; a separate server process; multi-site routing.

## 3. Architecture

Everything runs inside Frappe as whitelisted methods (works on Frappe Cloud):

| Piece | Path | Purpose |
|---|---|---|
| MCP endpoint | `POST /api/method/frappe_mcp.api.mcp` | MCP **Streamable HTTP**, stateless, JSON responses (no SSE). Returns raw `werkzeug.Response` (no `{"message":…}` wrapper). |
| Protected Resource Metadata (RFC 9728) | `GET /api/method/frappe_mcp.oauth.protected_resource` + redirects from `/.well-known/oauth-protected-resource` and `/.well-known/oauth-protected-resource/api/method/frappe_mcp.api.mcp` | Points clients to the authorization server (the site itself). |
| Authorization Server Metadata (RFC 8414) | `GET /api/method/frappe_mcp.oauth.authorization_server` + redirect from `/.well-known/oauth-authorization-server` | Advertises Frappe's built-in OAuth2 endpoints + our registration endpoint, PKCE S256. |
| Dynamic Client Registration (RFC 7591) | `POST /api/method/frappe_mcp.oauth.register` | Creates an `OAuth Client` for claude.ai (redirect URIs restricted to an allowlist). |
| OAuth authorize / token / revoke | Frappe built-in `frappe.integrations.oauth2.*` | Login with ERPNext account, consent screen, PKCE verified by Frappe (`frappe/oauth.py`). |

Auth on the MCP endpoint: Frappe already resolves `Authorization: Bearer <token>` (OAuth bearer tokens, `frappe/auth.py validate_oauth`) and `token key:secret` (API keys) into `frappe.session.user` before our method runs. If the session is **Guest** the endpoint returns **401** with `WWW-Authenticate: Bearer resource_metadata="<PRM URL>"` so claude.ai starts the OAuth flow.

## 4. MCP protocol (subset implemented)

JSON-RPC 2.0 over POST, one message per request (no batching). Supported protocol versions: `2025-06-18`, `2025-03-26` (echo the client's if supported, else latest).

- `initialize` → `{protocolVersion, capabilities:{tools:{listChanged:false}}, serverInfo:{name:"frappe_mcp", version}, instructions}`
- `notifications/*` → HTTP 202, empty body
- `ping` → `{}`
- `tools/list` → tool definitions (name, description, inputSchema JSON Schema, `annotations.readOnlyHint: true`)
- `tools/call` → `{content:[{type:"text", text:<JSON string>}], structuredContent:<obj>, isError:false}`; tool failures (permission, validation) → `isError:true` with message (not a JSON-RPC error)
- Unknown method → JSON-RPC error `-32601`; bad JSON → `-32700`; invalid params → `-32602`
- `GET`/`DELETE` on the endpoint → 405

## 5. Tools (all read-only, all run as the logged-in user with Frappe permissions)

| Tool | Input | Behaviour |
|---|---|---|
| `list_doctypes` | `search?`, `module?` | DocTypes the user can read (excluding blocked, child tables, singles flagged), name + module + description |
| `describe_doctype` | `doctype` | Fields (fieldname, label, fieldtype, options, reqd), child tables, links; Password fields omitted |
| `search_documents` | `doctype, filters?, fields?, order_by?, limit?, start?` | `frappe.get_list` (permission-checked); `limit` ≤ settings.max_rows |
| `get_document` | `doctype, name` | `frappe.get_doc` + `has_permission("read")`; Password fields stripped |
| `count_documents` | `doctype, filters?` | `frappe.db.count` via `get_list` permission path |
| `aggregate` | `doctype, group_by?, metrics:[{function: sum/avg/min/max/count, field}], filters?, limit?` | `frappe.get_list` with aggregate fields; field names validated against meta |
| `list_reports` | `search?`, `module?` | Reports the user may run (`frappe.has_permission` / report roles), excluding blocked ref doctypes |
| `run_report` | `report_name, filters?, limit?` | `frappe.desk.query_report.run` (ignores prepared reports), returns columns + first N rows + total |

Guards (in one place, `frappe_mcp/guards.py`): doctype exists; not in **MCP Settings → Blocked DocTypes** (defaults: User, Has Role, User Permission, OAuth Client, OAuth Bearer Token, OAuth Authorization Code, API-key related, Salary Slip, Salary Structure Assignment, Employee (optional), Access Log, Error Log, Session-like, MCP Request Log, Email Account, Integration settings); user has read permission; Password-type fields never returned; field names in `fields`/`filters`/`order_by`/`group_by` validated against meta (no raw SQL fragments).

## 6. Configuration — `MCP Settings` (Single)

- `enabled` (default 1)
- `blocked_doctypes` (table → DocType links; defaults inserted on install)
- `max_rows` (default 200, hard cap 1000)
- `allowed_roles` (table; empty = any desk user) — users without one of these roles get 403 on the MCP endpoint
- `allowed_redirect_uris` (Small Text, one per line; default `https://claude.ai/api/mcp/auth_callback` and `https://claude.com/api/mcp/auth_callback`)
- `log_requests` (default 1)

## 7. Audit — `MCP Request Log`

user, method, tool, arguments (JSON, truncated), status (Success/Error/Denied), row_count, duration_ms, error. Read-only for System Manager; old logs deletable via Log Settings.

## 8. Security

- Three layers: no write tools in code; Frappe permission engine for every read; blocked doctypes.
- DCR only accepts redirect URIs on the allowlist; created clients use `Authorization Code`, `skip_authorization = 0` (consent screen shown).
- Password fields never serialized. No raw SQL from tool input.
- Disabling `MCP Settings.enabled` cuts all access immediately; revoking a user's OAuth Bearer Tokens cuts that user.

## 9. Testing

`FrappeTestCase` suites: guards, each tool (Administrator and a restricted user), protocol handler (initialize/list/call/errors/401/405/202), metadata endpoints, DCR (allowed/blocked redirect), an OAuth end-to-end test (register → authorization code with PKCE → token → MCP call with Bearer) driven through Frappe's own OAuth server functions. Final manual check: connect from claude.ai to a public site.

## 10. Risks / open items

- Exact claude.ai OAuth expectations (DCR fields, resource parameter, scopes) are verified at the manual connection step; the design allows manual client creation as fallback (claude.ai "Advanced settings" Client ID/Secret).
- Frappe's `/.well-known` handled via `website_redirects` (same mechanism Frappe uses for openid-configuration).
