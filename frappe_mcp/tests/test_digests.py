import json
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import digests

WEBSITE_USER = "mcp_digest_web@example.com"
RESULT = {
	"as_of": "2026-10-28",
	"rows": [{"customer_name": "<b>Acme</b>", "currency": "INR", "overdue": 1200.5, "max_days_overdue": 40}],
	"totals_by_currency": {"INR": {"outstanding": 1500, "overdue": 1200.5}},
}


def _digest(**kw):
	return frappe.get_doc(
		{
			"doctype": "MCP Digest",
			"title": "_mcp AR digest",
			"tool": "receivables_summary",
			"arguments": '{"min_days_overdue": 1}',
			"run_as": "Administrator",
			"frequency": "Weekly",
			"day_of_week": "Monday",
			"recipients": "ar@example.com\nboss@example.com",
			**kw,
		}
	)


class TestDigests(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.db.rollback)

	def test_validation(self):
		for kw, message in (
			({"arguments": "{bad"}, "valid JSON"),
			({"arguments": "[]"}, "JSON object"),
			({"arguments": '{"nope": 1}'}, "Unknown argument"),
			({"recipients": " "}, "recipient"),
			({"recipients": "not-an-email"}, "not a valid"),
		):
			with self.assertRaisesRegex(frappe.ValidationError, message, msg=kw):
				_digest(**kw).insert()

	def test_is_due(self):
		monday, tuesday, first = "2026-10-26", "2026-10-27", "2026-11-01"
		self.assertTrue(digests.is_due(frappe._dict(frequency="Daily"), tuesday))
		self.assertTrue(digests.is_due(frappe._dict(frequency="Weekly", day_of_week="Monday"), monday))
		self.assertFalse(digests.is_due(frappe._dict(frequency="Weekly", day_of_week="Monday"), tuesday))
		self.assertTrue(digests.is_due(frappe._dict(frequency="Monthly"), first))
		self.assertFalse(digests.is_due(frappe._dict(frequency="Monthly"), monday))

	def test_render_escapes_and_names_playbook(self):
		digest = _digest(playbook="ar_follow_up")
		html = digests.render(digest, RESULT)
		self.assertIn("&lt;b&gt;Acme&lt;/b&gt;", html)
		self.assertIn("1,200.50", html)
		self.assertIn("ar_follow_up", html)
		self.assertIn("Built with the permissions of Administrator", html)

	def test_render_department_summaries(self):
		html = digests.render(
			_digest(tool="hr_overview", arguments="{}"),
			{
				"as_of": "2026-10-29",
				"leave": {"error": "No permission to read Leave Application"},
				"attendance": {"not_marked": [{"employee_name": "Asha", "department": "Sales"}]},
				"expense_claims": {"oldest": []},
				"upcoming": [{"date": "2026-11-02", "event": "birthday", "employee_name": "Ravi"}],
			},
		)
		self.assertEqual(html.count("No permission to read Leave Application"), 2)  # both leave tables
		self.assertIn("Asha", html)
		self.assertIn("birthday", html)

		# a site with Frappe CRM only: the ERPNext tables are left out, not shown as empty
		html = digests.render(
			_digest(tool="crm_pipeline", arguments="{}"),
			{"as_of": "2026-10-29", "crm_deals": {"by_status": [{"status": "Negotiation", "count": 2}]}},
		)
		self.assertIn("Negotiation", html)
		self.assertNotIn("Open opportunities by stage", html)
		self.assertNotIn("CRM leads not contacted", html)

	def test_send_runs_as_user_and_mails(self):
		digest = _digest().insert()
		seen = {}

		def fake_call(tool, args):
			seen.update(user=frappe.session.user, tool=tool, args=args)
			return RESULT

		with patch.object(digests, "call_tool", fake_call), patch.object(frappe, "sendmail") as sendmail:
			message = digests.send(digest)
		self.assertEqual(
			seen, {"user": "Administrator", "tool": "receivables_summary", "args": {"min_days_overdue": 1}}
		)
		self.assertEqual(sendmail.call_args.kwargs["recipients"], ["ar@example.com", "boss@example.com"])
		self.assertIn("Sent to", message)
		self.assertIn("Sent to", frappe.db.get_value("MCP Digest", digest.name, "last_status"))

	def test_run_as_user_without_mcp_access_is_not_sent(self):
		if not frappe.db.exists("User", WEBSITE_USER):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": WEBSITE_USER,
					"first_name": "Web",
					"send_welcome_email": 0,
					"user_type": "Website User",
				}
			).insert()
		settings = frappe.get_doc("MCP Settings")
		settings.set("allowed_roles", [])
		settings.save(ignore_permissions=True)
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		self.addCleanup(frappe.clear_document_cache, "MCP Settings", "MCP Settings")

		digest = _digest(run_as=WEBSITE_USER).insert()
		with patch.object(frappe, "sendmail") as sendmail:
			message = digests.send(digest)
		sendmail.assert_not_called()
		self.assertIn("Not sent", message)
		self.assertEqual(frappe.session.user, "Administrator")

	def test_scheduler_hook_and_due_selection(self):
		self.assertIn("frappe_mcp.digests.send_due_digests", frappe.get_hooks("scheduler_events")["hourly"])
		_digest(title="_mcp daily", frequency="Daily", send_at_hour=0).insert()
		_digest(title="_mcp off", frequency="Daily", enabled=0).insert()
		sent = []
		with patch.object(digests, "send", lambda d: sent.append(d.name)), patch.object(frappe.db, "commit"):
			digests.send_due_digests()
		self.assertIn("_mcp daily", sent)
		self.assertNotIn("_mcp off", sent)

	def test_send_now_needs_system_manager(self):
		digest = _digest().insert()
		frappe.set_user("Guest")
		self.addCleanup(frappe.set_user, "Administrator")
		with self.assertRaises(frappe.PermissionError):
			digests.send_now(digest.name)


MY_DAY = {
	"as_of": "2026-12-01",
	"user": {"first_name": "Asha"},
	"item_count": 2,
	"items": [
		{
			"title": "2 invoices overdue <script>",
			"severity": "high",
			"detail": "INR 1,40,000",
			"prompt": "Which customers owe the most?",
			"records": [{"doctype": "Sales Invoice", "name": "SINV-0001", "label": "SINV-0001"}],
			"actions": [
				{"label": "Open list", "open": "/app/sales-invoice?status=Overdue"},
				{"label": "Remind", "do": "x"},
			],
		},
		{"title": "1 bill line without an item", "severity": "medium", "records": [], "actions": []},
	],
}


class TestMorningSummary(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.db.rollback)
		self.addCleanup(frappe.set_user, "Administrator")

	def test_is_due_now_waits_for_the_hour_and_sends_once_a_day(self):
		from datetime import datetime

		d = frappe._dict(frequency="Daily", send_at_hour=7, last_sent=None)
		self.assertFalse(digests.is_due_now(d, datetime(2026, 12, 1, 6, 59)))
		self.assertTrue(digests.is_due_now(d, datetime(2026, 12, 1, 7, 5)))
		d.last_sent = datetime(2026, 12, 1, 7, 5)
		self.assertFalse(digests.is_due_now(d, datetime(2026, 12, 1, 9, 0)))
		self.assertTrue(digests.is_due_now(d, datetime(2026, 12, 2, 7, 0)))

	def test_render_my_day(self):
		html = digests.render(frappe._dict(tool="my_day", title="t"), MY_DAY)
		self.assertIn("Good morning Asha", html)
		self.assertIn("2 things need you today", html)
		self.assertIn("/app/sales-invoice/SINV-0001", html)
		self.assertIn("/app/sales-invoice?status=Overdue", html)
		self.assertIn("Which customers owe the most?", html)
		self.assertNotIn("<script>", html)
		self.assertEqual(
			digests._subject(frappe._dict(tool="my_day"), MY_DAY), "Your day: 2 to do (2026-12-01)"
		)

	def test_empty_day_is_skipped(self):
		digest = _digest(title="_mcp my day", tool="my_day", arguments="{}", frequency="Daily").insert()
		with (
			patch.object(digests, "build", lambda d: {"items": [], "item_count": 0}),
			patch.object(frappe, "sendmail") as sendmail,
		):
			message = digests.send(digest)
		sendmail.assert_not_called()
		self.assertIn("Nothing to report", message)
		with patch.object(digests, "build", lambda d: MY_DAY), patch.object(frappe, "sendmail") as sendmail:
			digests.send(digest)
		sendmail.assert_called_once()

	def _write_settings(self, allow_write, roles):
		settings = frappe._dict(
			allow_write=allow_write, write_allowed_roles=[frappe._dict(role=r) for r in roles]
		)
		p = patch("frappe_mcp.guards.get_settings", lambda: settings)
		p.start()
		self.addCleanup(p.stop)

	def test_switching_on_needs_write_access(self):
		from frappe_mcp.guards import ToolError
		from frappe_mcp.tools import call_tool

		user = "mcp_morning_ro@example.com"
		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{"doctype": "User", "email": user, "first_name": "Viewer", "send_welcome_email": 0}
			).insert(ignore_permissions=True)
		frappe.set_user(user)
		self._write_settings(1, ["System Manager"])
		with self.assertRaises(ToolError):
			call_tool("morning_summary", {"action": "on"})
		self.assertFalse(frappe.db.exists("MCP Digest", {"run_as": user}))
		self.assertFalse(call_tool("morning_summary", {})["on"])  # status still answers
		self.assertFalse(call_tool("morning_summary", {"action": "off"})["on"])  # off still works
		self._write_settings(0, [])
		with self.assertRaises(ToolError):
			call_tool("morning_summary", {"action": "on"})

	def test_tool_switches_own_summary(self):
		from frappe_mcp.tools import call_tool

		self._write_settings(1, [])
		user = "mcp_morning@example.com"
		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{"doctype": "User", "email": user, "first_name": "Morning", "send_welcome_email": 0}
			).insert(ignore_permissions=True)
		frappe.set_user(user)
		self.assertFalse(call_tool("morning_summary", {})["on"])
		on = call_tool("morning_summary", {"action": "on", "hour": 8})
		self.assertTrue(on["on"])
		self.assertEqual((on["hour"], on["email"]), (8, user))
		name = frappe.db.get_value("MCP Digest", {"run_as": user, "tool": "my_day"})
		self.assertEqual(call_tool("morning_summary", {"action": "on"})["hour"], 8)  # keeps the hour
		self.assertEqual(frappe.db.count("MCP Digest", {"run_as": user}), 1)
		self.assertFalse(call_tool("morning_summary", {"action": "off"})["on"])
		self.assertEqual(frappe.db.get_value("MCP Digest", name, "run_as"), user)


class TestMorningSummaryDelta(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.db.rollback)

	def _day(self, items, **extra):
		return {
			"as_of": "2026-12-05",
			"user": {"first_name": "Asha"},
			"items": items,
			"item_count": len(items),
			**extra,
		}

	def _digest(self, **kw):
		return _digest(
			title="_mcp my day", tool="my_day", arguments="{}", frequency="Daily", skip_when_empty=1, **kw
		)

	def test_change_text(self):
		self.assertEqual(digests.change_text({"status": "new", "delta": 4}, "since yesterday"), "new")
		self.assertEqual(
			digests.change_text({"status": "up", "delta": 3}, "since yesterday"), "▲ 3 since yesterday"
		)
		self.assertEqual(
			digests.change_text({"status": "down", "delta": -2}, "since yesterday"), "▼ 2 since yesterday"
		)
		self.assertEqual(digests.change_text({"status": "same", "delta": 0}, "since yesterday"), "")
		self.assertEqual(digests.change_text(None, "since yesterday"), "")

	def test_render_shows_changes_and_cleared(self):
		item = {"title": "5 overdue", "severity": "high", "change": {"status": "up", "delta": 3}}
		new = {"title": "2 late orders", "severity": "medium", "change": {"status": "new", "delta": 2}}
		html = digests.render(
			self._digest(), self._day([item, new], cleared=[{"key": "x", "title": "3 drafts waiting"}])
		)
		self.assertIn("▲ 3 since yesterday", html)
		self.assertIn(">new<", html)
		self.assertIn("Cleared since yesterday", html)
		self.assertIn("3 drafts waiting", html)
		# no comparison, no change marks
		plain = digests.render(self._digest(), self._day([{"title": "5 overdue", "severity": "high"}]))
		self.assertNotIn("since yesterday", plain)

	def test_send_stores_a_snapshot_and_the_next_email_compares(self):
		digest = self._digest().insert()
		calls = []

		def fake_call(tool, args):
			calls.append(args)
			counts = [4, 3][len(calls) - 1]
			return self._day(
				[{"key": "todos_due", "title": f"{counts} tasks", "count": counts, "severity": "high"}]
				+ (
					[{"key": "gone_tomorrow", "title": "1 draft", "count": 1, "severity": "low"}]
					if len(calls) == 1
					else []
				),
			)

		with patch.object(digests, "call_tool", fake_call), patch.object(frappe, "sendmail") as sendmail:
			digests.send(digest)
			stored = json.loads(frappe.db.get_value("MCP Digest", digest.name, "snapshot"))
			self.assertEqual(stored["todos_due"], {"count": 4, "amount": None, "title": "4 tasks"})
			self.assertEqual(calls[0], {})  # no earlier summary: nothing to compare
			digest.reload()
			digests.send(digest)
		self.assertEqual(calls[1]["since"]["todos_due"]["count"], 4)
		self.assertNotIn("since", sendmail.call_args_list[0].kwargs["message"].replace("Cleared", ""))

	def test_a_cut_short_result_is_not_remembered(self):
		digest = self._digest().insert()
		result = self._day([{"key": "a", "title": "A", "count": 1, "severity": "low"}], item_count=9)
		with patch.object(digests, "call_tool", lambda tool, args: result), patch.object(frappe, "sendmail"):
			digests.send(digest)
		self.assertFalse(frappe.db.get_value("MCP Digest", digest.name, "snapshot"))

	def test_cleared_items_are_sent_even_when_nothing_else_is_left(self):
		digest = self._digest(
			snapshot=json.dumps({"a": {"count": 2, "amount": None, "title": "2 tasks"}})
		).insert()
		with (
			patch.object(
				digests,
				"call_tool",
				lambda tool, args: self._day([], cleared=[{"key": "a", "title": "2 tasks"}]),
			),
			patch.object(frappe, "sendmail") as sendmail,
		):
			digests.send(digest)
		self.assertEqual(sendmail.call_count, 1)
		self.assertIn("2 tasks", sendmail.call_args.kwargs["message"])
