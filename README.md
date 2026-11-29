# Frappe MCP

Version 0.2.0 · Frappe v15 · MIT

[MCP](https://modelcontextprotocol.io) connector so Claude can query and, when you allow it, work in Frappe / ERPNext with each user's own permissions.

Users on claude.ai (Pro, Max, Team, Enterprise) add your site as a custom connector, sign in with their normal ERPNext login through OAuth, and then ask Claude questions such as "show me overdue sales invoices for customer X". Every call runs as that user, so roles, user permissions and field-level permissions apply exactly as in the desk. Out of the box the connector is read-only; switch on **Allow Write** in MCP Settings to let Claude create, change, submit, cancel, amend and delete documents and press UI buttons such as *Make Sales Invoice* (see [Write & actions](#write--actions)).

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
- **Allowed redirect URIs**: OAuth redirect allowlist for dynamic registration. Defaults to the claude.ai and claude.com callbacks. Add a client's custom-scheme callback here (for example `cursor://...` or `vscode://...`) if it does not use a loopback callback.
- **Allow desktop clients (loopback redirects)**: also accept `http://127.0.0.1`, `http://localhost` and `http://[::1]` callbacks on any port and path (RFC 8252). Desktop MCP clients such as Claude Code, Cursor and VS Code use these. On by default.

Open **OAuth Provider Settings** and set **Skip Authorization** to **Force**. With "Auto" the consent screen is skipped and any client is silently authorised for a logged-in user. "Force" shows the Allow/Deny screen every time.

## Connect from claude.ai

1. claude.ai: Settings, Connectors, Add custom connector.
2. URL: `https://<site>/api/method/frappe_mcp.api.mcp`
3. Click Connect, sign in with your ERPNext login, then click Allow.

Fallback if dynamic registration fails: create an **OAuth Client** manually (grant type Authorization Code, response type Code, scopes `all openid`, redirect URIs `https://claude.ai/api/mcp/auth_callback` and `https://claude.com/api/mcp/auth_callback`, skip authorization off), then enter its Client ID and Client Secret under Advanced settings when adding the connector.

## Connect from other MCP clients

The connector is a standard remote MCP server (Streamable HTTP, protocol versions 2025-03-26 to 2025-11-25) with standard MCP sign-in (OAuth 2.1 with PKCE, discovery and dynamic client registration). Any MCP client works with the same URL, `https://<site>/api/method/frappe_mcp.api.mcp`:

| Client supports | How to connect |
|---|---|
| Remote MCP with OAuth (claude.ai, Claude Desktop, Claude Code, Codex, Cursor, VS Code and most current desktop apps) | Add the URL, sign in with your ERPNext login, click Allow. Desktop apps that receive the sign-in on `http://127.0.0.1:<port>` / `localhost` work out of the box (**Allow Desktop Clients**); an app with its own callback such as `myapp://oauth/callback` needs that exact URI in **Allowed Redirect URIs** (look for `redirect_uri=` in the address bar of the ERPNext sign-in page it opens). |
| Remote MCP with custom headers, no OAuth | API key header: `Authorization: token <api_key>:<api_secret>` (keys from your User, API Access). |
| Remote MCP but no dynamic client registration | Create an **OAuth Client** in ERPNext with the client's redirect URI (as in the claude.ai fallback above) and enter its Client ID / Secret in the client. |
| Local (stdio) servers only | Bridge with an MCP stdio-to-HTTP proxy, e.g. `npx -y mcp-remote https://<site>/api/method/frappe_mcp.api.mcp` (third-party package; it handles the OAuth sign-in, or pass `--header "Authorization: token <key>:<secret>"`). |

Sign-in is per user: everyone connects as themselves and sees only what their ERPNext permissions allow. A "401" from a client's "test connection" button before you sign in is expected: it is the challenge that starts the sign-in.

**Claude Code**

```sh
claude mcp add --transport http erp https://<site>/api/method/frappe_mcp.api.mcp
# then run /mcp and choose Authenticate; or, with an API key instead:
claude mcp add --transport http erp https://<site>/api/method/frappe_mcp.api.mcp \
  --header "Authorization: token <api_key>:<api_secret>"
```

**Codex** (CLI, IDE extension and the Codex tab in the ChatGPT app share `~/.codex/config.toml`). Adding the server detects OAuth and opens the ERPNext sign-in in your browser:

```sh
codex mcp add erp --url https://<site>/api/method/frappe_mcp.api.mcp
codex mcp list            # erp ... enabled  OAuth
codex mcp login erp       # sign in again later, e.g. as another user
```

Or in `config.toml` directly:

```toml
[mcp_servers.erp]
url = "https://<site>/api/method/frappe_mcp.api.mcp"
# API key instead of OAuth: export ERP_MCP_AUTH="token <api_key>:<api_secret>"
# env_http_headers = { "Authorization" = "ERP_MCP_AUTH" }
```

**Cursor** (`~/.cursor/mcp.json`) and **VS Code** (`.vscode/mcp.json`, or Command Palette, MCP: Add Server, HTTP); leave out `headers` to sign in with OAuth:

```json
{ "mcpServers": { "erp": { "url": "https://<site>/api/method/frappe_mcp.api.mcp",
  "headers": { "Authorization": "token <api_key>:<api_secret>" } } } }
```

```json
{ "servers": { "erp": { "type": "http", "url": "https://<site>/api/method/frappe_mcp.api.mcp",
  "headers": { "Authorization": "token <api_key>:<api_secret>" } } } }
```

**Open-source coding agents** (OAuth unless noted; add the `Authorization: token <api_key>:<api_secret>` header where a client cannot sign in):

| Client | Setup |
|---|---|
| OpenCode | `~/.config/opencode/opencode.jsonc`: `{ "mcp": { "erp": { "type": "remote", "url": "https://<site>/api/method/frappe_mcp.api.mcp", "enabled": true } } }`, then `opencode mcp auth erp` |
| Gemini CLI | `~/.gemini/settings.json`: `{ "mcpServers": { "erp": { "httpUrl": "https://<site>/api/method/frappe_mcp.api.mcp" } } }`, then `/mcp auth erp` |
| Continue | `~/.continue/config.yaml`: under `mcpServers`, `- name: erp`, `type: streamable-http`, `url: https://<site>/api/method/frappe_mcp.api.mcp` |
| Goose | `goose configure`, Add Extension, Remote Extension (Streamable HTTP), paste the URL |
| Cline, Roo Code, Kilo Code | MCP Servers panel, Remote Servers: type `streamableHttp`, the URL |
| Pi Desktop and other desktop apps | Add a remote (Streamable HTTP) MCP server with the URL. If sign-in fails with a redirect error, copy `redirect_uri=` from the ERPNext sign-in page's address bar into **Allowed Redirect URIs**, or use the API key header |
| Clients that only run local (stdio) servers | Command `npx`, args `-y mcp-remote https://<site>/api/method/frappe_mcp.api.mcp` |

### Using it

Once connected, just ask in plain language; the client picks the tools, and you see each call before anything is changed (unless you have allowed it):

- "What needs me today?" (`my_day`)
- "Which customers owe us more than 60 days? Draft a reminder for the top five." (`receivables_summary`, `customer_360`)
- "Which purchase orders are late, and has anything been billed but not received?" (`overdue_purchase_orders`, `three_way_match`)
- "Read the PDF attached to Purchase Invoice ACC-PINV-0012 and check it against the PO." (`read_attachment`)
- "What is waiting in the support queue for me?" (`support_queue`)

Playbooks give the same procedure to everyone: run one as a prompt (Claude Code `/mcp__erp__ar_follow_up`, VS Code `/mcp.erp.ar_follow_up`) or ask "list the playbooks and run ar_follow_up for ACME". To run one on a schedule, create an **MCP Agent**, press **Copy Prompt**, and paste it into a scheduled task of your client (a Claude routine, `codex exec "<prompt>"` from cron, and so on); see [Scheduled agents](#scheduled-agents).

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
| `get_new_document_defaults` | Default values a new document of a DocType would get |
| `create_document` | Create a draft document (child tables as lists of rows) |
| `update_document` | Change a draft, or the "allow on submit" fields of a submitted document |
| `submit_document` | Submit a draft |
| `cancel_document` | Cancel a submitted document |
| `amend_document` | Create the amended draft of a cancelled document |
| `delete_document` | Delete a document (Frappe refuses submitted ones) |
| `list_actions` | UI actions (whitelisted functions and document methods) of a DocType |
| `run_action` | Run a whitelisted function or document method, like pressing a button |
| `find_users` | Colleagues' user IDs by part of a name or email, for assigning or sharing. Only enabled system users' ID and full name, as in the Assign To box (User itself stays blocked) |
| `global_search` | Any record by a name or words in it, in one call (Frappe's global search). Each hit is checked against the user's read permission on that record; blocked DocTypes and files are left out; masters first |
| `site_info` | One call at the start: the user (name, language, main roles), installed Frappe apps with versions, readable companies with currency, default company, current financial year |
| `my_day` | What needs the signed-in user today, most urgent first, limited to what they may read: approvals waiting for them (workflow, leave, expenses), their due ToDos, overdue receivables and payables due this week, HR gaps (open leave, employees without a salary structure, holiday lists ending), tickets past SLA, unassigned or assigned to them, late POs and stock to reorder. Each item has a ready follow-up prompt |
| `receivables_summary` | AR aging by customer and currency (not due, 1-30, 31-60, 61-90, over 90 days) with totals. ERPNext only |
| `overdue_purchase_orders` | Submitted POs not fully received past their Required By date, with days late per supplier. ERPNext only |
| `customer_360` | One customer: profile, receivables, 12-month sales vs the year before, orders, quotations, opportunities, last payment. ERPNext only |
| `crm_pipeline` | Open opportunities by stage, past expected closing and idle ones; open leads by source and not yet contacted. ERPNext Opportunity / Lead, and the Frappe CRM app's CRM Deal / CRM Lead (with SLA failures) when installed |
| `compare_supplier_quotations` | Supplier quotations per item for an RFQ, Material Request or item: rates, lead times, cheapest first. ERPNext only |
| `three_way_match` | A Purchase Invoice line by line against its Purchase Order and Purchase Receipt. ERPNext only |
| `hr_overview` | Headcount by department, who is on leave today and soon, leave applications and expense claims waiting for approval, today's attendance and employees not marked, upcoming birthdays, work anniversaries, confirmations, contract ends and relievings (leave, attendance and expense claims need HRMS) |
| `stock_reorder` | What to reorder per item and warehouse: below the Item's reorder level (suggested qty as ERPNext's auto re-order), negative projected stock, or under `cover_days` of average usage; days of cover, lead time, material request type, estimated value |
| `support_queue` | Open helpdesk tickets (Frappe Helpdesk HD Ticket, else ERPNext Issue): SLA breached / at risk, unassigned, awaiting first response |
| `list_attachments` / `read_attachment` | Files attached to a document; reads PDF text (scanned PDFs as page images), images, XLSX, CSV and text |
| `attach_file` / `create_upload_link` | Attach a file to a document (a write): from base64, or through a one-time upload link |
| `list_playbooks` / `get_playbook` | The department playbooks below, for clients that only support tools |
| `get_agent_task` / `save_agent_report` | For agents that run in your AI client: fetch the scheduled task, then store and email the report |

Every tool only reads except `create_document`, `update_document`, `submit_document`, `cancel_document`, `amend_document`, `delete_document` and `run_action` (and `save_agent_report`, which only stores a report). The document tools and `run_action` are write tools: they are refused unless **Allow Write** is ticked, and claude.ai asks the user before running them (they are marked as non-read-only and destructive).

## Playbooks

**MCP Playbook** records hold step-by-step procedures for recurring department work, with your company rules. They are offered as MCP prompts (Claude Code shows them as `/mcp__erp__<name>`, VS Code as `/mcp.erp.<name>`) and through the `list_playbooks` / `get_playbook` tools, so every client can use them. Starters seeded on install and migrate (each added once; a playbook you delete stays deleted):

| Playbook | Department | What it does |
|---|---|---|
| `ar_follow_up` | Accounts | Overdue invoices by age, reminder emails drafted by bucket, credit-hold candidates |
| `po_chase` | Procurement | Late purchase orders with pending lines, follow-up emails per supplier |
| `customer_overview` | Sales | One-page customer view: sales trend, open quotations, what they owe, next actions |
| `team_leave_overview` | HR | Who is out in a date range, pending leave approvals (HRMS) |
| `supplier_invoice_entry` | Accounts | Read a supplier invoice PDF or scan, prepare the draft Purchase Invoice from its PO, three-way match it |
| `supplier_quote_comparison` | Procurement | Compare quotations for an RFQ or Material Request and recommend a supplier per item |
| `crm_follow_up` | CRM | Pipeline review: overdue and idle opportunities, uncontacted leads, draft follow-ups |
| `helpdesk_triage` | Support | SLA breaches and risks, unassigned tickets, draft first responses |
| `hr_daily_brief` | HR | Who is out, approvals waiting, attendance gaps, confirmations and contract ends coming up, draft wishes |
| `stock_reorder` | Stock | Urgent reorder lines grouped by request type and warehouse; draft Material Requests after confirmation |
| `crm_deal_review` | CRM | Frappe CRM: failed SLAs, overdue and stale deals, uncontacted leads, draft follow-ups |

Edit the instructions to add your rules (approval limits, tone, who signs, escalation contacts); `{{ argument }}` placeholders are filled from the prompt arguments. **Roles** limits who sees a playbook, and **Required DocType** hides it from users who cannot read that DocType (or when the app is not installed). Playbooks only guide the assistant: every tool call still runs with the user's own permissions and the MCP Settings guards.

## Attachments

`read_attachment` reads a file attached to a document the user can read (or a file the user uploaded): PDF text per page, and for scanned PDFs the page scans as images the model reads; images (scaled to at most 2000 px); XLSX sheets (first 500 rows); CSV and text. Files up to 15 MB; files linked from other sites are not fetched. Images are returned as MCP image content, so the client's model must accept images (Claude does).

### Attaching files

Attaching is a write. It needs **Allow Write** in MCP Settings and write permission on the document, and it is refused for write-blocked DocTypes. Each attachment is logged in MCP Request Log and noted on the document's timeline. A model cannot type a file's bytes, so a file reaches the site in one of three ways:

- **`create_upload_link`** returns a one-time link, valid for 15 minutes, and a `curl` command. A client with a code sandbox (claude.ai with code execution, Claude Code, Codex) runs the command where the file is. The upload runs as the user who asked for the link, and every check runs again at upload time. The sandbox must be able to reach the site; if it cannot, attach the file in the ERPNext form.
- **`attach_file`** takes the file as base64, up to 15 MB, for clients that hold the bytes.
- **The Frappe MCP desktop app** attaches files added to its chat, or files in folders the user allowed, after the user approves. The app sends the bytes itself.

Files are private by default. The site's allowed file types and maximum file size apply.

## Digests (scheduled summaries)

An **MCP Digest** emails a summary on a schedule without any AI model: pick the summary (`receivables_summary`, `overdue_purchase_orders`, `crm_pipeline`, `support_queue`, `hr_overview`, `stock_reorder`), its arguments as JSON, **Run As** (the summary uses that user's permissions and MCP access rules), Daily / Weekly (day) / Monthly (1st), recipients, and optionally a **Follow-up Playbook** the email names as the next step. The daily scheduler sends the digests that are due; **Send Now** sends one immediately. Every run is written to MCP Request Log (method `digest`) and to the digest's **Last Status**. Only System Managers can create digests. Outgoing email must be set up on the site.

## Scheduled agents

An **MCP Agent** is a playbook that runs unattended on a schedule **in your own AI client**, through this connector. The site calls no AI model and needs no API key: the client uses its own plan or key.

1. Create an **MCP Agent**: playbook and its arguments (JSON), **Run As** (the user the client is signed in as), **Email Report To**, and optionally **May Create Drafts**.
2. Copy the **Prompt for Your AI Client** (button **Copy Prompt**) into a scheduled task of any MCP client connected to this site as that user.
3. On each run the client calls `get_agent_task` (the playbook with its arguments and the unattended-run rules), works with the normal tools, then calls `save_agent_report`, which stores the report as an **MCP Agent Run** and emails it.

Ways to schedule it, for example:

- **Claude**: a scheduled routine in Claude Code (`/schedule`) with this site's connector, using your claude.ai plan.
- **Command-line clients from cron**, with this server configured in the client: `claude -p "<prompt>" --allowedTools "mcp__erp__*"` or `codex exec "<prompt>"`.
- **Other MCP harnesses and desktop apps**: add the connector and create a scheduled task with the prompt.

Unattended runs cannot answer approval prompts: allow this connector's tools in the client for that task. Only the agent's **Run As** user can fetch its task or save its report. The rules tell the model not to submit or cancel (and to stay read-only unless **May Create Drafts**), but the client runs outside the site: for a hard guarantee give **Run As** a user whose roles cannot submit, or set **Write Mode** to Drafts Only. Every tool call is checked and logged as for any MCP client.

## Read guarantees

- All reads go through Frappe permission checks as the signed-in user.
- Blocked doctypes, row caps and role restrictions from MCP Settings are enforced server side.
- With **Allow Write** off (the default) no tool creates, updates, submits, cancels or deletes anything.

## Write & actions

### Enabling

Open **MCP Settings**, section **Write Access**:

- **Allow Write**: master switch for every write tool and `run_action`. Off by default; while it is off they fail with "Write access is disabled in MCP Settings" and read tools work as before.
- **Write Mode**: **Drafts Only** lets the assistant create and edit drafts but refuses every submit and cancel during an MCP call, including those made by `run_action` or by ERPNext code it triggers; people post from ERPNext. **Full** (the default) allows them.
- **Max Document Amount**: refuse saving any document whose total (company currency: grand total, paid amount or total debit) is above this during an MCP call, whichever tool saved it. 0 = no limit.
- **Tag Documents Created via MCP**: documents created by `create_document`, `amend_document` or `run_action` with save get the tag **MCP**, so every list can be filtered by it. On by default.
- **Write Allowed Roles**: only users holding one of these roles may write through Claude. Left empty, every user allowed to use the connector may (still limited by their own Frappe permissions). Example: `Accounts User` to let only accountants post.
- **Write Blocked DocTypes**: readable by Claude but never created, changed, submitted, cancelled, amended or deleted through it. Seeded with the DocTypes that configure the system itself (System Settings, DocType, Custom Field, Property Setter, Role, Server Script, Client Script, Workflow, Print Format, Report, Notification, Workspace, Page, Custom HTML Block, File, ...). The read **Blocked DocTypes** apply to writes and actions too. `run_action` also refuses every function defined in the controller package of a blocked or write-blocked DocType (for example `frappe.custom.doctype.custom_field.*` while Custom Field is write-blocked).
- **Blocked Methods**: dotted paths `run_action` refuses, one per line; an entry ending in `.*` blocks a whole prefix. Seeded with users, roles and permissions, backups, data import/export, renaming, bulk update, scheduler and RQ jobs, System Settings, OAuth and this app, plus the generic dispatchers that would bypass these guards: `frappe.client.*`, `frappe.desk.form.*`, `frappe.handler.*`, `frappe.desk.reportview.*`, `frappe.share.*`, `frappe.desk.query_report.*`, `frappe.desk.treeview.get_all_nodes`, `frappe.model.mapper.map_docs`; query helpers that take a DocType inside their arguments (`frappe.desk.doctype.dashboard_chart.*`, `frappe.desk.doctype.number_card.*`, `frappe.desk.notifications.*`); and System Console, Recorder, two-factor, LDAP / S3 / Dropbox / Google Drive settings, `frappe.core.doctype.communication.email.make` and `frappe.email.*`. Use the document tools instead of `frappe.client`. Defaults are added once, like the blocked DocTypes; an entry you remove stays removed.

Every write runs as the signed-in user with Frappe's normal permission, validation and workflow checks: Claude can do what the user can do in the desk, and nothing more. The server never sets `ignore_permissions`, and documents returned by mapper actions are rebuilt without the flags the mapper set before they are saved.

### Examples

Create and submit a Journal Entry:

```text
create_document  doctype="Journal Entry"
                 values={"company": "Wind Power LLC", "posting_date": "2026-10-20",
                         "accounts": [{"account": "Bank - WP", "debit_in_account_currency": 100},
                                      {"account": "Cash - WP", "credit_in_account_currency": 100}]}
submit_document  doctype="Journal Entry" name="ACC-JV-2026-00001"
```

Make an invoice from a Sales Order, then take the payment. Mapper actions return a new unsaved document; `save=true` inserts it as a draft (with `values` you can change fields first):

```text
run_action  method="erpnext.selling.doctype.sales_order.sales_order.make_sales_invoice"
            args={"source_name": "SAL-ORD-2026-00001"} save=true
submit_document  doctype="Sales Invoice" name="ACC-SINV-2026-00001"
run_action  method="erpnext.accounts.doctype.payment_entry.payment_entry.get_payment_entry"
            args={"dt": "Sales Invoice", "dn": "ACC-SINV-2026-00001"} save=true
            values={"reference_no": "UTR-123", "reference_date": "2026-10-20"}
submit_document  doctype="Payment Entry" name="ACC-PAY-2026-00001"
```

Reconcile a bank transaction (what the Bank Reconciliation Tool does):

```text
run_action  method="erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool.get_linked_payments"
            args={"bank_transaction_name": "ACC-BTN-2026-00001",
                  "document_types": ["payment_entry", "journal_entry", "exact_match"],
                  "from_date": "2026-10-01", "to_date": "2026-10-31"}
run_action  method="erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool.reconcile_vouchers"
            args={"bank_transaction_name": "ACC-BTN-2026-00001",
                  "vouchers": "[{\"payment_doctype\": \"Payment Entry\", \"payment_name\": \"ACC-PAY-2026-00001\", \"amount\": 275}]"}
```

`list_actions doctype="Sales Order"` shows the buttons a DocType offers (module functions are run with `method=`, document methods with `doctype` + `name` + `doc_method`). `run_action` returns `{"result", "messages"}`, where `messages` are the alerts the action showed.

### Audit

Every write tool and `run_action` call is written to **MCP Request Log** (whatever **Log Requests** says), with the action method, arguments, result and status, including failed attempts (one row per call). In the logged arguments, Password fields of `values` are dropped and the values of keys that look like secrets (`password`, `secret`, `token`, `api_key`, `private_key`, also inside JSON-string arguments) are replaced by `<redacted>`; a secret passed under any other key name is logged as given. The changed document also gets a timeline comment such as "Submitted via Claude (MCP) by jane@example.com" (not for deletions). A failed call is rolled back to the state before it.

### Risks

- Claude's mistakes become real postings: ledger entries, stock movements, invoices, payments. Keep **Allow Write** off where you only want questions answered, restrict **Write Allowed Roles**, and leave claude.ai's per-tool approval on for write tools.
- Corrections work as in the desk: cancel the document and amend it (`cancel_document`, `amend_document`), or create a reversing entry. Deleting is only possible for drafts and cancelled documents your role may delete.
- Some whitelisted ERPNext / app functions check fewer permissions than the document tools, or commit the transaction themselves. They are just as reachable from the desk and REST API by the same user, so the connector adds no new exposure, but review **Blocked Methods** for functions you do not want Claude to run.
- `run_action` keeps blocked DocTypes out of module functions on a best-effort basis: it scans the arguments (also nested and JSON-string ones) for DocType-like keys such as `doctype`, `document_type`, `reference_doctype`, `parenttype`, and checks dispatcher arguments (`method`, `query`, `cmd`, `tree_method`). A function that takes a DocType under another argument name is not caught: add module paths that reach sensitive data to **Blocked Methods**.
- If a write call times out or returns nothing, the change may still have been made: search for the document before retrying (Claude is told to do so).
- Review **MCP Request Log** and the document timelines regularly.

## Audit log

When **Log requests** is ticked in MCP Settings, **MCP Request Log** stores every `tools/call` (user, tool, arguments with secret-like keys redacted, status, row count, duration, error; write tools and `run_action` keep the single row they always write) and every denied request from a signed-in user (connector disabled, role not allowed, website user). Other MCP methods (`initialize`, `tools/list`, pings) and unauthenticated requests are not logged. The log is registered in Log Settings with 30-day retention, so old entries are cleared automatically by the Log Settings scheduled job.

## Revoking access

- One user: delete their rows in **OAuth Bearer Token** (and remove the role from Allowed roles if needed).
- A client: dynamic registrations are **OAuth Client** records named `<client_name> (MCP)` (for example "Claude (MCP)"). Delete that client's **OAuth Bearer Token** and **OAuth Authorization Code** rows first, then the OAuth Client itself; deleting only the tokens already cuts off access.
- Everything: untick **Enabled** in MCP Settings.

## Security model

- Authentication is Frappe OAuth 2.0 (authorization code with PKCE). Dynamic Client Registration only accepts redirect URIs on the allowlist and is rate limited (10 per hour per IP, 50 per day globally).
- Authorisation is the user's own Frappe permissions plus the MCP Settings roles and blocked doctypes.
- The bearer token has scope `all`. **Allow Write** applies to the MCP tools only: the same token can call the normal Frappe REST API as that user. Treat connector tokens as full user credentials and revoke them when no longer needed.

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
- Submitting, cancelling or deleting a document whose child rows reference a blocked DocType (a Dynamic Link or reference field) is refused, like reading it.
- `get_document` and `run_action` refuse results larger than 256 KB (as JSON); narrow the request. A `run_action` refused this way is rolled back.

## Production checklist

- [ ] Site on HTTPS with `host_name` set to the public URL.
- [ ] OAuth Provider Settings: Skip Authorization = Force.
- [ ] MCP Settings: reviewed blocked doctypes, allowed roles and max rows.
- [ ] Write access: **Allow Write** off, or on with **Write Allowed Roles**, **Write Blocked DocTypes** and **Blocked Methods** reviewed. Consider **Write Mode** = Drafts Only and a **Max Document Amount** while people get used to it.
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

CI (`.github/workflows/ci.yml`) installs ERPNext `version-15` and the app on Frappe `version-15`, runs `erpnext.setup.utils.before_tests`, and runs the unit tests (including the ERPNext end-to-end flows, which are skipped on sites without ERPNext) on every push to `main` and on pull requests.

## License

MIT
