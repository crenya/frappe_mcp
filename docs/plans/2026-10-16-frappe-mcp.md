# Frappe MCP Implementation Plan

> For agentic workers: implement task-by-task with TDD (failing test → implement → pass → commit). Spec: `docs/specs/2026-10-16-frappe-mcp-design.md` (binding).

**Goal:** read-only MCP connector app for Frappe v15 so claude.ai users can query ERPNext with their own permissions.

## Global Constraints

- Frappe v15; **must not depend on ERPNext** (ERPNext optional). Tests use only Frappe core doctypes/reports (ToDo, Note, User, Contact, Address, report "Addresses And Contacts").
- Runs on Frappe Cloud: only whitelisted methods, hooks, doctypes. No extra processes, no new pip dependencies.
- Read-only: no tool may insert/update/delete/submit anything (the only writes allowed are `MCP Request Log` inserts and `OAuth Client` creation in DCR).
- Never build SQL from tool input: use `frappe.get_list`/`frappe.get_all`/`frappe.db.count` with validated field names only.
- Python: tabs, `frappe._` for user messages, no `frappe.db.commit()` in request paths except where Frappe needs it (none expected).
- Module name: `Frappe Mcp` (from modules.txt). Doctypes live in `frappe_mcp/frappe_mcp/doctype/`.
- Test site: `extra.test` (bench `~/frappe-bench-15`), app installed there. Test command: `bench --site extra.test run-tests --app frappe_mcp --module <mod>`.
- Commit trailer: `Co-Authored-By: <your model> <noreply@anthropic.com>`.

## File map

| File | Responsibility |
|---|---|
| `frappe_mcp/frappe_mcp/doctype/mcp_settings/*` | Single settings |
| `frappe_mcp/frappe_mcp/doctype/mcp_blocked_doctype/*` | child: `document_type` (Link DocType) |
| `frappe_mcp/frappe_mcp/doctype/mcp_allowed_role/*` | child: `role` (Link Role) |
| `frappe_mcp/frappe_mcp/doctype/mcp_request_log/*` | audit log |
| `frappe_mcp/install.py` | `after_install`, `after_migrate`: default settings + blocked list (only fills when empty) |
| `frappe_mcp/settings.py` | `get_settings()` cached accessor, `DEFAULT_BLOCKED`, `DEFAULT_REDIRECT_URIS`, `MAX_ROWS_CAP=1000` |
| `frappe_mcp/guards.py` | `ToolError`, `check_doctype(doctype, ptype="read")`, `validate_fields(doctype, fields)`, `validate_filters(doctype, filters)`, `clamp_limit(limit)`, `strip_secrets(doctype, dict)`, `is_blocked(doctype)` |
| `frappe_mcp/tools.py` | tool implementations + `TOOLS` registry (name → {func, description, inputSchema}) |
| `frappe_mcp/api.py` | `mcp()` endpoint: auth, JSON-RPC dispatch, logging |
| `frappe_mcp/oauth.py` | `protected_resource()`, `authorization_server()`, `register()` |
| `frappe_mcp/hooks.py` | install hooks, `website_redirects` |
| `frappe_mcp/tests/*.py` | tests |
| `README.md` | install + connect guide |
| `.github/workflows/ci.yml` | v15 frappe bench, mariadb-client fix, run app tests |

## Tasks

### Task 0 — Environment
Install app on `extra.test` (`bench --site extra.test install-app frappe_mcp`), branch `feat/mcp-v1` from `main`. Verify `run-tests --app frappe_mcp` runs (0 tests OK).

### Task 1 — Doctypes + settings + install
- `MCP Settings` (issingle): `enabled` Check default 1; `max_rows` Int default 200; `log_requests` Check default 1; `allowed_roles` Table (MCP Allowed Role); `blocked_doctypes` Table (MCP Blocked DocType); `allowed_redirect_uris` Small Text. Permissions: System Manager full.
- `MCP Request Log`: autoname hash; fields user (Link User), method (Data), tool (Data), arguments (Code JSON), status (Select Success/Error/Denied), row_count (Int), duration_ms (Int), error (Small Text). in_list_view on user/tool/status. Permissions: System Manager read/delete/report only. track `creation`.
- `settings.py`: `DEFAULT_BLOCKED` list = User, Has Role, User Permission, Role Profile, OAuth Client, OAuth Bearer Token, OAuth Authorization Code, OAuth Provider Settings, Email Account, Access Log, Activity Log, Error Log, Request Log? (only if exists), Session Default Settings, Social Login Key, Connected App, Token Cache, MCP Settings, MCP Request Log, plus ERPNext/HRMS when installed: Salary Slip, Salary Structure Assignment, Salary Structure, Bank Account, Plaid Settings. Insert only doctypes that exist. `DEFAULT_REDIRECT_URIS` = claude.ai and claude.com `/api/mcp/auth_callback`. `get_settings()` returns cached doc; `MAX_ROWS_CAP = 1000`.
- `install.py`: `after_install()` and `after_migrate()` → `ensure_defaults()` (fills blocked list and redirect URIs only when empty; never overwrites admin edits).
- Tests: defaults created; second call idempotent; admin edits preserved.

### Task 2 — Guards + tools
- `guards.py` per file map. `check_doctype`: DocType exists (else ToolError "Unknown DocType"), not blocked (ToolError "DocType X is not available to Claude"), not `istable` for top-level queries (ToolError suggests parent), `frappe.has_permission(doctype, ptype)` else ToolError "No permission". `validate_fields`: each must be a meta field, standard field (name, owner, creation, modified, modified_by, docstatus, idx) or `child_table.fieldname` is NOT supported; reject Password fields. `validate_filters`: accept dict or list-of-lists `[field, op, value]` / `[doctype, field, op, value]`; fields validated; ops whitelist (=, !=, >, <, >=, <=, like, not like, in, not in, between, is). `strip_secrets`: remove Password-type fields recursively incl. child rows.
- `tools.py` implements the 8 tools of spec §5 with signatures `tool(args: dict) -> dict` and registry `TOOLS = {name: {"func", "description", "inputSchema"}}` (JSON Schema draft 2020-12 objects, `additionalProperties: false`).
  - `list_doctypes(search?, module?)`: from `frappe.get_all("DocType", filters istable=0)`, filter by `has_permission(read)` & not blocked; return ≤ 300 entries {name, module, description, is_submittable, issingle}.
  - `describe_doctype(doctype)`: guard; fields list (no layout fields: Section/Column/Tab Break, HTML, Button, Fold; no Password); child tables as {fieldname, doctype, fields:[…]}.
  - `search_documents(doctype, filters?, fields?, order_by?, limit?, start?)`: default fields = name + title_field + up to 8 in_list_view fields; `order_by` must be "<field> asc|desc"; returns {doctype, rows, count_returned, limit, start}.
  - `get_document(doctype, name)`: `frappe.get_doc`, `doc.check_permission("read")`, `strip_secrets(doc.as_dict())`, drop `__onload`.
  - `count_documents(doctype, filters?)`: `len` not allowed — use `frappe.get_list(doctype, filters, fields=["count(name) as count"])`.
  - `aggregate(doctype, metrics, group_by?, filters?, limit?, order_by?)`: metrics functions sum/avg/min/max/count on validated numeric fields (count may use "name"); builds fields like `"sum(`grand_total`) as sum_grand_total"`; group_by validated field.
  - `list_reports(search?, module?)`: `frappe.get_all("Report", disabled=0)`, keep those where `frappe.has_permission("Report", doc=name)`/report roles permit (use `frappe.core.doctype.report.report.is_permitted`-equivalent: `frappe.get_doc("Report", n).is_permitted()`), ref_doctype not blocked; return name, report_type, ref_doctype, module, filters (from report JSON/JS not available → return `filters` names from `get_script` is heavy; just return report meta).
  - `run_report(report_name, filters?, limit?)`: guard report permitted & ref_doctype not blocked; `frappe.desk.query_report.run(report_name, filters=json, ignore_prepared_report=True)`; return {columns:[{fieldname,label,fieldtype}], rows (first limit), total_rows}.
- Tests (`tests/test_tools.py`): as Administrator and as a restricted user (role with read on ToDo only): blocked doctype refused, no-permission refused, field validation rejects SQL-ish input (`"name; drop"`), Password stripped (User is blocked → test with a temp doctype? use `get_document` on "Email Account"? blocked… create a test custom DocType with a Password field in setUpClass? Simpler: unit-test `strip_secrets` against meta of a doctype that has Password field, e.g. "Social Login Key" meta via direct call), limit clamped, aggregate on ToDo (count by status), run_report "Addresses And Contacts".

### Task 3 — MCP endpoint
- `api.py`: `@frappe.whitelist(allow_guest=True, methods=["GET","POST","DELETE"])` `def mcp()`; build `werkzeug.wrappers.Response`.
  - GET/DELETE → 405 (`Allow: POST`).
  - Settings disabled → 503 JSON-RPC error.
  - Guest → 401 + `WWW-Authenticate: Bearer resource_metadata="<site>/.well-known/oauth-protected-resource"` (use `frappe.utils.get_url`) and JSON error body.
  - allowed_roles non-empty and user lacks all → 403.
  - Parse body (`frappe.request.get_data(as_text=True)`); invalid JSON → -32700; array → -32600 "batching not supported".
  - Dispatch per spec §4; `tools/call` validates `arguments` keys against inputSchema `properties`/`required` (light validator, no new deps) → -32602 on unknown tool / bad params; ToolError → `isError: true`.
  - Log `tools/call` to MCP Request Log when `log_requests` (status, row_count = len(rows) if present, duration_ms, truncated args ≤ 2000 chars), insert with ignore_permissions.
  - Response header `Content-Type: application/json`; for notifications return 202 empty.
- Tests (`tests/test_api.py`): call the function with a fake request (`frappe.local.request` via werkzeug `EnvironBuilder`, set `frappe.local.request`, `frappe.set_user`) covering: initialize (version echo + fallback), tools/list contains 8 tools with readOnlyHint, tools/call success + isError path + unknown tool, notification 202, GET 405, Guest 401 header, disabled 503, role restriction 403, log row written.

### Task 4 — OAuth discovery + DCR
- `oauth.py` (all `allow_guest=True`, GET for metadata, POST for register; return raw JSON Responses with `Cache-Control: no-store` for register):
  - `protected_resource()` → `{"resource": <mcp url>, "authorization_servers": [<site url>], "scopes_supported": ["all", "openid"], "bearer_methods_supported": ["header"], "resource_name": <site name>}`. mcp url = `get_url("/api/method/frappe_mcp.api.mcp")`.
  - `authorization_server()` → issuer site url; `authorization_endpoint` `/api/method/frappe.integrations.oauth2.authorize`; `token_endpoint` `/api/method/frappe.integrations.oauth2.get_token`; `revocation_endpoint` `/api/method/frappe.integrations.oauth2.revoke_token`; `registration_endpoint` `/api/method/frappe_mcp.oauth.register`; `response_types_supported ["code"]`; `grant_types_supported ["authorization_code","refresh_token"]`; `code_challenge_methods_supported ["S256"]`; `token_endpoint_auth_methods_supported ["client_secret_post","client_secret_basic","none"]`; `scopes_supported ["all","openid"]`.
  - `register()` (RFC 7591): JSON body; require `redirect_uris` (non-empty list) all in settings allowlist else 400 `{"error":"invalid_redirect_uri"}`; settings disabled → 403; create `OAuth Client` (app_name = client_name or "Claude", redirect_uris joined with "\n"? — check Frappe's delimiter `frappe.integrations.oauth2`/`get_url_delimiter()` and use it, default_redirect_uri first URI, grant_type "Authorization Code", response_type "Code", scopes "all openid", skip_authorization 0) with `ignore_permissions`; respond 201 with `client_id`, `client_secret`, `client_id_issued_at`, `client_secret_expires_at: 0`, `redirect_uris`, `grant_types`, `response_types`, `token_endpoint_auth_method` (echo requested or "client_secret_post"), `client_name`. Rate guard: max 50 MCP-created clients per day (count OAuth Client with app_name prefix/flag) → 429.
- `hooks.py`: `website_redirects` for `/.well-known/oauth-protected-resource`, `/.well-known/oauth-protected-resource/api/method/frappe_mcp.api.mcp`, `/.well-known/oauth-authorization-server` → the methods above.
- Tests (`tests/test_oauth.py`): metadata contents; register happy path creates OAuth Client with correct redirect + grant; disallowed redirect 400; missing redirect 400; **end-to-end**: register → generate PKCE verifier/challenge → as a logged-in test user call Frappe's OAuth server to issue an authorization code (use `frappe.oauth` server object / `frappe.integrations.oauth2.get_oauth_server().create_authorization_response(...)` with skip consent via `frappe.form_dict` the same way Frappe's own `frappe/tests/test_oauth20.py` does — read that test and mirror it) → exchange code+verifier at token endpoint → call `mcp()` with `Authorization: Bearer <token>` header resolved through `frappe.auth.validate_oauth` → `tools/list` succeeds as that user.

### Task 5 — README, CI, release
- README: what it is, install (Frappe Cloud: add GitHub app to bench, install on site; self-hosted: `bench get-app`), configure MCP Settings, connect from claude.ai (Settings → Connectors → Add custom connector → URL `https://<site>/api/method/frappe_mcp.api.mcp`), security model, troubleshooting (manual OAuth Client fallback with claude.ai Advanced settings).
- CI: frappe `version-15` (`bench init --frappe-branch version-15`), `apt-get update && install -y mariadb-client`, install app, `run-tests --app frappe_mcp`; trigger on push to `main` and PRs.
- `__version__ = "0.1.0"`.
