import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.guards import ToolError
from frappe_mcp.master_tools import country_rules
from frappe_mcp.tools import call_tool

SUPPLIER = "_mcp master test supplier"
ITEM = "_MCP-TEST-WIDGET"


class TestMasterTools(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		if not frappe.get_all("Company", limit=1) or not frappe.db.get_value(
			"Supplier Group", {"is_group": 0}
		):
			import unittest

			raise unittest.SkipTest("ERPNext setup is not finished on this site")
		if not frappe.db.exists("UOM", "Nos"):
			frappe.get_doc({"doctype": "UOM", "uom_name": "Nos"}).insert(ignore_permissions=True)
		# Item insert commits (search index), so these records are made once and removed at the end
		cls.supplier = (
			frappe.db.get_value("Supplier", {"supplier_name": SUPPLIER})
			or frappe.get_doc(
				{
					"doctype": "Supplier",
					"supplier_name": SUPPLIER,
					"supplier_group": frappe.db.get_value("Supplier Group", {"is_group": 0}),
					"tax_id": "TAX-MCP-1",
				}
			)
			.insert()
			.name
		)
		if not frappe.db.exists("Item", ITEM):
			frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": ITEM,
					"item_name": "_mcp test widget",
					"item_group": frappe.db.get_value("Item Group", {"is_group": 0}),
					"stock_uom": "Nos",
					"barcodes": [{"barcode": "8900000000017"}],
					"supplier_items": [{"supplier": cls.supplier, "supplier_part_no": "SUP-77"}],
					**(
						{"gst_hsn_code": frappe.db.get_value("GST HSN Code", {})}
						if frappe.get_meta("Item").get_field("gst_hsn_code")
						else {}
					),
				}
			).insert()
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		frappe.delete_doc("Item", ITEM, force=True, ignore_permissions=True)
		frappe.delete_doc("Supplier", cls.supplier, force=True, ignore_permissions=True)
		frappe.db.commit()
		super().tearDownClass()

	def setUp(self):
		frappe.set_user("Administrator")

	def test_party_by_tax_id_then_name(self):
		r = call_tool("match_masters", {"party_type": "Supplier", "party": {"tax_id": "TAX-MCP-1"}})
		self.assertEqual((r["party"]["status"], r["party"]["by"]), ("found", "tax_id"))
		r = call_tool("match_masters", {"party_type": "Supplier", "party": {"name": SUPPLIER}})
		self.assertEqual(r["party"]["matches"][0]["name"], self.supplier)
		r = call_tool(
			"match_masters", {"party_type": "Supplier", "party": {"name": "_mcp master test supplierx"}}
		)
		self.assertEqual(r["party"]["status"], "similar")
		r = call_tool("match_masters", {"party_type": "Supplier", "party": {"name": "Zzqx Nobody Ltd"}})
		self.assertEqual(r["party"]["status"], "missing")

	def test_item_lines_by_code_part_no_barcode_and_missing(self):
		r = call_tool(
			"match_masters",
			{
				"party_type": "Supplier",
				"party": {"name": SUPPLIER},
				"items": [
					{"code": "_MCP-TEST-WIDGET"},
					{"code": "SUP-77"},
					{"barcode": "8900000000017"},
					{"description": "Quarterly zzqx calibration visit"},
				],
			},
		)
		by = [(line["status"], line.get("by")) for line in r["items"]]
		self.assertEqual(
			by,
			[("found", "item_code"), ("found", "supplier_part_no"), ("found", "barcode"), ("missing", None)],
		)
		self.assertEqual(r["summary"], {"found": 3, "similar": [], "missing": [4]})

	def test_setup_options(self):
		company = frappe.db.get_value("Company", {})
		o = call_tool("master_setup_options", {"doctype": "Item", "company": company, "kind": "service"})
		self.assertEqual(o["service"]["set"], {"is_stock_item": 0})
		self.assertIn("expense_accounts", o["service"])
		self.assertIn("ask", o["kinds"].lower())
		self.assertNotIn("stock", o)
		o = call_tool("master_setup_options", {"doctype": "Item", "company": company, "kind": "stock"})
		self.assertIn("default_warehouse", o["stock"])  # its setting moved between v15 and v16
		o = call_tool("master_setup_options", {"doctype": "Supplier", "company": company})
		self.assertIn("supplier_name", [m["field"] for m in o["mandatory"]])
		with self.assertRaisesRegex(ToolError, "only for Item"):
			call_tool("master_setup_options", {"doctype": "Supplier", "kind": "service"})

	def test_country_rules(self):
		self.assertIn("GSTIN", country_rules("India"))
		self.assertIn("15%", country_rules("Saudi Arabia"))
		self.assertIn("reverse charge", country_rules("Germany"))
		self.assertIn("tax_id", country_rules("Atlantis"))
