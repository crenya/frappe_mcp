"""explain_stock_rate against seeded stock: the cement case (bought at 350, Stock Entry shows 374)."""

import unittest

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import today

from frappe_mcp.guards import ToolError
from frappe_mcp.tools import call_tool

CEMENT, BRICK = "_mcp Val Cement", "_mcp Val Brick"
GROUP = "_mcp Val Group"
SUPPLIER = "_mcp Val Supplier"


def _company():
	if frappe.db.exists("Company", "EXTRA APPAREL STORE"):
		return "EXTRA APPAREL STORE"
	rows = frappe.get_all("Company", pluck="name", order_by="creation asc", limit=1)
	return rows[0] if rows else None


def _items():
	if not frappe.db.exists("Item Group", GROUP):
		frappe.get_doc(
			{"doctype": "Item Group", "item_group_name": GROUP, "parent_item_group": "All Item Groups"}
		).insert()
	for code, method in ((CEMENT, "Moving Average"), (BRICK, "FIFO")):
		if not frappe.db.exists("Item", code):
			item = frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": code,
					"item_group": GROUP,
					"stock_uom": "Nos",
					"is_stock_item": 1,
					"valuation_method": method,
				}
			)
			if item.meta.has_field("gst_hsn_code") and frappe.db.table_exists("GST HSN Code"):
				item.gst_hsn_code = frappe.db.get_value("GST HSN Code", {})
			item.insert()


@unittest.skipUnless("erpnext" in frappe.get_installed_apps(), "ERPNext is not installed")
class TestExplainStockRate(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.company = _company()
		if not cls.company:
			raise unittest.SkipTest("needs a Company")
		doc = frappe.get_cached_doc("Company", cls.company)
		cls.cost_center = doc.cost_center or frappe.db.get_value(
			"Cost Center", {"company": cls.company, "is_group": 0}
		)
		cls.store = frappe.db.get_value("Warehouse", {"company": cls.company, "is_group": 0})
		parent = frappe.db.get_value("Warehouse", cls.store, "parent_warehouse")
		site = frappe.db.get_value("Warehouse", {"warehouse_name": "_mcp Val Site", "company": cls.company})
		cls.site = site or (
			frappe.get_doc(
				{
					"doctype": "Warehouse",
					"warehouse_name": "_mcp Val Site",
					"company": cls.company,
					"parent_warehouse": parent,
				}
			)
			.insert()
			.name
		)
		_items()
		# cement: 100 at 398 already there, 100 bought at 350, then 100 moved to the site
		cls._entry("Material Receipt", CEMENT, 100, 398)
		cls._entry("Material Receipt", CEMENT, 100, 350)
		cls.transfer = cls._entry("Material Transfer", CEMENT, 100)
		# brick (FIFO): 10 at 100, 10 at 200, 15 issued
		cls._entry("Material Receipt", BRICK, 10, 100)
		cls._entry("Material Receipt", BRICK, 10, 200)
		cls.issue = cls._entry("Material Issue", BRICK, 15)

	@classmethod
	def _entry(cls, kind, item, qty, rate=None):
		row = {"item_code": item, "qty": qty, "cost_center": cls.cost_center}
		if rate is not None:
			row["basic_rate"] = rate
		if kind == "Material Receipt":
			row["t_warehouse"] = cls.store
		elif kind == "Material Issue":
			row["s_warehouse"] = cls.store
		else:
			row.update(s_warehouse=cls.store, t_warehouse=cls.site)
		se = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": kind,
				"company": cls.company,
				"posting_date": today(),
				"items": [row],
			}
		)
		se.insert()
		se.submit()
		return se.name

	def setUp(self):
		frappe.set_user("Administrator")

	def _explain(self, **args):
		return call_tool("explain_stock_rate", args)

	def test_transfer_takes_the_moving_average_not_the_purchase_rate(self):
		r = self._explain(voucher_type="Stock Entry", voucher_no=self.transfer)
		out = next(line for line in r["lines"] if line["direction"] == "out")
		self.assertEqual(out["valuation_method"], "Moving Average")
		self.assertAlmostEqual(out["rate_used"], 374.0, places=2)
		self.assertEqual(out["before"]["qty"], 200)
		self.assertAlmostEqual(out["before"]["stock_value"], 74800.0, places=2)
		text = " ".join(out["steps"])
		self.assertIn("374.00 per", text)
		self.assertIn("never uses a purchase rate", text)
		self.assertRegex(text, r"\+100 at 398\.00 .*\+100 at 350\.00")
		rates = [m["rate"] for m in out["movements_before"]]
		self.assertIn(350.0, rates)
		self.assertIn(398.0, rates)
		# the line into the site brings the same 374
		into = next(line for line in r["lines"] if line["direction"] == "in")
		self.assertAlmostEqual(into["rate_used"], 374.0, places=2)
		self.assertEqual(into["source"]["from_warehouse"], self.store)
		self.assertIn("Stock Ledger", r["check_in_erpnext"])

	def test_receipt_shows_the_average_it_makes(self):
		r = self._explain(item_code=CEMENT, warehouse=self.store)
		line = r["lines"][0]
		self.assertEqual(line["after"]["qty"], 100)
		self.assertAlmostEqual(line["after"]["valuation_rate"], 374.0, places=2)

	def test_fifo_issue_names_the_batches(self):
		r = self._explain(voucher_type="Stock Entry", voucher_no=self.issue)
		line = r["lines"][0]
		self.assertEqual(line["valuation_method"], "FIFO")
		self.assertEqual(line["fifo_batches_used"], [{"qty": 10, "rate": 100}, {"qty": 5, "rate": 200}])
		self.assertAlmostEqual(line["rate_used"], 2000 / 15, places=3)

	def test_needs_a_voucher_or_an_item(self):
		with self.assertRaises(ToolError):
			self._explain()
		with self.assertRaises(ToolError):
			self._explain(voucher_no=self.issue)

	def test_needs_permission(self):
		frappe.set_user("Guest")
		with self.assertRaises((ToolError, frappe.PermissionError)):
			self._explain(voucher_type="Stock Entry", voucher_no=self.issue)


@unittest.skipUnless("erpnext" in frappe.get_installed_apps(), "ERPNext is not installed")
class TestPurchaseReceiptRate(FrappeTestCase):
	"""A receipt at 350 with 240 of freight booked for valuation on 10 units comes in at 374."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		company = _company()
		if not company:
			raise unittest.SkipTest("needs a Company")
		account = frappe.get_cached_value("Company", company, "expenses_included_in_valuation")
		if not account:
			raise unittest.SkipTest("the company has no Expenses Included In Valuation account")
		if not frappe.db.exists("Supplier", SUPPLIER):
			frappe.get_doc(
				{
					"doctype": "Supplier",
					"supplier_name": SUPPLIER,
					"supplier_group": frappe.db.get_value("Supplier Group", {"is_group": 0}),
				}
			).insert()
		_items()
		cc = frappe.get_cached_value("Company", company, "cost_center") or frappe.db.get_value(
			"Cost Center", {"company": company, "is_group": 0}
		)
		pr = frappe.get_doc(
			{
				"doctype": "Purchase Receipt",
				"company": company,
				"supplier": SUPPLIER,
				"posting_date": today(),
				"set_warehouse": frappe.db.get_value("Warehouse", {"company": company, "is_group": 0}),
				"items": [{"item_code": CEMENT, "qty": 10, "rate": 350, "cost_center": cc}],
				"taxes": [
					{
						"charge_type": "Actual",
						"category": "Valuation",
						"add_deduct_tax": "Add",
						"account_head": account,
						"description": "Freight",
						"tax_amount": 240,
						"cost_center": cc,
					}
				],
			}
		)
		for field in ("bill_no", "supplier_delivery_note"):
			if pr.meta.has_field(field):
				pr.set(field, f"_mcp-val-{frappe.generate_hash(length=6)}")
		if pr.meta.has_field("bill_date"):
			pr.bill_date = today()
		pr.insert()
		pr.submit()
		cls.receipt = pr.name

	def test_valuation_charge_lifts_the_rate(self):
		r = call_tool("explain_stock_rate", {"voucher_type": "Purchase Receipt", "voucher_no": self.receipt})
		line = r["lines"][0]
		self.assertAlmostEqual(line["rate_used"], 374.0, places=2)
		self.assertAlmostEqual(line["source"]["purchase_rate"], 350.0, places=2)
		self.assertAlmostEqual(line["source"]["valuation_charges_per_unit"], 24.0, places=2)
		self.assertEqual(line["source"]["valuation_charges"][0]["description"], "Freight")
		self.assertIn("Freight", " ".join(line["steps"]))


class TestStockQueue(FrappeTestCase):
	def test_null_or_bad_queue_is_empty(self):
		from frappe_mcp.valuation_tools import _queue

		self.assertEqual(_queue(frappe._dict(stock_queue="null")), [])
		self.assertEqual(_queue(frappe._dict(stock_queue="{}")), [])
		self.assertEqual(_queue(frappe._dict(stock_queue="[[2, 100]]")), [[2.0, 100.0]])
