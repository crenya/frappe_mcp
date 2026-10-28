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
]
