---
name: explain-erpnext-numbers
description: Explain why an ERPNext or HRMS number or behaviour is what it is, traced in this site's own ledgers. Use for any "why" question, in any language, about an invoice still outstanding or overdue after payment, receivables or payables not matching the ledger, stock value not matching the accounts, a stock or valuation rate, tax, VAT or GST on a document, gross profit or a loss, a Balance Sheet that does not balance, exchange gain or loss, net pay, income tax (TDS) on salary, leave balance, attendance, gratuity or end-of-service benefit, an error message, or a document that cannot be cancelled.
---

# Explain an ERPNext number

Never answer these questions from general knowledge or by adding up records yourself. One read-only
method traces the figure the way ERPNext calculates it, as the signed-in user:

`frappe_mcp.explain_api.explain` with `tool` and `arguments`

- In Flow: `call_api(method="frappe_mcp.explain_api.explain", args={"tool": "explain_outstanding", "arguments": {"voucher_type": "Sales Invoice", "voucher_no": "ACC-SINV-2026-00042"}})`. It runs without approval.
- Through Frappe's MCP server: `call_method` with the same `method` and `args`.
- If the agent has the tools themselves (`frappe_mcp__explain_outstanding` and so on), call those.

## Choose the tool

| Question | `tool` | Main arguments |
|---|---|---|
| Invoice still outstanding, overdue or 0.01 left after payment | `explain_outstanding` | `voucher_type`, `voucher_no` |
| Accounts Receivable or Payable does not match the General Ledger | `explain_ar_vs_gl` | `company`, `party_type`, `party` |
| Stock Balance does not match Stock in Hand in the accounts | `explain_stock_vs_gl` | `company`, `warehouse` |
| Stock rate or valuation differs from the purchase rate | `explain_stock_rate` | `voucher_type`, `voucher_no`, `item_code` |
| Tax, VAT or GST on a sales or purchase document | `explain_tax` | `voucher_type`, `voucher_no` |
| Gross profit, a loss, or 100% profit on an invoice | `explain_gross_profit` | `sales_invoice` |
| Balance Sheet does not balance; Provisional Profit / Loss | `explain_balance_sheet` | `company`, `as_of` |
| Exchange gain or loss | `explain_exchange_gain_loss` | `voucher_type`, `voucher_no`, or a period |
| Net pay on a Salary Slip | `explain_net_pay` | `salary_slip`, or `employee` and `date` |
| Income tax (TDS) on a Salary Slip | `explain_tds` | `salary_slip`, or `employee` and `date` |
| Leave balance | `explain_leave_balance` | `employee`, `leave_type`, `date` |
| Absent, half day or late despite check-ins | `explain_attendance` | `employee`, `date` |
| Gratuity or end-of-service benefit | `explain_gratuity` | `gratuity`, or `employee` |
| A document cannot be cancelled | `explain_cannot_cancel` | `doctype`, `name` |
| An error message | `explain_error` | `message` (exactly as shown), `doctype` |

Call `explain` without `tool` to get the tools this site offers with every argument.

## Answer

1. Find the exact document ID first if the user gave only a customer, date or amount.
2. Call the tool. Dates are YYYY-MM-DD.
3. Reply in the user's language: the calculation step by step with the real figures from the result,
   then the causes in the order given and what to do for each.
4. End with the `check_in_erpnext` links from the result, when there are any, so the user can check it.
5. If the tool refuses, tell the user its reason. Do not work around a permission.

Change nothing until the user agrees to a fix.
