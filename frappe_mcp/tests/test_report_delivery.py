import json
from datetime import date, datetime
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import report_delivery as rd
from frappe_mcp.guards import ToolError
from frappe_mcp.tools import available_tools, call_tool

OUTSIDER = "someone@outside-example.org"
CONTACT = "mcp-report-contact@example.com"
OTHER_ADMIN = "mcp-report-colleague@example.com"
NOBODY = "mcp-report-nobody@example.com"
OWNER = "mcp-report-owner@example.com"


def _customer():
	rows = frappe.db.sql(
		"""select party from `tabGL Entry` where party_type = 'Customer' and is_cancelled = 0
		group by party order by count(*) desc limit 1"""
	)
	return rows[0][0] if rows else None


def _user(email, roles=()):
	if frappe.db.exists("User", email):
		if roles:
			frappe.get_doc("User", email).add_roles(*roles)
	else:
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": email.split("@")[0],
				"send_welcome_email": 0,
				"roles": [{"role": r} for r in roles],
			}
		).insert(ignore_permissions=True)


class TestRules(FrappeTestCase):
	def test_daily_slot(self):
		now = datetime(2026, 12, 6, 9, 30)
		self.assertEqual(rd.latest_slot("Daily", None, None, 8, now), datetime(2026, 12, 6, 8))
		self.assertEqual(rd.latest_slot("Daily", None, None, 10, now), datetime(2026, 12, 5, 10))

	def test_weekly_slot(self):
		# 6 Dec 2026 is a Sunday
		now = datetime(2026, 12, 6, 9, 30)
		self.assertEqual(rd.latest_slot("Weekly", "Sunday", None, 8, now), datetime(2026, 12, 6, 8))
		self.assertEqual(rd.latest_slot("Weekly", "Sunday", None, 12, now), datetime(2026, 11, 29, 12))
		self.assertEqual(rd.latest_slot("Weekly", "Monday", None, 8, now), datetime(2026, 11, 30, 8))

	def test_monthly_slot_including_last(self):
		now = datetime(2026, 12, 6, 9, 30)
		self.assertEqual(rd.latest_slot("Monthly", None, "5", 8, now), datetime(2026, 12, 5, 8))
		self.assertEqual(rd.latest_slot("Monthly", None, "10", 8, now), datetime(2026, 11, 10, 8))
		self.assertEqual(rd.latest_slot("Monthly", None, "Last", 8, now), datetime(2026, 11, 30, 8))
		self.assertEqual(
			rd.latest_slot("Monthly", None, "Last", 8, datetime(2026, 2, 28, 9)), datetime(2026, 2, 28, 8)
		)
		self.assertEqual(
			rd.latest_slot("Monthly", None, "Last", 8, datetime(2026, 3, 1, 9)), datetime(2026, 2, 28, 8)
		)
		with self.assertRaises(ToolError):
			rd.latest_slot("Hourly", None, None, 8, now)

	def test_is_due_once_per_slot_and_not_for_a_new_schedule(self):
		now = datetime(2026, 12, 6, 9, 30)
		created = datetime(2026, 12, 6, 9, 0)
		# made after this morning's slot: wait for tomorrow's
		self.assertFalse(rd.is_due("Daily", None, None, 8, None, created, now))
		self.assertTrue(rd.is_due("Daily", None, None, 8, None, datetime(2026, 12, 1), now))
		# sent at the slot: not due again until the next one
		self.assertFalse(
			rd.is_due("Daily", None, None, 8, datetime(2026, 12, 6, 8, 5), datetime(2026, 12, 1), now)
		)
		self.assertTrue(
			rd.is_due("Daily", None, None, 8, datetime(2026, 12, 5, 8, 5), datetime(2026, 12, 1), now)
		)

	def test_rolling_periods(self):
		on = date(2026, 12, 6)
		self.assertEqual(rd.resolve_period("Yesterday", on), (date(2026, 12, 5), date(2026, 12, 5)))
		self.assertEqual(rd.resolve_period("Today", on), (on, on))
		self.assertEqual(rd.resolve_period("This month to date", on), (date(2026, 12, 1), on))
		self.assertEqual(rd.resolve_period("Last month", on), (date(2026, 11, 1), date(2026, 11, 30)))
		self.assertEqual(
			rd.resolve_period("Last month", date(2026, 1, 15)), (date(2025, 12, 1), date(2025, 12, 31))
		)
		self.assertEqual(rd.resolve_period("As of today", on), (None, on))
		start, end = rd.resolve_period("Financial year to date", on)
		self.assertEqual(end, on)
		self.assertLessEqual(start, on)
		with self.assertRaises(ToolError):
			rd.resolve_period("Next year", on)

	def test_recipient_format_and_cap(self):
		self.assertEqual(
			rd.clean_recipients("a@example.com; B@example.com, a@example.com"),
			["a@example.com", "B@example.com"],
		)
		with self.assertRaises(ToolError):
			rd.clean_recipients(["not an email"])
		with self.assertRaises(ToolError):
			rd.clean_recipients([])
		with self.assertRaises(ToolError):
			rd.clean_recipients([f"u{i}@example.com" for i in range(11)])


class TestDelivery(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.customer = _customer()
		cls.company = (
			frappe.defaults.get_user_default("Company")
			or frappe.db.get_single_value("Global Defaults", "default_company")
			or frappe.get_all("Company", pluck="name", limit=1)[0]
		)
		_user(NOBODY)
		_user(OTHER_ADMIN, ["Accounts Manager"])
		frappe.db.commit()

	def _contact(self):
		cls = self
		# the hourly job rolls back on a failure, so what a test relies on is committed first
		if frappe.db.exists("Contact", {"email_id": CONTACT}):
			return
		contact = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": "Billing Person",
				"is_billing_contact": 1,
				"email_ids": [{"email_id": CONTACT, "is_primary": 1}],
				"links": [{"link_doctype": "Customer", "link_name": cls.customer}],
			}
		)
		contact.insert(ignore_permissions=True)
		frappe.db.commit()

	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.set_user, "Administrator")
		if not self.customer:
			self.skipTest("no customer ledger on this site")
		self._contact()
		settings = frappe.get_doc("MCP Settings")
		self._saved = (settings.allow_write, settings.get("allow_email_reports"))
		settings.allow_write = 1
		settings.allow_email_reports = 1
		settings.set("write_allowed_roles", [])
		settings.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		self.addCleanup(self._restore)
		frappe.db.delete("MCP Report Schedule")
		frappe.db.delete("Email Queue", {"reference_doctype": "MCP Report Schedule"})
		frappe.cache.hdel(rd.RATE_KEY, "Administrator")
		patcher = patch("frappe_mcp.api._check_access")
		patcher.start()
		self.addCleanup(patcher.stop)
		# the site's Administrator address is unsubscribed from email
		own = patch("frappe_mcp.report_delivery._own_email", return_value=OWNER)
		own.start()
		self.addCleanup(own.stop)

	def _restore(self):
		frappe.set_user("Administrator")
		settings = frappe.get_doc("MCP Settings")
		settings.allow_write, settings.allow_email_reports = self._saved
		settings.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		frappe.db.delete("MCP Report Schedule")

	def args(self, **kw):
		return {"kind": "statement", "customer": self.customer, "company": self.company, **kw}

	# ---------------------------------------------------------------- email_report

	def test_tools_are_registered_with_the_right_annotations(self):
		tools = available_tools()
		mail = tools["email_report"]["annotations"]
		self.assertFalse(mail["readOnlyHint"])
		self.assertFalse(mail["destructiveHint"])
		self.assertTrue(mail["openWorldHint"])
		self.assertEqual(tools["schedule_report"]["inputSchema"]["required"], ["action"])
		self.assertEqual(
			tools["schedule_report"]["inputSchema"]["properties"]["frequency"]["enum"],
			["Daily", "Weekly", "Monthly"],
		)

	def test_suggest_recipients_returns_the_party_contacts(self):
		out = call_tool("email_report", {**self.args(), "action": "suggest_recipients"})
		emails = [c["email"] for c in out["contacts"]]
		self.assertIn(CONTACT, emails)
		roles = {c["email"]: c["role"] for c in out["contacts"]}
		self.assertEqual(roles[CONTACT], "billing")

	def test_a_bad_address_is_refused(self):
		with self.assertRaises(ToolError):
			call_tool("email_report", {**self.args(), "to": ["nonsense"]})
		with self.assertRaises(ToolError):
			call_tool("email_report", {**self.args(), "to": [f"u{i}@example.com" for i in range(11)]})

	def test_write_access_is_required(self):
		settings = frappe.get_doc("MCP Settings")
		settings.allow_write = 0
		settings.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		with self.assertRaises(ToolError):
			call_tool("email_report", {**self.args(), "to": [CONTACT]})
		settings.allow_write = 1
		settings.allow_email_reports = 0
		settings.save()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		with self.assertRaises(ToolError) as cm:
			call_tool("email_report", {**self.args(), "to": [CONTACT]})
		self.assertIn("switched off", str(cm.exception))

	def test_sending_puts_the_mail_on_the_party_timeline_with_attachments(self):
		before = frappe.db.count(
			"Communication", {"reference_doctype": "Customer", "reference_name": self.customer}
		)
		out = call_tool(
			"email_report",
			{
				**self.args(),
				"to": [CONTACT],
				"cc": [OUTSIDER],
				"formats": ["pdf", "xlsx"],
				"message": "Hello",
			},
		)
		self.assertEqual(out["sent_to"], [CONTACT])
		self.assertEqual(len(out["attachments"]), 2)
		self.assertTrue(out["subject"].startswith("Statement of Account \u2013 "))
		after = frappe.db.count(
			"Communication", {"reference_doctype": "Customer", "reference_name": self.customer}
		)
		self.assertEqual(after, before + 1)
		comm = frappe.get_all(
			"Communication",
			filters={"reference_doctype": "Customer", "reference_name": self.customer},
			fields=["name", "recipients", "cc"],
			order_by="creation desc",
			limit=1,
		)[0]
		files = frappe.get_all(
			"File",
			filters={"attached_to_doctype": "Communication", "attached_to_name": comm.name},
			pluck="file_name",
		)
		self.assertEqual(sorted(f.rsplit(".", 1)[1] for f in files), ["pdf", "xlsx"])
		queued = frappe.get_all("Email Queue", filters={"communication": comm.name}, pluck="attachments")
		self.assertTrue(queued)
		self.assertEqual(len(json.loads(queued[0])), 2)
		log = frappe.get_all("MCP Request Log", filters={"tool": "email_report"}, limit=1)
		self.assertTrue(log)

	def test_rate_limit(self):
		with patch.object(rd, "MAX_EMAILS_PER_HOUR", 1):
			call_tool("email_report", {**self.args(), "to": [CONTACT]})
			with self.assertRaises(ToolError) as cm:
				call_tool("email_report", {**self.args(), "to": [CONTACT]})
		self.assertIn("most allowed", str(cm.exception))

	# ---------------------------------------------------------------- schedules

	def test_recipient_rules(self):
		args = self.args()
		own = OWNER
		self.assertEqual(rd.check_scheduled_recipients("Administrator", args, [own]), [own])
		# the party's own contact is fine for a statement
		self.assertEqual(rd.check_scheduled_recipients("Administrator", args, [CONTACT]), [CONTACT])
		# a colleague who could read the same report
		self.assertEqual(rd.check_scheduled_recipients("Administrator", args, [OTHER_ADMIN]), [OTHER_ADMIN])
		# anyone else is refused, with a reason
		with self.assertRaises(ToolError) as cm:
			rd.check_scheduled_recipients("Administrator", args, [OUTSIDER])
		self.assertIn("cannot receive", str(cm.exception))
		# a site user who cannot read the report is refused
		with self.assertRaises(ToolError):
			rd.check_scheduled_recipients("Administrator", args, [NOBODY])
		# the contact is only for statements
		with self.assertRaises(ToolError):
			rd.check_scheduled_recipients(
				"Administrator", {"kind": "receivables", "company": self.company}, [CONTACT]
			)

	def _add(self, **kw):
		return call_tool(
			"schedule_report",
			{
				"action": "add",
				"title": "Daily statement",
				**self.args(),
				"hour": 8,
				"formats": ["pdf", "xlsx"],
				**kw,
			},
		)

	def test_add_list_remove_and_run_now(self):
		added = self._add(recipients=[CONTACT])
		name = added["schedule"]["name"]
		self.assertEqual(added["schedule"]["recipients"], [CONTACT])
		self.assertIn("every day at 08:00", added["schedule"]["when"])
		self.assertEqual(len(call_tool("schedule_report", {"action": "list"})["schedules"]), 1)
		sent = call_tool("schedule_report", {"action": "run_now", "name": name})
		self.assertEqual(len(sent["attachments"]), 2)
		queued = frappe.get_all(
			"Email Queue",
			filters={"reference_doctype": "MCP Report Schedule", "reference_name": name},
			pluck="name",
		)
		self.assertTrue(queued)
		message = frappe.db.get_value("Email Queue", queued[0], "message")
		self.assertIn(".pdf", message)
		self.assertIn(".xlsx", message)
		self.assertTrue(frappe.db.get_value("MCP Report Schedule", name, "last_sent"))
		call_tool("schedule_report", {"action": "remove", "title": "daily statement"})
		self.assertEqual(call_tool("schedule_report", {"action": "list"})["schedules"], [])

	def test_add_validates_by_building_and_refuses_outsiders(self):
		with self.assertRaises(ToolError):
			self._add(recipients=[OUTSIDER])
		with self.assertRaises(ToolError):
			self._add(customer="No Such Customer")
		with self.assertRaises(ToolError):
			self._add(frequency="Hourly")
		with self.assertRaises(ToolError):
			self._add(hour=24)
		with self.assertRaises(ToolError):
			self._add(day_of_month="31")
		self.assertEqual(frappe.db.count("MCP Report Schedule"), 0)

	def test_cap_per_user(self):
		with patch.object(rd, "MAX_SCHEDULES_PER_USER", 2):
			self._add(title="one")
			self._add(title="two")
			with self.assertRaises(ToolError) as cm:
				self._add(title="three")
		self.assertIn("most allowed", str(cm.exception))

	def test_scheduled_send_runs_as_owner_once_per_period(self):
		name = self._add()["schedule"]["name"]
		frappe.db.set_value(
			"MCP Report Schedule", name, "creation", datetime(2026, 1, 1), update_modified=False
		)
		frappe.db.commit()
		now = datetime(2026, 12, 6, 9, 30)
		rd.send_due_reports(now)
		rd.send_due_reports(now)  # the same hour again: nothing more
		rd.send_due_reports(datetime(2026, 12, 6, 15, 0))  # same day: nothing more
		mails = frappe.get_all(
			"Email Queue", filters={"reference_doctype": "MCP Report Schedule", "reference_name": name}
		)
		self.assertEqual(len(mails), 1)
		self.assertEqual(frappe.db.get_value("MCP Report Schedule", name, "last_sent"), now)
		rd.send_due_reports(datetime(2026, 12, 7, 9, 0))  # the next day
		mails = frappe.get_all(
			"Email Queue", filters={"reference_doctype": "MCP Report Schedule", "reference_name": name}
		)
		self.assertEqual(len(mails), 2)

	def test_owner_who_lost_access_is_skipped_with_the_reason(self):
		name = self._add()["schedule"]["name"]
		frappe.db.set_value(
			"MCP Report Schedule",
			name,
			{"user": NOBODY, "creation": datetime(2026, 1, 1)},
			update_modified=False,
		)
		frappe.db.commit()
		rd.send_due_reports(datetime(2026, 12, 6, 9, 30))
		self.assertFalse(frappe.get_all("Email Queue", filters={"reference_name": name}))
		error = frappe.db.get_value("MCP Report Schedule", name, "last_error")
		self.assertTrue(error)
		self.assertFalse(frappe.db.get_value("MCP Report Schedule", name, "last_sent"))

	def test_a_new_schedule_does_not_send_at_once(self):
		self._add()
		rd.send_due_reports(frappe.utils.now_datetime())
		self.assertEqual(frappe.db.count("Email Queue", {"reference_doctype": "MCP Report Schedule"}), 0)

	def test_failed_schedule_shows_on_my_day(self):
		from frappe_mcp import day_tools

		name = self._add()["schedule"]["name"]
		frappe.db.set_value(
			"MCP Report Schedule", name, "last_error", "Report is gone", update_modified=False
		)
		items = day_tools._failed_schedules("Administrator", frappe.utils.today())
		self.assertEqual(len(items), 1)
		self.assertEqual(items[0]["severity"], "medium")
		self.assertIn("Scheduled report Daily statement failed: Report is gone", items[0]["title"])

	def test_permission_function_never_returns_none(self):
		doc = frappe._dict(user="Administrator")
		self.assertIs(rd.has_permission(doc, user="Administrator"), True)
		self.assertIs(rd.has_permission(doc, user=NOBODY), False)
		self.assertIs(rd.has_permission(frappe._dict(user=NOBODY), user=NOBODY), True)
