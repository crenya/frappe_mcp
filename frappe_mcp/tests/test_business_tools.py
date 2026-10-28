from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import getdate

from frappe_mcp import business_tools
from frappe_mcp.business_tools import aging_bucket, summarize_receivables
from frappe_mcp.guards import ToolError
from frappe_mcp.tools import TOOLS, available_tools, call_tool


def _inv(name, customer, due, amount, currency="INR"):
	return frappe._dict(
		name=name,
		customer=customer,
		customer_name=customer.title(),
		currency=currency,
		posting_date=due,
		due_date=due,
		outstanding_amount=amount,
	)


class TestBusinessTools(FrappeTestCase):
	def test_aging_bucket_edges(self):
		cases = {
			-5: "not_due",
			0: "not_due",
			1: "1_30",
			30: "1_30",
			31: "31_60",
			60: "31_60",
			61: "61_90",
			90: "61_90",
			91: "over_90",
			400: "over_90",
		}
		for days, bucket in cases.items():
			self.assertEqual(aging_bucket(days), bucket, days)

	def test_summarize_receivables(self):
		as_of = getdate("2026-10-28")
		rows, totals, count = summarize_receivables(
			[
				_inv("SI-1", "acme", "2026-11-05", 100),  # not due
				_inv("SI-2", "acme", "2026-10-18", 50),  # 10 days
				_inv("SI-3", "acme", "2026-06-01", 25),  # 149 days
				_inv("SI-4", "beta", "2026-09-20", 500),  # 38 days
				_inv("SI-5", "beta", "2026-09-20", 7, currency="USD"),
			],
			as_of,
			limit=10,
		)
		self.assertEqual(count, 3)
		self.assertEqual(
			[(r["customer"], r["currency"]) for r in rows],
			[("beta", "INR"), ("acme", "INR"), ("beta", "USD")],
		)
		acme = rows[1]
		self.assertEqual((acme["outstanding"], acme["overdue"]), (175, 75))
		self.assertEqual((acme["not_due"], acme["1_30"], acme["over_90"]), (100, 50, 25))
		self.assertEqual((acme["max_days_overdue"], acme["oldest_overdue_invoice"]), (149, "SI-3"))
		self.assertEqual(totals["INR"]["outstanding"], 675)
		self.assertEqual(totals["USD"]["31_60"], 7)

		rows, _totals, count = summarize_receivables(
			[_inv("SI-1", "a", "2026-10-01", 1), _inv("SI-2", "b", "2026-10-01", 2)], as_of, limit=1
		)
		self.assertEqual((len(rows), count), (1, 2))

	def test_bad_date(self):
		if business_tools.BUSINESS_TOOLS["receivables_summary"] not in available_tools().values():
			self.skipTest("ERPNext is not installed")
		with self.assertRaisesRegex(ToolError, "as_of"):
			call_tool("receivables_summary", {"as_of": "yesterday-ish"})

	def test_hidden_without_required_doctypes(self):
		real_exists = frappe.db.exists

		def exists(doctype, name=None, *args, **kwargs):
			if doctype == "DocType" and name in ("Sales Invoice", "Purchase Order"):
				return None
			return real_exists(doctype, name, *args, **kwargs)

		with patch.object(frappe.db, "exists", side_effect=exists):
			names = set(available_tools())
			self.assertNotIn("receivables_summary", names)
			self.assertNotIn("overdue_purchase_orders", names)
			self.assertIn("search_documents", names)
			with self.assertRaisesRegex(ToolError, "Unknown tool"):
				call_tool("receivables_summary", {})
		self.assertIn("receivables_summary", TOOLS)
