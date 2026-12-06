"""The status-field discovery and the my_day items built from it. Nothing here names a country: the
detector is shown to find the fields of ksa_compliance and India Compliance from their own definitions
(when those apps are on the bench) and of a made-up custom app's Custom Field, with no code change.
Skipped when ERPNext is not installed."""

import json
import os
import unittest
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate, today

from frappe_mcp import compliance_status, day_tools
from frappe_mcp.tests import test_dashboard_tools as dash
from frappe_mcp.tools import available_tools, call_tool

BENCH_APPS = os.path.join(frappe.utils.get_bench_path(), "apps")
KSA_JSON = os.path.join(
	BENCH_APPS,
	"ksa_compliance/ksa_compliance/ksa_compliance/doctype/sales_invoice_additional_fields/sales_invoice_additional_fields.json",
)
FIELD = "custom_oman_tax_status"
CUSTOMER = "_mcp Status Customer"


def _field(**kw):
	return frappe._dict(fieldname="status_field", label="Status", fieldtype="Select", **kw)


class TestClassify(FrappeTestCase):
	def test_problem_and_waiting_values_are_matched_ignoring_case(self):
		self.assertEqual(
			compliance_status.classify(
				"\nPending\nGenerated\nFAILED\nNot Applicable\ncancelled by authority"
			),
			(["FAILED", "cancelled by authority"], ["Pending"]),
		)
		self.assertEqual(compliance_status.classify("Open\nClosed"), ([], []))
		self.assertEqual(compliance_status.classify(None), ([], []))

	@unittest.skipUnless(os.path.exists(KSA_JSON), "ksa_compliance is not on this bench")
	def test_the_ksa_compliance_status_field_is_found_from_its_own_definition(self):
		with open(KSA_JSON) as f:
			definition = json.load(f)
		status = next(d for d in definition["fields"] if d["fieldname"] == "integration_status")
		self.assertEqual(compliance_status.classify(status["options"]), (["Rejected"], ["Resend"]))

	def test_india_compliance_statuses(self):
		# the options India Compliance gives e-Invoice Status and e-Waybill Status
		options = "\nPending\nGenerated\nManually Generated\nAuto-Retry\nCancelled\nManually Cancelled\nFailed\nNot Applicable"
		self.assertEqual(compliance_status.classify(options), (["Failed"], ["Pending"]))


@unittest.skipUnless("erpnext" in frappe.get_installed_apps(), "ERPNext is not installed")
class TestDiscovery(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.company = dash._company()
		doc = frappe.get_cached_doc("Company", cls.company)
		cls.cost_center = doc.cost_center or frappe.db.get_value(
			"Cost Center", {"company": cls.company, "is_group": 0}
		)
		for name in ("_masters", "_invoice"):
			setattr(cls, name, classmethod(getattr(dash.TestBusinessDashboard, name).__func__))
		cls.income = frappe.db.get_value(
			"Account", {"company": cls.company, "root_type": "Income", "is_group": 0}
		)
		cls.currency = doc.default_currency
		cls.abbr = doc.abbr
		cls._masters()
		cls.field_name = f"Sales Invoice-{FIELD}"
		if frappe.db.exists("Custom Field", cls.field_name):  # left by an interrupted run
			frappe.delete_doc("Custom Field", cls.field_name, force=True)
		frappe.get_doc(
			{
				"doctype": "Custom Field",
				"dt": "Sales Invoice",
				"fieldname": FIELD,
				"label": "Oman Tax Status",
				"fieldtype": "Select",
				"options": "Pending\nAccepted\nRejected",
				"allow_on_submit": 1,
				"insert_after": "customer",
			}
		).insert()
		compliance_status.clear_cache()
		t = getdate(today())
		cls.names = {}
		for key, days_ago in (("rejected", 3), ("pending_old", 3), ("pending_new", 0), ("accepted", 3)):
			cls._invoice(dash.CUSTOMERS[0], add_days(t, -days_ago), add_days(t, 30), 100)
			name = frappe.get_all("Sales Invoice", order_by="creation desc", pluck="name", limit=1)[0]
			cls.names[key] = name
		frappe.db.set_value("Sales Invoice", cls.names["rejected"], FIELD, "Rejected", update_modified=False)
		for key, value in (("pending_old", "Pending"), ("pending_new", "Pending"), ("accepted", "Accepted")):
			frappe.db.set_value("Sales Invoice", cls.names[key], FIELD, value, update_modified=False)
		# the "old" pending one was created two days ago, the other a moment ago
		frappe.db.set_value(
			"Sales Invoice",
			cls.names["pending_old"],
			"creation",
			frappe.utils.add_to_date(frappe.utils.now_datetime(), days=-2),
			update_modified=False,
		)
		frappe.db.set_value(
			"Sales Invoice",
			cls.names["rejected"],
			"creation",
			frappe.utils.add_to_date(frappe.utils.now_datetime(), days=-2),
			update_modified=False,
		)

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.delete_doc("Custom Field", cls.field_name, force=True)
		frappe.db.commit()
		compliance_status.clear_cache()
		super().tearDownClass()

	def tearDown(self):
		frappe.set_user("Administrator")

	def found(self):
		return {(r["doctype"], r["field"]): r for r in compliance_status.discover()}

	def test_a_custom_apps_custom_field_is_found_with_no_code_change(self):
		rec = self.found()[("Sales Invoice", FIELD)]
		self.assertEqual(rec["label"], "Oman Tax Status")
		self.assertEqual((rec["problem_values"], rec["waiting_values"]), (["Rejected"], ["Pending"]))
		self.assertEqual(
			(rec["parent_doctype"], rec["link_field"], rec["date_field"]),
			("Sales Invoice", None, "posting_date"),
		)

	def test_core_status_fields_are_not_reported(self):
		keys = self.found()
		for field in ("status", "docstatus", "workflow_state"):
			self.assertNotIn(("Sales Invoice", field), keys)
		self.assertFalse([k for k, r in keys.items() if r["app"] in compliance_status.CORE_APPS])

	def test_discovery_is_cached_and_cleared(self):
		compliance_status.discover()
		self.assertIsNotNone(frappe.cache.get_value(compliance_status.CACHE_KEY))
		compliance_status.clear_cache()
		self.assertIsNone(frappe.cache.get_value(compliance_status.CACHE_KEY))

	def test_problem_item(self):
		items = {i["key"]: i for i in day_tools._doc_status("Administrator", getdate(today()))}
		bad = items[f"doc_status_problem:Sales Invoice:{FIELD}"]
		self.assertEqual(
			(bad["severity"], bad["department"], bad["ref"]), ("high", "Accounts", f"Sales Invoice:{FIELD}")
		)
		self.assertEqual([r["name"] for r in bad["records"]], [self.names["rejected"]])
		self.assertIn("Sales Invoice: Oman Tax Status is Rejected", bad["title"])
		self.assertIn(FIELD, bad["actions"][0]["open"])
		self.assertTrue(bad["actions"][0]["open"].startswith("/app/sales-invoice?"))

	def test_waiting_item_only_counts_documents_older_than_a_day(self):
		items = {i["key"]: i for i in day_tools._doc_status("Administrator", getdate(today()))}
		wait = items[f"doc_status_waiting:Sales Invoice:{FIELD}"]
		self.assertEqual(wait["severity"], "medium")
		self.assertEqual([r["name"] for r in wait["records"]], [self.names["pending_old"]])

	def test_my_day_carries_the_items_and_a_user_without_access_sees_none(self):
		keys = [i["key"] for i in day_tools.my_day(limit=200)["items"]]
		self.assertIn(f"doc_status_problem:Sales Invoice:{FIELD}", keys)
		user = "mcp-status-none@example.com"
		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{"doctype": "User", "email": user, "first_name": "S", "send_welcome_email": 0}
			).insert()
		frappe.set_user(user)
		self.assertFalse(
			[i for i in day_tools.my_day(limit=200)["items"] if i["key"].startswith("doc_status")]
		)

	def test_items_are_capped_at_ten(self):
		recs = [
			{
				**self.found()[("Sales Invoice", FIELD)],
				"field": f"f{i}",
			}
			for i in range(15)
		]
		row = {"name": "SINV-1", "party": "P", "value": "Rejected", "date": getdate(today())}
		with (
			patch.object(day_tools, "discover", lambda: recs),
			patch.object(day_tools, "rows_for", lambda *a, **k: ([row], ("Sales Invoice", {}))),
		):
			items = day_tools._doc_status("Administrator", getdate(today()))
		self.assertEqual(len(items), day_tools.MAX_STATUS_ITEMS)

	def test_the_tool(self):
		self.assertIn("compliance_status", available_tools())
		out = call_tool("compliance_status", {})
		rec = next(f for f in out["fields"] if f["field"] == FIELD)
		self.assertEqual((rec["problem_count"], rec["waiting_count"]), (1, 1))
		only = call_tool("compliance_status", {"doctype": "Sales Invoice"})
		self.assertTrue(all("Sales Invoice" in (f["doctype"], f["parent_doctype"]) for f in only["fields"]))
		frappe.set_user("Guest")
		self.assertFalse(call_tool("compliance_status", {})["fields"])


class TestSideCar(FrappeTestCase):
	"""A DocType a non-core app owns that points at an invoice, shaped like ksa_compliance's."""

	def test_side_car_rows_are_read_through_the_link_and_latest_flag(self):
		rec = {
			"doctype": "Extra Status Log",
			"field": "integration_status",
			"label": "Integration Status",
			"app": "extra_app",
			"app_title": "Extra App",
			"problem_values": ["Rejected"],
			"waiting_values": ["Resend"],
			"parent_doctype": "Sales Invoice",
			"link_field": "sales_invoice",
			"type_field": "invoice_doctype",
			"latest_field": "is_latest",
			"date_field": "creation",
		}
		seen = []

		def fake_query(doctype, filters, fields, order_by=None, limit=None):
			seen.append((doctype, filters))
			if doctype == "Sales Invoice":
				return [frappe._dict(name="SINV-1", customer="Al Noor")]
			return [
				frappe._dict(
					name="L-1", integration_status="Rejected", creation=today(), sales_invoice="SINV-1"
				),
				frappe._dict(
					name="L-2", integration_status="Rejected", creation=today(), sales_invoice="SINV-DRAFT"
				),
			]

		rec["latest_field"] = "is_latest"
		with patch.object(compliance_status, "query", fake_query):
			rows, listing = compliance_status.rows_for(rec, "problem")
		self.assertEqual([r["name"] for r in rows], ["SINV-1"])
		self.assertEqual(rows[0]["party"], "Al Noor")
		self.assertIn(["is_latest", "=", 1], seen[0][1])
		self.assertIn(["invoice_doctype", "=", "Sales Invoice"], seen[0][1])
		self.assertIn(["docstatus", "=", 1], seen[1][1])
		self.assertEqual(listing[0], "Extra Status Log")


class TestHistoryLog(FrappeTestCase):
	"""A side-car table with no latest flag: a document counts by its most recent row only. ToDo
	(a type field, a link and a Select) stands in for a log, in the real database."""

	def _log(self, ref, status, minutes_ago):
		todo = frappe.get_doc(
			{
				"doctype": "ToDo",
				"description": "_mcp history log",
				"status": status,
			}
		)
		todo.insert()
		frappe.db.set_value(
			"ToDo",
			todo.name,
			{"reference_type": "Sales Invoice", "reference_name": ref},
			update_modified=False,
		)
		when = frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=-minutes_ago)
		frappe.db.set_value("ToDo", todo.name, "creation", when, update_modified=False)
		self.made.append(todo.name)
		return todo.name

	def setUp(self):
		self.made = []

	def _rec(self):
		return {
			"doctype": "ToDo",
			"field": "status",
			"link_field": "reference_name",
			"type_field": "reference_type",
			"latest_field": None,
			"parent_doctype": "Sales Invoice",
			"problem_values": ["Cancelled"],
		}

	def latest(self):
		since = add_days(getdate(today()), -30)
		found = compliance_status._latest_rows(self._rec(), ["Cancelled"], since, None, "Sales Invoice")
		return [n for n in found if n in self.made]

	def tearDown(self):
		frappe.db.rollback()

	def test_rejected_then_accepted_is_not_a_problem(self):
		self._log("_MCP-INV-1", "Cancelled", 60)
		self._log("_MCP-INV-1", "Closed", 10)
		self.assertEqual(self.latest(), [])

	def test_accepted_then_rejected_is_one_problem(self):
		self._log("_MCP-INV-2", "Closed", 60)
		bad = self._log("_MCP-INV-2", "Cancelled", 10)
		self.assertEqual(self.latest(), [bad])

	def test_each_document_is_judged_on_its_own_rows(self):
		self._log("_MCP-INV-3", "Cancelled", 60)
		self._log("_MCP-INV-3", "Closed", 10)
		bad = self._log("_MCP-INV-4", "Cancelled", 30)
		self.assertEqual(self.latest(), [bad])
