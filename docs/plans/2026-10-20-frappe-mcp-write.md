# Frappe MCP Write & Actions Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let Claude create/edit/submit/cancel/amend/delete any document and run any whitelisted UI action, limited only by the user's Frappe permissions.

**Architecture:** New `write_tools.py` (document lifecycle) and `actions.py` (discovery + whitelisted-method execution) register tools into the existing `tools.TOOLS` registry; shared guards (`allow_write`, write roles, blocked methods) and audit (`audit.py`) sit beside the existing read guards. The MCP endpoint is unchanged except for per-tool annotations.

**Tech Stack:** Frappe v15 (Python 3.10+), ERPNext v15 optional, FrappeTestCase.

**Spec:** `docs/specs/2026-10-20-frappe-mcp-write-design.md` (binding) — builds on `docs/specs/2026-10-16-frappe-mcp-design.md`.

## Global Constraints

- Frappe v15; app must still install and pass on a Frappe-only site (ERPNext tests skip when `erpnext` is not installed).
- `allow_write` default **0**; write tools and `run_action` refuse with ToolError "Write access is disabled in MCP Settings" when off.
- Never `ignore_permissions` / `frappe.flags.ignore_permissions` in any tool path (audit log insert is the only exception, as today).
- Write tool annotations: `readOnlyHint: false`, `destructiveHint: true`, `idempotentHint: false`; read tools keep `readOnlyHint: true`.
- Blocked doctypes apply to every write tool, `list_actions`, and document-method `run_action`.
- Blocked-method defaults exactly as spec §5; entries ending in `.*` are prefix matches, others exact.
- Validation-type errors return Frappe's message text (HTML stripped) with `isError: true`; unexpected exceptions stay generic.
- Every write/action call is logged to MCP Request Log regardless of `log_requests`; timeline Comment "<Action> via Claude (MCP) by <user>" for create/update/submit/cancel/amend and document-method actions.
- Python style: tabs; no new pip deps; version becomes `0.2.0`.

## Review Focus

1. **Case/whitespace doctype or method names** (e.g. `journal entry`, `FRAPPE.CLIENT.SAVE`) must be refused exactly like the read tools — pin in Task 2 and Task 3 tests.
2. **`update_document` on a submitted doc** must only touch `allow_on_submit` fields and refuse others with a clear message — pin in Task 2.
3. **Child-table rows in `create_document`/`update_document`** that target a blocked or Password field must be refused/stripped — pin in Task 2.
4. **`run_action` on a document method that is not whitelisted** (plain Python method like `validate`, `on_submit`, `db_set`) must be refused — pin in Task 3.
5. **Stale write** (document modified since Claude read it) surfaces `TimestampMismatchError` message instead of overwriting — pin in Task 2.

---

### Task 1: Write settings, guards, audit

**Files:**
- Modify: `frappe_mcp/frappe_mcp/doctype/mcp_settings/mcp_settings.json` (add `allow_write` Check default 0, `write_allowed_roles` Table → existing child `MCP Allowed Role`, `blocked_methods` Small Text, hidden read-only `seeded_blocked_methods` Small Text; bump `modified`)
- Modify: `frappe_mcp/settings.py` (add `DEFAULT_BLOCKED_METHODS` list — spec §5 verbatim)
- Modify: `frappe_mcp/install.py` (seed blocked methods once, same rule as `seeded_blocked_defaults`)
- Modify: `frappe_mcp/guards.py`
- Create: `frappe_mcp/audit.py`
- Test: `frappe_mcp/tests/test_write_guards.py`

**Interfaces:**
- Produces:
  - `guards.check_write_access() -> None` — raises ToolError when `allow_write` is 0 or the user lacks every role in `write_allowed_roles` (non-empty list); Administrator bypasses only the role list, not the switch.
  - `guards.check_method(dotted: str) -> str` — returns the method path if it is a string matching `^[A-Za-z_][\w.]*$`, resolves (`frappe.get_attr`) to a callable that `frappe.is_whitelisted` accepts, and is not blocked (exact or `prefix.*`, case-sensitive on canonical path); otherwise ToolError.
  - `guards.is_method_blocked(dotted: str) -> bool`
  - `audit.log_write(tool: str, doctype: str|None, name: str|None, method: str|None, args: dict, result: dict|None, status: str, error: str|None = None) -> None` (inserts MCP Request Log, never raises)
  - `audit.comment(doc, action: str) -> None` — adds Info Comment "`{action} via Claude (MCP) by {frappe.session.user}`" (never raises)

- [ ] **Step 1: Write failing tests** `test_write_guards.py`: `test_write_disabled_by_default` (fresh settings → `check_write_access` raises "Write access is disabled in MCP Settings"); `test_write_roles` (restricted role list, user without role → ToolError, with role → passes); `test_method_blocked_exact_and_prefix` (`frappe.client.save` blocked via `frappe.client.*`; `frappe.desk.reportview.delete_items` blocked exact); `test_method_not_whitelisted` (`frappe.utils.now` refused "not an allowed action"); `test_method_bad_syntax` (`"frappe.client.save; drop"` refused); `test_blocked_methods_seeded_once` (admin removes one default → not re-added on next `ensure_defaults`); `test_audit_log_and_comment` (log row with status Success; Comment content `"Submitted via Claude (MCP) by Administrator"` on a ToDo).
- [ ] **Step 2: Run** `bench --site extra.test run-tests --app frappe_mcp --module frappe_mcp.tests.test_write_guards` → FAIL (ImportError / missing field).
- [ ] **Step 3: Implement** the fields, seeding, guards and `audit.py` per Interfaces; `bench --site extra.test migrate`.
- [ ] **Step 4: Run** the module → PASS; run full suite → all OK.
- [ ] **Step 5: Commit** `"Write settings, method guards and audit helpers"`.

### Task 2: Document lifecycle tools

**Files:**
- Create: `frappe_mcp/write_tools.py`
- Modify: `frappe_mcp/tools.py` (merge `write_tools.WRITE_TOOLS` into `TOOLS`; add per-tool `annotations` to registry entries; `call_tool` maps Frappe validation-type errors to ToolError with stripped message + `frappe.message_log` text)
- Modify: `frappe_mcp/api.py` (`tools/list` uses each tool's own annotations instead of a fixed readOnlyHint)
- Test: `frappe_mcp/tests/test_write_tools.py`

**Interfaces:**
- Consumes: Task 1 guards/audit; existing `guards.check_doctype`, `strip_secrets`, `validate_fields`.
- Produces tools (keyword-only params matching schemas): `create_document(*, doctype, values)`, `update_document(*, doctype, name, values, child_tables_mode="replace")`, `submit_document(*, doctype, name)`, `cancel_document(*, doctype, name)`, `amend_document(*, doctype, name, values=None)`, `delete_document(*, doctype, name)`, `get_new_document_defaults(*, doctype)`. Each write tool returns `{"doctype", "name", "docstatus", "modified", "doc": <stripped as_dict>}` (delete returns `{"doctype","name","deleted": true}`).
- Rules: every write tool calls `check_write_access()` then `check_doctype(doctype, ptype)` with ptype create/write/submit/cancel/amend/delete; `values` keys validated against meta (child-table lists validated against child meta, Password and blocked-child fields refused); `update_document` on docstatus 1 accepts only `allow_on_submit` fields; optional `values["modified"]` passed through so Frappe's timestamp check applies; audit log + comment on every success and log on failure.

- [ ] **Step 1: Write failing tests** (ToDo/Note/Contact for Frappe-only; set `allow_write=1` in setUp): create→update→delete ToDo; `test_submit_cancel_amend` using a minimal submittable test DocType created in setUpClass (module "Frappe Mcp", custom=1, is_submittable=1, one Data field) — submit → cancel → amend gives `<name>-1` draft; permission tests with a role lacking create/write/submit/cancel/delete → isError messages contain "No permission"; `test_update_submitted_non_allow_on_submit_refused`; `test_child_table_password_field_refused`; `test_case_variant_doctype_refused` ("todo"); `test_timestamp_mismatch_message` (pass stale `modified`); `test_validation_message_surfaces` (missing mandatory → message mentions the field label); `test_tools_list_annotations` (write tools destructiveHint true, read tools readOnlyHint true).
- [ ] **Step 2: Run** module → FAIL.
- [ ] **Step 3: Implement** per Interfaces.
- [ ] **Step 4: Run** module → PASS; full suite OK.
- [ ] **Step 5: Commit** `"Document lifecycle write tools"`.

### Task 3: Action discovery and execution

**Files:**
- Create: `frappe_mcp/actions.py`
- Modify: `frappe_mcp/tools.py` (register `list_actions`, `run_action`)
- Test: `frappe_mcp/tests/test_actions.py`

**Interfaces:**
- Consumes: Task 1 `check_write_access`, `check_method`, `audit`; `check_doctype`.
- Produces:
  - `list_actions(*, doctype) -> {"doctype", "actions": [{"name", "kind": "module"|"document", "method", "parameters": [{"name","required","default"}], "description", "http_methods"}]}` — module functions from the doctype's controller module that are in `frappe.whitelisted`, plus whitelisted methods of the controller class; blocked methods filtered; parameters from `inspect.signature` (skip `self`, `*args`, `**kwargs`; defaults only when JSON-serialisable).
  - `run_action(*, method=None, doctype=None, name=None, doc_method=None, args=None)` — exactly one form: module (`method`) or document (`doctype`+`name`+`doc_method`). Module: `check_write_access()`, `check_method(method)`, call `frappe.call(fn, **args)`. Document: `check_write_access()`, `check_doctype(doctype, "read")`, load doc, `doc.has_permission("read")`, method must be whitelisted on the class and not blocked (`<module path>.<Class>.<method>` checked against blocked list), call `doc.run_method(doc_method, **args)` the same way `frappe.handler.run_doc_method` does; result JSON round-tripped and Documents returned as stripped dicts; audit log always, timeline comment for document form.
- [ ] **Step 1: Write failing tests**: `test_list_actions_finds_module_and_document_methods` (pick a Frappe core doctype whose controller module has a whitelisted function and the class a whitelisted method — implementer locates one in frappe source, e.g. Contact / ToDo / File / Communication, and asserts both kinds appear); `test_list_actions_blocked_filtered` (block a found method → absent); `test_run_action_module` (call a harmless whitelisted Frappe method returning data, e.g. `frappe.client.get_count` is blocked → assert refused; use another such as `frappe.desk.search.search_link` → result list); `test_run_action_document_method_not_whitelisted_refused` (`doc_method="db_set"` / `"validate"`); `test_run_action_requires_allow_write`; `test_run_action_case_variant_method_refused`; `test_run_action_audit_logged`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS; full suite OK.
- [ ] **Step 5: Commit** `"Action discovery and whitelisted action execution"`.

### Task 4: ERPNext end-to-end, CI, README, release

**Files:**
- Create: `frappe_mcp/tests/test_erpnext_flows.py` (class decorated `@unittest.skipUnless("erpnext" in frappe.get_installed_apps(), ...)`)
- Modify: `.github/workflows/ci.yml` (get-app erpnext version-15, install erpnext before frappe_mcp, `erpnext.setup.utils.before_tests`)
- Modify: `README.md` (Write & actions section: enabling `allow_write`, write roles, blocked methods, examples: "create and submit a JE", "make invoice from SO", "reconcile bank transaction"; risks per spec §9)
- Modify: `frappe_mcp/__init__.py` (`__version__ = "0.2.0"`)

**Interfaces:** Consumes Tasks 2–3 tools via `tools.call_tool`.

- [ ] **Step 1: Write tests** using the test company from `before_tests`: `test_journal_entry_lifecycle` (create 2-row JE debit=credit=100 → submit → GL Entry rows exist → cancel → amend draft); `test_sales_order_to_invoice_to_payment` (create+submit SO for a test item/customer → `run_action` `erpnext.selling.doctype.sales_order.sales_order.make_sales_invoice` → `create_document` from returned dict → submit → `run_action` `erpnext.accounts.doctype.payment_entry.payment_entry.get_payment_entry` with dt/dn → create → submit → invoice outstanding 0); `test_bank_reconciliation` (create Bank Account + Bank Transaction + matching Payment Entry → `run_action` `erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool.get_linked_payments` finds it → `reconcile_vouchers` → Bank Transaction status Reconciled) — implementer confirms exact v15 signatures in erpnext source.
- [ ] **Step 2: Run** on extra.test → PASS (fix tools, not tests, if a real gap appears).
- [ ] **Step 3:** CI + README + version; run full suite.
- [ ] **Step 4: Commit** `"ERPNext end-to-end write flows, CI with ERPNext, README, v0.2.0"`.
