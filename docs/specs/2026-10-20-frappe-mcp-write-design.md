# Frappe MCP — Write & Actions (v0.2.0) design

**Date:** 2026-10-20 · **Builds on:** `2026-10-16-frappe-mcp-design.md` (v0.1.0, read-only) · **Target:** Frappe v15, ERPNext optional

## 1. Goal (as agreed)

Users can do through Claude **everything they can do in the Frappe/ERPNext UI**: create, edit, submit, cancel, amend and delete any document, and trigger any UI action / button (e.g. *Make Sales Invoice*, *Make Payment Entry*, bank reconciliation, payment reconciliation), **limited only by the user's own ERPNext permissions**.

- Decision: **full autonomy (option C)** — no chat confirmation step is enforced by the server; Frappe permissions are the boundary.
- Decision: **approach A** — generic document tools + a generic "UI action" tool with automatic action discovery.
- Generic: works on any Frappe/ERPNext site; write can be switched off (read-only installs stay read-only).

## 2. Non-goals (v0.2.0)

File upload/attachments, print/PDF generation, sending emails, realtime/background job orchestration, hand-written per-module tools.

## 3. New tools

All write tools carry MCP annotations `readOnlyHint: false`, `destructiveHint: true`, `idempotentHint: false` so claude.ai asks the user to allow them (user may choose "always allow").

| Tool | Input | Behaviour | Frappe permission |
|---|---|---|---|
| `create_document` | `doctype`, `values` (object incl. child table rows as lists) | `frappe.get_doc({...})`, `.insert()`; returns name, docstatus, key fields | create (+ insert validations) |
| `update_document` | `doctype`, `name`, `values`, `child_tables_mode?` (`replace` \| `append`, default `replace`) | Draft: set fields / child tables, `.save()`. Submitted: only `allow_on_submit` fields, `.save()` | write |
| `submit_document` | `doctype`, `name` | `doc.submit()` | submit |
| `cancel_document` | `doctype`, `name` | `doc.cancel()` | cancel |
| `amend_document` | `doctype`, `name`, `values?` | copy of a cancelled doc with `amended_from`, inserted as draft | amend + create |
| `delete_document` | `doctype`, `name` | `frappe.delete_doc` (Frappe forbids deleting submitted docs) | delete |
| `get_new_document_defaults` | `doctype` | defaults a new doc would get (`frappe.new_doc(...).as_dict()`), to help Claude fill required fields | create |
| `list_actions` | `doctype` | discovered whitelisted actions for the doctype (see §4): name, kind (`module` / `document`), parameters, docstring first line, http methods | read |
| `run_action` | `method` (dotted path) **or** `doctype`+`name`+`doc_method`, plus `args` (object) | runs the whitelisted function / document method as the user and returns its JSON-serialisable result (mapper results are returned as unsaved document dicts, which Claude then saves with `create_document`) | Frappe whitelist + the method's own checks; document methods require read on the doc, as `frappe.handler.run_doc_method` does |

Existing 8 read tools are unchanged.

## 4. Action discovery (`list_actions`)

1. Validate the doctype (existing guards: exact name, not blocked, not virtual, read permission).
2. Import the doctype's controller module (`frappe.get_doctype_module` / `load_doctype_module`).
3. **Module actions:** functions defined in that module that are in `frappe.whitelisted`, plus whitelisted functions in `<app>.<module>.doctype.<dt>.<dt>` and its `*_dashboard`-free siblings only (no crawling of the whole app).
4. **Document actions:** methods on the controller class that are whitelisted (`frappe.is_whitelisted` / `frappe.whitelisted` membership of the underlying function).
5. Return parameters from `inspect.signature` (names, required/optional, defaults when JSON-safe) and the first docstring line.
6. Filter out blocked methods (§5).

`run_action` is **not** limited to discovered actions: any whitelisted method may be called (e.g. `erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool.reconcile_vouchers`) — discovery is a help, the whitelist is the gate.

## 5. Safety configuration (MCP Settings additions)

- `allow_write` (Check, **default 0**) — master switch; when off all write tools and `run_action` return a tool error "Write access is disabled in MCP Settings". Read tools unaffected.
- `write_allowed_roles` (Table → Role) — empty = any user allowed to use MCP (still subject to Frappe permissions).
- `blocked_methods` (Small Text, one dotted path or prefix ending in `.*` per line). Defaults seeded once (same seeding rule as blocked doctypes):
  - `frappe.client.*` (generic doc tools exist; avoids bypassing our guards)
  - `frappe.core.doctype.user.*`, `frappe.core.doctype.role.*`, `frappe.core.doctype.user_permission.*`, `frappe.core.page.permission_manager.*`, `frappe.permissions.*`
  - `frappe.utils.backups.*`, `frappe.desk.page.backups.*`, `frappe.core.doctype.data_import.*`, `frappe.core.doctype.data_export.*`
  - `frappe.desk.reportview.delete_items`, `frappe.model.rename_doc.*`, `frappe.desk.doctype.bulk_update.*`
  - `frappe.installer.*`, `frappe.utils.scheduler.*`, `frappe.core.doctype.rq_job.*`, `frappe.core.doctype.system_settings.*`
  - `frappe.integrations.oauth2.*`, `frappe_mcp.*`
- **Blocked doctypes** (existing list) also apply to every write tool, `list_actions` and to `run_action` document methods.
- `run_action` rejects `allow_guest`-only semantics: the call always runs as the signed-in user; methods restricted by `methods=[...]` to GET-only are still callable (they are reads).
- Never `ignore_permissions`, never `frappe.flags.ignore_permissions`.

## 6. Execution, transactions, errors

- Each `tools/call` runs inside the request transaction; any exception rolls the whole call back (Frappe request semantics). `run_action` that commits internally (some ERPNext methods call `frappe.db.commit()`) is accepted as Frappe behaviour.
- Validation errors (`frappe.ValidationError` and subclasses, `MandatoryError`, `LinkValidationError`, `DuplicateEntryError`, `TimestampMismatchError`, `PermissionError`) → tool result `isError: true` with Frappe's message text (HTML stripped), so Claude can correct and retry. `frappe.message_log` messages are appended.
- Unexpected exceptions → generic "Internal error while running <tool>", logged to Error Log (existing behaviour).
- Results are JSON-serialised via `frappe.as_json` round-trip; Password fields stripped (existing `strip_secrets`).

## 7. Audit

- Every write tool and `run_action` call is logged to **MCP Request Log** (always, regardless of `log_requests`, when it changed or attempted to change data) with: tool, doctype, document name, method, arguments (truncated), result name/docstatus, status.
- A timeline Comment on the affected document: "<Action> via Claude (MCP) by <user>" (Comment type `Info`), for create/update/submit/cancel/amend and for `run_action` document methods. Skipped for delete.

## 8. Testing

- Unit tests per tool: permitted user succeeds; user without the specific permission (create/write/submit/cancel/delete) gets an error; blocked doctype; blocked method (exact and prefix); `allow_write` off; `write_allowed_roles` restriction; audit log + timeline comment written; validation error surfaces message.
- `list_actions` discovers a known whitelisted module function and a document method on a core doctype (Frappe-only, e.g. ToDo / Contact / a test doctype).
- ERPNext end-to-end (skipped when ERPNext isn't installed; CI installs ERPNext version-15): JE create → submit → cancel → amend; Sales Order → `run_action` make_sales_invoice → create → submit → `get_payment_entry` → create → submit; Bank Transaction → matching vouchers → `reconcile_vouchers`.
- Live: from claude.ai create and submit a Journal Entry on a test company.

## 9. Risks

- LLM mistakes become real postings (accepted by the user: option C). Mitigations: Frappe permissions, `allow_write` switch, claude.ai per-tool approval, audit log + timeline comments, cancel/amend available.
- Some whitelisted methods may not check permissions themselves; they are equally reachable from the UI/REST by the same user, so MCP adds no new exposure. The blocked-methods list covers the high-impact system ones.
- `frappe.whitelisted` only contains imported modules; discovery imports the doctype module first.
