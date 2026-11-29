"""Starter playbooks seeded into MCP Playbook by install.ensure_defaults (each once; a playbook the
admin deletes is not re-added). Admins edit the instructions to add their company rules."""

DEFAULT_PLAYBOOKS = [
	{
		"playbook_name": "ar_follow_up",
		"title": "AR Follow-up",
		"department": "Accounts",
		"required_doctype": "Sales Invoice",
		"description": "Review overdue customer invoices by age and draft payment reminder emails for the top customers.",
		"arguments": [
			{"argument_name": "company", "description": "Company name (optional)"},
			{
				"argument_name": "min_days_overdue",
				"description": "Only invoices at least this many days late, default 1",
			},
		],
		"instructions": """# AR follow-up

Inputs: company = {{ company }}; minimum days overdue = {{ min_days_overdue }}.

1. Call `receivables_summary` (pass company when specified; min_days_overdue defaults to 1).
2. Show a table, largest overdue first: customer, currency, overdue, 1-30, 31-60, 61-90, over 90, oldest overdue invoice, days late. Add the totals per currency.
3. For the top 10 customers, check context before writing:
   - payments received in the last 30 days (`search_documents` on Payment Entry, party = customer, docstatus = 1);
   - the customer's email (`get_document` on Customer: email_id, or its primary Contact).
4. Draft one reminder email per customer, listing the overdue invoices (number, date, due date, outstanding). Tone by oldest bucket:
   - 1-30 days: friendly reminder;
   - 31-60 days: firm, ask for a payment date;
   - 61-90 days: escalation, mention the account manager;
   - over 90 days: final notice; flag the customer to me for a credit hold decision.
5. Do not send emails or change any document. Give me the drafts and a short list of customers that need a call or a credit hold.

## Company rules
- (Edit in MCP Playbook: credit hold policy, who signs reminders, CC address, payment details to include.)
""",
	},
	{
		"playbook_name": "po_chase",
		"title": "Supplier PO Chase",
		"department": "Procurement",
		"required_doctype": "Purchase Order",
		"description": "Find purchase orders past their required-by date that are not fully received and draft supplier follow-ups.",
		"arguments": [
			{"argument_name": "company", "description": "Company name (optional)"},
			{"argument_name": "supplier", "description": "Only this supplier (optional)"},
			{
				"argument_name": "min_days_late",
				"description": "Only orders at least this many days late, default 1",
			},
		],
		"instructions": """# Supplier PO chase

Inputs: company = {{ company }}; supplier = {{ supplier }}; minimum days late = {{ min_days_late }}.

1. Call `overdue_purchase_orders` with the inputs that are specified.
2. For the 15 latest-due orders, call `get_document` on the Purchase Order and list the pending lines: item, ordered qty, received qty, pending qty, line schedule date.
3. Show a table grouped by supplier: PO, required by, days late, pending items, PO value. Mark orders more than 30 days late as critical.
4. Draft one follow-up email per supplier covering all their late orders: PO numbers, pending items and quantities, original required-by dates; ask for a confirmed dispatch date and tracking details.
5. Do not change any document. If I give you new dates from the supplier, offer to update the Purchase Order schedule dates and wait for my confirmation.

## Company rules
- (Edit in MCP Playbook: escalation contacts, penalty clauses, which suppliers are critical.)
""",
	},
	{
		"playbook_name": "customer_overview",
		"title": "Customer Overview",
		"department": "Sales",
		"required_doctype": "Customer",
		"description": "One-page view of a customer: recent orders, open quotations, unpaid invoices and suggested next actions.",
		"arguments": [
			{"argument_name": "customer", "description": "Customer name or ID", "required": 1},
		],
		"instructions": """# Customer overview: {{ customer }}

1. Find the customer (`search_documents` on Customer, matching name or customer_name) and `get_document` it: group, territory, credit limit, payment terms, primary contact.
2. Sales: `aggregate` the sum of base_grand_total on submitted Sales Invoices for this customer for the last 12 months and for the 12 months before (filter on posting_date); list the last 5 Sales Orders with status.
3. Open quotations (Quotation, docstatus 0 or 1, status Open) and open opportunities if the Opportunity DocType is available.
4. Money: `receivables_summary` for this customer.
5. Write a one-page summary: who they are, buying trend, open pipeline, what they owe, risks (overdue, credit limit), and three suggested next actions.

Read only: do not change any document.
""",
	},
	{
		"playbook_name": "team_leave_overview",
		"title": "Team Leave Overview",
		"department": "HR",
		"required_doctype": "Leave Application",
		"description": "Who is on leave in a date range, and which leave applications are waiting for approval.",
		"arguments": [
			{"argument_name": "from_date", "description": "YYYY-MM-DD, default today"},
			{"argument_name": "to_date", "description": "YYYY-MM-DD, default 7 days after from_date"},
			{"argument_name": "department", "description": "Department (optional)"},
		],
		"instructions": """# Team leave overview

Inputs: from = {{ from_date }}; to = {{ to_date }}; department = {{ department }}. Use today and today + 7 days when not specified.

1. `search_documents` on Leave Application where from_date <= to and to_date >= from (and department when specified), fields: employee_name, department, leave_type, from_date, to_date, total_leave_days, status, leave_approver.
2. Show approved leave as a day-by-day table (who is out each day), then pending applications (status Open) with their approver.
3. Flag days where a department has more than one person out.

Read only: do not approve, reject or change anything.
""",
	},
	{
		"playbook_name": "supplier_invoice_entry",
		"title": "Supplier Invoice Entry",
		"department": "Accounts",
		"required_doctype": "Purchase Invoice",
		"description": "Read a supplier invoice (PDF, scan or image) and prepare a draft Purchase Invoice from its Purchase Order, then three-way match it.",
		"arguments": [
			{
				"argument_name": "doctype",
				"description": "Document the invoice file is attached to, e.g. Purchase Order",
			},
			{"argument_name": "name", "description": "That document's ID"},
		],
		"instructions": """# Supplier invoice entry

Invoice file attached to: {{ doctype }} {{ name }}. If the user attached the invoice in this chat instead, read it from there.

1. `list_attachments` on that document, then `read_attachment` on the invoice file. Scanned PDFs come back as page images: read them carefully.
2. Extract: supplier, invoice number, invoice date, due date, currency, each line (description, qty, rate, amount), taxes and grand total. Show them as a table and point out anything unreadable.
3. Find the Purchase Order: the one the file is attached to, or `search_documents` on Purchase Order for this supplier with docstatus 1 and per_billed < 100. Ask me if more than one fits.
4. Check for a duplicate: `search_documents` on Purchase Invoice with supplier and bill_no = the invoice number. Stop and tell me if one exists.
5. Create the draft from the order: `run_action` with method `erpnext.buying.doctype.purchase_order.purchase_order.make_purchase_invoice`, args {"source_name": "<PO>"}, save true, and values bill_no, bill_date, due_date, plus qty/rate per line where the invoice differs (keep the PO lines; drop lines the supplier did not bill).
6. Run `three_way_match` on the new draft and report each line's issues next to the invoice figures.
7. Leave it as a draft. Do not submit; tell me what a person should check before posting.

## Company rules
- (Edit in MCP Playbook: rate tolerance, who approves mismatches, expense accounts for non-PO invoices.)
""",
	},
	{
		"playbook_name": "bill_entry",
		"title": "Bill Entry with Missing Masters",
		"department": "Accounts",
		"required_doctype": "Purchase Invoice",
		"description": "Enter any supplier bill (with or without a Purchase Order): find or create the supplier and each item the right way (stock, service or fixed asset, with the right expense account), then prepare a draft Purchase Invoice.",
		"arguments": [
			{
				"argument_name": "file",
				"description": "Where the bill is: attached in this chat, or 'DocType ID' it is attached to",
			},
		],
		"instructions": """# Bill entry with missing masters

Bill: {{ file }}.

1. Read the bill (read_attachment when it is attached to a document). Extract supplier name, tax number (GSTIN / VAT / TRN), address, bill number and date, due date, currency, every line (description, the supplier's item code, qty, unit, rate, amount, tax), and totals. Show them as a table; flag anything unreadable.
2. `match_masters` with party_type Supplier, the supplier, and all lines in ONE call.
3. Duplicate check: `search_documents` on Purchase Invoice with supplier and bill_no. Stop if one exists.
4. Supplier missing: `master_setup_options` for Supplier. Propose the new supplier (name, group, type, tax number in the right field, country rules from tax_rules) and its billing Address. Create only after I say yes.
5. Items 'similar': ask me whether each candidate is the same item. Items 'missing': call `master_setup_options` for Item once, then for each line decide stock, service or fixed asset with a one-line reason, and propose: item code and name, item group, unit, HSN/SAC when the country needs it, and
   - stock: default warehouse in item_defaults;
   - service: ASK me which expense account it books to (list the likely ones from the options; do not silently use the default) and put it in item_defaults for the company;
   - fixed asset: ASK me the asset category.
   Show all new items in one table and create them only after I confirm. Add the supplier's item code to supplier_items so the next bill matches.
6. If a Purchase Order is open for this supplier (docstatus 1, per_billed < 100), make the invoice from it with `run_action` (make_purchase_invoice) and adjust lines; otherwise `create_document` Purchase Invoice with supplier, bill_no, bill_date, due_date, posting_date = bill date, items (item_code, qty, rate, and expense_account for service lines), and the tax template that fits the supplier and country.
7. Compare the draft's totals and taxes with the bill and show any difference. Leave it as a draft; tell me what to check before submitting.

## Company rules
- (Edit in MCP Playbook: capitalisation limit for fixed assets, who approves new suppliers, default expense accounts by type of service.)
""",
	},
	{
		"playbook_name": "supplier_quote_comparison",
		"title": "Supplier Quote Comparison",
		"department": "Procurement",
		"required_doctype": "Supplier Quotation",
		"description": "Compare the supplier quotations for a Request for Quotation or Material Request and recommend a supplier per item.",
		"arguments": [
			{"argument_name": "request_for_quotation", "description": "Request for Quotation ID (optional)"},
			{"argument_name": "material_request", "description": "Material Request ID (optional)"},
		],
		"instructions": """# Supplier quote comparison

Inputs: request for quotation = {{ request_for_quotation }}; material request = {{ material_request }}. Ask for one if both are not specified.

1. `compare_supplier_quotations` with the specified input.
2. Per item, show a table: supplier, rate, rate in company currency, lead time, valid till; mark the cheapest.
3. For the two cheapest suppliers, check their record: `overdue_purchase_orders` for that supplier (late deliveries) and recent Purchase Orders.
4. Recommend one supplier per item (or one for all, when the total is close), weighing price, lead time and delivery record, and say why in one line each.
5. Do not create purchase orders. If I accept, offer to create the draft Purchase Order from the chosen Supplier Quotation and wait for my confirmation.

## Company rules
- (Edit in MCP Playbook: preferred suppliers, minimum number of quotes, approval limits.)
""",
	},
	{
		"playbook_name": "crm_follow_up",
		"title": "CRM Follow-up",
		"department": "CRM",
		"required_doctype": "Opportunity",
		"description": "Review the lead and opportunity pipeline, find what is stuck or overdue, and draft follow-ups.",
		"arguments": [
			{"argument_name": "owner", "description": "Only this salesperson's user ID (optional)"},
			{
				"argument_name": "stale_days",
				"description": "Idle days before an opportunity counts as stale, default 14",
			},
		],
		"instructions": """# CRM follow-up

Inputs: owner = {{ owner }}; stale after = {{ stale_days }} days.

1. `crm_pipeline` with the inputs that are specified.
2. Summarise the pipeline: open opportunities by stage with amount and weighted amount.
3. List what needs action, most valuable first:
   - opportunities past their expected closing date (ask: update the date or mark lost?);
   - idle opportunities;
   - leads not contacted yet, oldest first.
4. For the top 10, look at the latest context (`get_document`; Communication and ToDo for that document if you can read them) and draft a short follow-up email or call note each.
5. Do not change any record. Offer to update expected closing dates, sales stages or lead status one by one, and wait for my confirmation each time.

## Company rules
- (Edit in MCP Playbook: follow-up cadence, when to mark an opportunity lost, lead assignment rules.)
""",
	},
	{
		"playbook_name": "helpdesk_triage",
		"title": "Helpdesk Triage",
		"department": "Support",
		"required_doctype": None,
		"description": "Triage the open ticket queue: SLA breaches and risks, unassigned tickets and first responses, with draft replies.",
		"arguments": [
			{
				"argument_name": "team",
				"description": "Helpdesk team, or issue type for ERPNext Issue (optional)",
			},
			{"argument_name": "assigned_to", "description": "Only this agent's tickets, user ID (optional)"},
		],
		"instructions": """# Helpdesk triage

Inputs: team = {{ team }}; agent = {{ assigned_to }}.

1. `support_queue` with the inputs that are specified. Note which DocType it used (HD Ticket or Issue).
2. Summarise the queue: open tickets by status and priority.
3. Work through, in this order: SLA breached, SLA at risk, awaiting first response, unassigned. For each ticket, `get_document` it and read the latest messages (Communication for that ticket, if you can read it).
4. For each ticket give one line: what the customer needs, suggested priority, suggested team or agent, and the next action.
5. Draft replies for tickets awaiting a first response, in a friendly and specific tone; put known fixes first. If the same problem shows up in several tickets, say so: it may be an incident.
6. Do not send replies, reassign, or change any ticket. Offer each change and wait for my confirmation.

## Company rules
- (Edit in MCP Playbook: SLA targets per priority, escalation path, reply signature, topics that go to which team.)
""",
	},
	{
		"playbook_name": "hr_daily_brief",
		"title": "HR Daily Brief",
		"department": "HR",
		"required_doctype": "Employee",
		"description": "Who is out, what waits for approval, attendance gaps and upcoming confirmations, contract ends and birthdays.",
		"arguments": [
			{"argument_name": "company", "description": "Company (optional)"},
			{"argument_name": "department", "description": "Department, with sub-departments (optional)"},
			{"argument_name": "days", "description": "Days to look ahead, default 14"},
		],
		"instructions": """# HR daily brief

Inputs: company = {{ company }}; department = {{ department }}; look ahead {{ days }} days (14 when not specified).

1. `hr_overview` with the inputs that are specified.
2. Today: headcount, who is on leave, attendance by status, and active employees with no attendance marked (they may be on a holiday or need a reminder).
3. Waiting for a decision, oldest first: leave applications (flag any starting within 3 days, and days where a department would have more than one person out) and expense claims, each with its approver.
4. Coming up: confirmations, contract ends and relievings need an HR action; say what (review, renewal, exit checklist). List birthdays and work anniversaries and draft a one-line wish for each.
5. Do not approve, reject or change anything. Offer reminders to approvers as drafts in your answer.

## Company rules
- (Edit in MCP Playbook: attendance cut-off time, who approves what, how far ahead to start contract renewals.)
""",
	},
	{
		"playbook_name": "stock_reorder",
		"title": "Stock Reorder",
		"department": "Stock",
		"required_doctype": "Bin",
		"description": "Find what to reorder per warehouse and prepare draft Material Requests for approval.",
		"arguments": [
			{"argument_name": "warehouse", "description": "Warehouse, with child warehouses (optional)"},
			{"argument_name": "item_group", "description": "Item group (optional)"},
			{
				"argument_name": "cover_days",
				"description": "Also flag items with fewer days of stock than this (optional)",
			},
		],
		"instructions": """# Stock reorder

Inputs: warehouse = {{ warehouse }}; item group = {{ item_group }}; cover days = {{ cover_days }}.

1. `stock_reorder` with the inputs that are specified.
2. Most urgent first: negative projected stock, then lines that run out within the item's lead time, then the rest below reorder level or cover. One table: item, warehouse, actual, projected, days of cover, suggested qty, estimated value, reason.
3. Group the lines by material request type (Purchase, Transfer, Manufacture) and warehouse, with the total estimated value of each group.
4. For Purchase lines, note the default supplier when you can read it (`get_document` on the Item, item_defaults); for Transfer lines, check if another warehouse has stock to spare (`search_documents` on Bin for that item).
5. Do not create anything yet. Offer one draft Material Request per group (schedule date = today + lead time), and create each only after I confirm. Never submit them.

## Company rules
- (Edit in MCP Playbook: minimum order values, warehouses that are replenished by transfer, approval limits.)
""",
	},
	{
		"playbook_name": "crm_deal_review",
		"title": "CRM Deal Review",
		"department": "CRM",
		"required_doctype": "CRM Deal",
		"description": "Frappe CRM: review open deals and leads, SLA failures and stuck deals, with drafted follow-ups.",
		"arguments": [
			{
				"argument_name": "owner",
				"description": "Only this owner's deals and leads, user ID (optional)",
			},
			{
				"argument_name": "stale_days",
				"description": "Idle days before a deal counts as stale, default 14",
			},
		],
		"instructions": """# CRM deal review (Frappe CRM)

Inputs: owner = {{ owner }}; stale after = {{ stale_days }} days.

1. `crm_pipeline` with the inputs that are specified; use its crm_deals and crm_leads parts.
2. Pipeline: open deals by status with amount and weighted amount.
3. Needs action, most valuable first: deals and leads with a failed SLA, deals past their expected closure date (update the date or mark lost?), stale deals, and leads not contacted yet (oldest first).
4. For the top 10, read the latest context (`get_document`; notes, tasks and Communication for that record if you can read them) and draft a short follow-up email or call note each.
5. Do not change any record. Offer status, owner or date changes one by one and wait for my confirmation each time.

## Company rules
- (Edit in MCP Playbook: response targets, when a deal is lost, lead assignment rules.)
""",
	},
]
