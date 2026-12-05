from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import day_tools, metric_alerts
from frappe_mcp.guards import ToolError
from frappe_mcp.tools import available_tools, call_tool

ASHA = "mcp-alert-asha@example.com"
RAVI = "mcp-alert-ravi@example.com"
MARK = "_mcp metric alert test"


def _user(email, first_name):
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": first_name, "send_welcome_email": 0}
		).insert(ignore_permissions=True)


def _todo(user, n=1):
	for i in range(n):
		frappe.get_doc(
			{"doctype": "ToDo", "description": f"{MARK} {i}", "allocated_to": user, "owner": user}
		).insert(ignore_permissions=True)


class TestRules(FrappeTestCase):
	def test_is_crossed(self):
		self.assertTrue(metric_alerts.is_crossed(11, ">", 10))
		self.assertFalse(metric_alerts.is_crossed(10, ">", 10))
		self.assertTrue(metric_alerts.is_crossed(10, ">=", 10))
		self.assertTrue(metric_alerts.is_crossed(9, "<", 10))
		self.assertFalse(metric_alerts.is_crossed(10, "<", 10))
		self.assertTrue(metric_alerts.is_crossed(10, "<=", 10))
		self.assertTrue(metric_alerts.is_crossed("12.5", ">", "10"))
		with self.assertRaises(ToolError):
			metric_alerts.is_crossed(1, "==", 1)

	def test_the_email_goes_out_once_per_crossing(self):
		# (previous state, crossed now) -> (state, email)
		self.assertEqual(metric_alerts.next_state("ok", True), ("crossed", True))
		self.assertEqual(metric_alerts.next_state(None, True), ("crossed", True))
		self.assertEqual(metric_alerts.next_state("crossed", True), ("crossed", False))
		self.assertEqual(metric_alerts.next_state("crossed", False), ("ok", False))
		self.assertEqual(metric_alerts.next_state("ok", False), ("ok", False))
		# over, still over, back under, over again: two emails in four checks
		state, sent = "ok", []
		for crossed in (True, True, False, True):
			state, send = metric_alerts.next_state(state, crossed)
			sent.append(send)
		self.assertEqual(sent, [True, False, False, True])

	def test_number_text(self):
		self.assertEqual(metric_alerts.number_text(1200), "1,200")
		self.assertEqual(metric_alerts.number_text(1200.5), "1,200.50")


class TestFollowMetric(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		_user(ASHA, "Asha")
		_user(RAVI, "Ravi")

	def setUp(self):
		frappe.set_user("Administrator")
		settings = frappe.get_doc("MCP Settings")
		self._allow_write = settings.allow_write
		self._write_roles = [r.role for r in settings.write_allowed_roles]
		settings.allow_write = 1
		settings.set("write_allowed_roles", [])
		settings.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		self.addCleanup(self._restore)
		# the test users have no desk role; the hourly job asks the endpoint's access rules
		patcher = patch("frappe_mcp.api._check_access")
		patcher.start()
		self.addCleanup(patcher.stop)
		frappe.db.delete("MCP Metric Alert", {"user": ["in", [ASHA, RAVI]]})
		frappe.db.delete("ToDo", {"description": ["like", f"{MARK}%"]})

	def _restore(self):
		frappe.set_user("Administrator")
		frappe.db.delete("MCP Metric Alert", {"user": ["in", [ASHA, RAVI]]})
		frappe.db.delete("ToDo", {"description": ["like", f"{MARK}%"]})
		settings = frappe.get_doc("MCP Settings")
		settings.allow_write = self._allow_write
		settings.set("write_allowed_roles", [{"role": r} for r in self._write_roles])
		settings.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

	def _add(self, **kw):
		args = {
			"action": "add",
			"label": "My open tasks",
			"doctype": "ToDo",
			"filters": {"status": "Open", "description": ["like", f"{MARK}%"]},
			"measure": "count",
			"op": ">",
			"threshold": 2,
			**kw,
		}
		return call_tool("follow_metric", args)

	def test_offered_with_a_typed_schema(self):
		spec = available_tools()["follow_metric"]
		props = spec["inputSchema"]["properties"]
		self.assertEqual(props["action"]["enum"], ["add", "list", "remove", "check"])
		self.assertEqual(props["op"]["enum"], [">", ">=", "<", "<="])
		self.assertEqual(props["threshold"]["type"], "number")
		self.assertEqual(spec["inputSchema"]["required"], ["action"])

	def test_add_list_remove(self):
		_todo(ASHA, 3)
		frappe.set_user(ASHA)
		added = self._add()
		self.assertEqual(added["alert"]["last_value"], 3)
		self.assertEqual(added["alert"]["state"], "crossed")  # already over: told here, not emailed
		self.assertIn("email", added["message"])
		self.assertEqual(added["basis"]["doctype"], "ToDo")

		listed = call_tool("follow_metric", {"action": "list"})
		self.assertEqual([a["label"] for a in listed["alerts"]], ["My open tasks"])
		self.assertEqual(listed["alerts"][0]["condition"], "count > 2")
		self.assertEqual(listed["alerts"][0]["last_value"], 3)

		removed = call_tool("follow_metric", {"action": "remove", "label": "my open tasks"})
		self.assertEqual(removed["removed"], "My open tasks")
		self.assertEqual(call_tool("follow_metric", {"action": "list"})["alerts"], [])
		with self.assertRaisesRegex(ToolError, "No alert of yours"):
			call_tool("follow_metric", {"action": "remove", "label": "my open tasks"})

	def test_sum_measure_and_validation(self):
		frappe.set_user(ASHA)
		with self.assertRaisesRegex(ToolError, "numeric field"):
			self._add(measure="sum")
		with self.assertRaisesRegex(ToolError, "numeric field"):
			self._add(measure="sum", field="description")
		with self.assertRaisesRegex(ToolError, "Unknown DocType"):
			self._add(doctype="Nope")
		with self.assertRaises(ToolError):
			self._add(filters={"no_such_field": 1})
		with self.assertRaisesRegex(ToolError, "threshold"):
			self._add(threshold=True)
		with self.assertRaisesRegex(ToolError, "must be of type"):
			self._add(threshold="ten")
		added = self._add(measure="sum", field="idx", threshold=100)
		self.assertEqual(added["alert"]["state"], "ok")
		self.assertEqual(added["alert"]["condition"], "sum of idx > 100")

	def test_cap_of_20_per_user(self):
		frappe.set_user(ASHA)
		for i in range(metric_alerts.MAX_ALERTS_PER_USER):
			self._add(label=f"Alert {i}", threshold=1000)
		with self.assertRaisesRegex(ToolError, "20 metrics"):
			self._add(label="One too many", threshold=1000)
		# the cap is per user
		frappe.set_user(RAVI)
		self._add(label="Ravi's", threshold=1000)

	def test_adding_needs_write_access_but_list_and_check_do_not(self):
		frappe.set_user(ASHA)
		self._add(threshold=1000)
		frappe.set_user("Administrator")
		settings = frappe.get_doc("MCP Settings")
		settings.allow_write = 0
		settings.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		frappe.set_user(ASHA)
		with self.assertRaisesRegex(ToolError, "Write access is disabled"):
			self._add(label="Another", threshold=1000)
		self.assertEqual(len(call_tool("follow_metric", {"action": "list"})["alerts"]), 1)
		self.assertEqual(len(call_tool("follow_metric", {"action": "check"})["alerts"]), 1)

	def test_users_see_only_their_own_alerts(self):
		_todo(ASHA, 1)
		_todo(RAVI, 1)
		frappe.set_user(ASHA)
		name = self._add(label="Asha's", threshold=0)["alert"]["name"]
		frappe.set_user(RAVI)
		self._add(label="Ravi's", threshold=0)
		self.assertEqual(
			[a["label"] for a in call_tool("follow_metric", {"action": "list"})["alerts"]], ["Ravi's"]
		)
		self.assertEqual(
			[a["label"] for a in call_tool("follow_metric", {"action": "check"})["alerts"]], ["Ravi's"]
		)
		with self.assertRaisesRegex(ToolError, "No alert of yours"):
			call_tool("follow_metric", {"action": "remove", "name": name})
		# also at the document level, with and without the role rule
		doc = frappe.get_doc("MCP Metric Alert", name)
		self.assertFalse(doc.has_permission("read"))
		self.assertFalse(doc.has_permission("write"))
		self.assertIs(metric_alerts.has_permission(doc, "read", RAVI), False)
		self.assertIs(metric_alerts.has_permission(doc, "read", ASHA), True)
		self.assertIs(metric_alerts.has_permission(doc, "read", "Administrator"), True)
		self.assertEqual(frappe.get_list("MCP Metric Alert", pluck="label"), ["Ravi's"])
		frappe.set_user(ASHA)
		self.assertEqual(frappe.get_list("MCP Metric Alert", pluck="label"), ["Asha's"])

	def test_hourly_job_emails_once_per_crossing_as_the_owner(self):
		frappe.set_user(ASHA)
		name = self._add(threshold=1)["alert"]["name"]  # 0 open: ok
		frappe.set_user("Administrator")
		_todo(ASHA, 2)
		seen = []
		real = metric_alerts.compute

		def spy(*args, **kwargs):
			seen.append(frappe.session.user)
			return real(*args, **kwargs)

		with patch.object(frappe, "sendmail") as sendmail, patch.object(metric_alerts, "compute", spy):
			metric_alerts.evaluate_all()
			metric_alerts.evaluate_all()  # still crossed: no second email
		self.assertEqual(frappe.session.user, "Administrator")  # restored
		self.assertEqual(seen, [ASHA, ASHA])
		self.assertEqual(sendmail.call_count, 1)
		kwargs = sendmail.call_args.kwargs
		self.assertEqual(kwargs["recipients"], [ASHA])
		self.assertIn("2", kwargs["subject"])
		self.assertIn("My open tasks", kwargs["message"])
		self.assertIn("count &gt; 1", kwargs["message"])
		self.assertIn("/app/todo?", kwargs["message"])
		doc = frappe.db.get_value(
			"MCP Metric Alert", name, ["state", "last_value", "last_alerted"], as_dict=True
		)
		self.assertEqual((doc.state, doc.last_value), ("crossed", 2))
		self.assertTrue(doc.last_alerted)

		# back under, then over again: one more email
		frappe.db.delete("ToDo", {"description": ["like", f"{MARK}%"]})
		with patch.object(frappe, "sendmail") as sendmail:
			metric_alerts.evaluate_all()
			self.assertEqual(frappe.db.get_value("MCP Metric Alert", name, "state"), "ok")
			_todo(ASHA, 2)
			metric_alerts.evaluate_all()
		self.assertEqual(sendmail.call_count, 1)

	def test_a_failed_email_is_retried_next_hour(self):
		frappe.set_user(ASHA)
		name = self._add(threshold=1)["alert"]["name"]
		frappe.set_user("Administrator")
		_todo(ASHA, 2)
		with patch.object(frappe, "sendmail", side_effect=Exception("mail down")):
			metric_alerts.evaluate_all()
		self.assertEqual(frappe.db.get_value("MCP Metric Alert", name, "state"), "ok")
		with patch.object(frappe, "sendmail") as sendmail:
			metric_alerts.evaluate_all()
		self.assertEqual(sendmail.call_count, 1)

	def test_the_hourly_job_skips_a_user_the_endpoint_would_refuse(self):
		from frappe_mcp.api import _Denied

		frappe.set_user(ASHA)
		self._add(threshold=1)
		frappe.set_user("Administrator")
		_todo(ASHA, 2)
		with (
			patch("frappe_mcp.api._check_access", side_effect=_Denied(403, "no")),
			patch.object(frappe, "sendmail") as sendmail,
		):
			metric_alerts.evaluate_all()
		self.assertEqual(sendmail.call_count, 0)
		self.assertEqual(frappe.session.user, "Administrator")

	def test_check_returns_values_without_emailing(self):
		frappe.set_user(ASHA)
		self._add(threshold=1)
		frappe.set_user("Administrator")
		_todo(ASHA, 2)
		frappe.set_user(ASHA)
		with patch.object(frappe, "sendmail") as sendmail:
			result = call_tool("follow_metric", {"action": "check"})
		self.assertEqual(sendmail.call_count, 0)
		self.assertEqual((result["alerts"][0]["value"], result["alerts"][0]["state"]), (2, "crossed"))

	def test_crossed_alerts_show_in_my_day(self):
		_todo(ASHA, 3)
		frappe.set_user(ASHA)
		self._add(label="Open tasks", threshold=2)
		self._add(label="Quiet one", threshold=50)
		items = [i for i in day_tools.my_day()["items"] if i["key"] == "metric_alert"]
		self.assertEqual(len(items), 1)
		item = items[0]
		self.assertEqual(item["severity"], "high")
		self.assertEqual(item["prompt"], "Why is Open tasks at 3? Show what is behind it.")
		self.assertIn("count > 2", item["detail"])
		self.assertTrue(item["actions"][0]["open"].startswith("/app/todo?"))
		# another user's alert never shows
		frappe.set_user(RAVI)
		self.assertFalse([i for i in day_tools.my_day()["items"] if i["key"] == "metric_alert"])


class TestComplianceReadiness(FrappeTestCase):
	def tearDown(self):
		frappe.set_user("Administrator")

	def test_left_out_when_the_fields_are_missing(self):
		bare = SimpleNamespace(has_field=lambda fieldname: False)

		def refuse(*args, **kwargs):
			raise AssertionError("no query without the field")

		with (
			patch.object(day_tools.frappe, "get_meta", return_value=bare),
			patch.object(day_tools, "query", refuse),
		):
			self.assertEqual(day_tools._einvoice_not_generated("Administrator", frappe.utils.getdate()), [])
			self.assertEqual(day_tools._ewaybill_pending("Administrator", frappe.utils.getdate()), [])

	def test_items_when_the_fields_exist(self):
		rows = [
			frappe._dict(name=f"SI-{i}", customer="C", posting_date="2026-12-01", einvoice_status="Failed")
			for i in range(7)
		]
		seen = []

		def fake_query(doctype, filters, fields, order_by=None, limit=None):
			seen.append(filters)
			return rows

		present = SimpleNamespace(has_field=lambda fieldname: True)
		as_of = frappe.utils.getdate("2026-12-05")
		with (
			patch.object(day_tools.frappe, "get_meta", return_value=present),
			patch.object(day_tools, "query", fake_query),
		):
			einvoice = day_tools._einvoice_not_generated("Administrator", as_of)[0]
			ewaybill = day_tools._ewaybill_pending("Administrator", as_of)[0]
		self.assertIn(["einvoice_status", "in", ["Pending", "Failed"]], seen[0])
		self.assertIn(["posting_date", ">=", frappe.utils.getdate("2026-11-05")], seen[0])
		self.assertIn(["e_waybill_status", "=", "Pending"], seen[1])
		for item, key in ((einvoice, "einvoice_pending"), (ewaybill, "ewaybill_pending")):
			self.assertEqual(item["key"], key)
			self.assertEqual(item["department"], "Accounts")
			self.assertEqual(item["severity"], "medium")
			self.assertEqual(item["count"], 7)
			self.assertEqual(len(item["records"]), 5)
			self.assertEqual(item["records"][0]["doctype"], "Sales Invoice")
			self.assertTrue(item["actions"][0]["open"].startswith("/app/sales-invoice?docstatus=1"))
			self.assertNotIn(" ", item["actions"][0]["open"])

	def test_a_user_who_may_not_read_sales_invoices_is_skipped(self):
		_user(ASHA, "Asha")
		frappe.set_user(ASHA)
		result = day_tools.my_day()
		self.assertFalse([i for i in result["items"] if i["key"] in ("einvoice_pending", "ewaybill_pending")])
