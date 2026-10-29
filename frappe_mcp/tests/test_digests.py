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
		self.assertIn("frappe_mcp.digests.send_due_digests", frappe.get_hooks("scheduler_events")["daily"])
		_digest(title="_mcp daily", frequency="Daily").insert()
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
