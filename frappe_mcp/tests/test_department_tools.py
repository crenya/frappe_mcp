import unittest
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import getdate

from frappe_mcp import sales_tools
from frappe_mcp.guards import ToolError
from frappe_mcp.hr_tools import next_yearly, upcoming_events
from frappe_mcp.stock_tools import days_of_cover, reorder_suggestion
from frappe_mcp.tools import available_tools, call_tool

STOCK_ITEM = "_mcp Reorder Item"


def _row(**kw):
	return frappe._dict(kw)


class TestHRTools(FrappeTestCase):
	def test_next_yearly(self):
		as_of = getdate("2026-10-29")
		self.assertEqual(next_yearly("1990-11-02", as_of), getdate("2026-11-02"))
		self.assertEqual(next_yearly("1990-10-29", as_of), getdate("2026-10-29"))
		self.assertEqual(next_yearly("1990-01-05", as_of), getdate("2027-01-05"))
		self.assertEqual(next_yearly("2000-02-29", getdate("2027-02-01")), getdate("2027-02-28"))

	def test_upcoming_events(self):
		as_of = getdate("2026-10-29")
		events = upcoming_events(
			[
				_row(name="E1", employee_name="A", date_of_birth="1990-11-02", date_of_joining="2020-11-05"),
				_row(
					name="E2", employee_name="B", date_of_joining="2026-11-01", contract_end_date="2026-11-10"
				),
				_row(
					name="E3",
					employee_name="C",
					relieving_date="2026-12-31",
					final_confirmation_date="2026-10-30",
				),
			],
			as_of,
			14,
		)
		self.assertEqual(
			[(e["employee"], e["event"], e["in_days"]) for e in events],
			[
				("E3", "confirmation_due", 1),
				("E1", "birthday", 4),
				("E1", "work_anniversary", 7),
				("E2", "contract_end", 12),
			],
		)
		self.assertEqual(events[2]["years"], 6)  # E2 joins inside the window: no anniversary yet

	@unittest.skipUnless("erpnext" in frappe.get_installed_apps(), "ERPNext is not installed")
	def test_overview_runs(self):
		frappe.set_user("Administrator")
		res = call_tool("hr_overview", {"days": 30, "limit": 5})
		self.assertEqual(res["days_ahead"], 30)
		for part in ("headcount", "leave", "attendance", "expense_claims", "upcoming"):
			self.assertIn(part, res)
		self.assertNotIn("on_leave_ids", res["leave"])
		with self.assertRaisesRegex(ToolError, "between 1 and 366"):
			call_tool("hr_overview", {"days": 0})


@unittest.skipUnless("erpnext" in frappe.get_installed_apps(), "ERPNext is not installed")
class TestStockTools(FrappeTestCase):
	def test_suggestion_rules(self):
		b = {"projected_qty": 4}
		self.assertEqual(reorder_suggestion(b, 10, 25, None, None), (25, "below_reorder_level"))
		self.assertEqual(reorder_suggestion(b, 50, 25, None, None), (46, "below_reorder_level"))
		self.assertEqual(reorder_suggestion(b, 3, 25, 1, 10), (6, "low_cover"))
		self.assertEqual(
			reorder_suggestion({"projected_qty": -5}, 0, 0, None, None), (5, "negative_projected")
		)
		self.assertEqual(reorder_suggestion(b, 3, 25, 0.1, 10), (0, None))
		self.assertEqual(days_of_cover(b, 2), 2.0)
		self.assertIsNone(days_of_cover(b, 0))

	def test_reorder_level_line(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.db.rollback)
		warehouse = frappe.db.get_value("Warehouse", {"is_group": 0, "disabled": 0})
		if not warehouse or not frappe.get_all("Company", limit=1):
			self.skipTest("ERPNext setup is not finished on this site")
		if frappe.db.exists("Item", STOCK_ITEM):
			frappe.delete_doc("Item", STOCK_ITEM, force=True)
		frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": STOCK_ITEM,
				"item_group": frappe.db.get_value("Item Group", {"is_group": 0}),
				"stock_uom": "Nos",
				"is_stock_item": 1,
				"last_purchase_rate": 2,
				# india_compliance makes the HSN code mandatory when installed
				"gst_hsn_code": frappe.db.get_value("GST HSN Code", {})
				if frappe.db.exists("DocType", "GST HSN Code")
				else None,
				"reorder_levels": [
					{
						"warehouse": warehouse,
						"warehouse_reorder_level": 10,
						"warehouse_reorder_qty": 25,
						"material_request_type": "Purchase",
					}
				],
			}
		).insert()
		if not frappe.db.exists("Bin", {"item_code": STOCK_ITEM, "warehouse": warehouse}):
			frappe.get_doc({"doctype": "Bin", "item_code": STOCK_ITEM, "warehouse": warehouse}).insert()
		frappe.db.set_value(
			"Bin", {"item_code": STOCK_ITEM, "warehouse": warehouse}, {"actual_qty": 4, "projected_qty": 4}
		)

		res = call_tool("stock_reorder", {"warehouse": warehouse, "limit": 500})
		row = next(r for r in res["rows"] if r["item_code"] == STOCK_ITEM)
		self.assertEqual(
			(row["reason"], row["suggested_qty"], row["reorder_level"], row["estimated_value"]),
			("below_reorder_level", 25, 10, 50),
		)
		self.assertGreaterEqual(res["items_with_reorder_levels"], 1)
		for bad in (0, 1):
			with self.assertRaisesRegex(ToolError, "lookback_days"):
				call_tool("stock_reorder", {"lookback_days": bad})


class TestFrappeCRM(FrappeTestCase):
	def test_deals_summary(self):
		statuses = {
			"Qualification": _row(name="Qualification", type="Open", probability=10),
			"Negotiation": _row(name="Negotiation", type="Ongoing", probability=60),
			"Won": _row(name="Won", type="Won", probability=100),
		}
		deals = [
			_row(
				name="D1",
				status="Negotiation",
				deal_value=1000,
				exchange_rate=2,
				probability=0,
				expected_closure_date="2026-10-01",
				modified="2026-10-28",
				sla_status="Failed",
			),
			_row(
				name="D2",
				status="Qualification",
				deal_value=0,
				expected_deal_value=500,
				probability=50,
				expected_closure_date=None,
				modified="2026-09-01",
				sla_status="",
			),
		]
		with (
			patch.object(sales_tools, "_status_types", return_value=statuses),
			patch.object(sales_tools, "query", return_value=deals) as q,
		):
			res = sales_tools._crm_deals(None, getdate("2026-10-29"), 14, 10)
		self.assertIn(["status", "not in", ["Won"]], q.call_args.args[1])
		stages = {s["status"]: s for s in res["by_status"]}
		self.assertEqual((stages["Negotiation"]["amount"], stages["Negotiation"]["weighted"]), (2000, 1200))
		self.assertEqual(stages["Qualification"]["weighted"], 250)  # the deal's own probability wins
		self.assertEqual([r.name for r in res["past_expected_closing"]], ["D1"])
		self.assertEqual([r.name for r in res["stale"]], ["D2"])
		self.assertEqual([r.name for r in res["sla_failed"]], ["D1"])

	def test_pipeline_parts_follow_installed_doctypes(self):
		installed = {"Opportunity", "Lead"}
		with patch.object(frappe.db, "exists", side_effect=lambda dt, name=None: name in installed):
			self.assertIn("crm_pipeline", available_tools())
			with (
				patch.object(sales_tools, "_opportunities", return_value={}),
				patch.object(sales_tools, "_leads", return_value={}),
			):
				res = sales_tools.crm_pipeline()
		self.assertEqual(set(res) - {"as_of", "stale_days"}, {"opportunities", "leads"})

		installed = {"CRM Deal", "CRM Lead"}
		with patch.object(frappe.db, "exists", side_effect=lambda dt, name=None: name in installed):
			self.assertIn("crm_pipeline", available_tools())
			with (
				patch.object(sales_tools, "_crm_deals", return_value={}),
				patch.object(sales_tools, "_crm_leads", return_value={}),
			):
				res = sales_tools.crm_pipeline()
		self.assertEqual(set(res) - {"as_of", "stale_days"}, {"crm_deals", "crm_leads"})

		installed = set()
		with patch.object(frappe.db, "exists", side_effect=lambda dt, name=None: name in installed):
			self.assertNotIn("crm_pipeline", available_tools())
