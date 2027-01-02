import json
import unittest
import uuid
from unittest.mock import patch

import frappe
import requests
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, now_datetime

from frappe_mcp import phones
from frappe_mcp.api import METHOD_NOT_FOUND
from frappe_mcp.approval_tools import count_waiting
from frappe_mcp.guards import ToolError
from frappe_mcp.tests import test_workflow_guard as flow
from frappe_mcp.tests.test_workflow_guard import BOSS, BOSS_USER, DT, MAKER_USER, POSTED
from frappe_mcp.tools import available_tools, call_tool

KEY = "k" * 43


class Answer:
	def __init__(self, results, status=200):
		self.status_code, self.results = status, results

	def json(self):
		return {"results": self.results}


class Relay:
	"""crenya's server: remembers what the site said, answers what the test wants."""

	def __init__(self):
		self.calls, self.answer = [], "sent"

	def post(self, url, json=None, timeout=None):
		self.calls.append((url, json))
		if self.answer == "down":
			raise requests.ConnectionError
		return Answer([self.answer] * len(json["keys"]))


def _settings():
	return frappe._dict(allow_phone_notifications=1)


def _on(user, key=KEY, slot=None, **kw):
	slot = slot or str(uuid.uuid4())
	phones.register(_settings(), user, {"action": "on", "slot": slot, "key": key, "platform": "ios", **kw})
	return slot


def _rows(user):
	return frappe.get_all(phones.DOCTYPE, {"user": user}, ["name", "last_sent", "waiting_since"])


class _Phones:
	def start_phones(self):
		frappe.db.delete(phones.DOCTYPE)
		frappe.db.set_single_value("MCP Settings", "allow_phone_notifications", 1)
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		self.relay = Relay()
		self.jobs = []
		for target, new in (
			("frappe_mcp.phones.requests.post", self.relay.post),
			("frappe_mcp.phones.frappe.enqueue", lambda m, **kw: self.jobs.append((m, kw))),
			("frappe_mcp.api._check_access", lambda settings, user: None),
			# a job commits and rolls back; the test keeps its own transaction
			("frappe_mcp.phones.frappe.db.commit", lambda: None),
		):
			p = patch(target, new)
			p.start()
			self.addCleanup(p.stop)

	def work(self):
		"""Run the queued jobs, as a worker would."""
		jobs, self.jobs = self.jobs, []
		user = frappe.session.user
		frappe.set_user("Administrator")
		for method, kw in jobs:
			kw = {k: v for k, v in kw.items() if k not in ("queue", "enqueue_after_commit")}
			frappe.get_attr(method)(**kw)
		frappe.set_user(user)
		return jobs


class TestRing(_Phones, flow.TestWorkflowGuard):
	"""An order that starts to wait; the setup (a two-step order workflow) is the workflow guard's."""

	for _name in [n for n in dir(flow.TestWorkflowGuard) if n.startswith("test_")]:
		locals()[_name] = None
	del _name

	def setUp(self):
		super().setUp()
		self.start_phones()

	def _submit_for_approval(self):
		"""What Frappe does when a document reaches a state somebody must act on."""
		frappe.db.delete("Workflow Action", {"reference_name": self.name})
		doc = frappe.get_doc(DT, self.name)
		action = frappe.get_doc(
			{
				"doctype": "Workflow Action",
				"reference_doctype": DT,
				"reference_name": self.name,
				"workflow_state": doc.state,
				"status": "Open",
				"permitted_roles": [{"role": r} for r in frappe.get_roles(BOSS_USER) if r.startswith("_MCP")],
			}
		)
		action.insert(ignore_permissions=True)

	def test_the_approver_is_told_and_nothing_about_the_document_leaves(self):
		_on(BOSS_USER)
		_on(MAKER_USER, key="m" * 43)
		self._submit_for_approval()
		self.work()
		((url, body),) = self.relay.calls
		self.assertEqual(url, "https://api.crenya.ai/push/send")
		self.assertEqual(body, {"keys": [KEY], "kind": "approval", "count": body["count"]})
		self.assertGreaterEqual(body["count"], 1)
		self.assertNotIn(self.name, json.dumps(body))
		self.assertTrue(_rows(BOSS_USER)[0].last_sent)
		self.assertIsNone(_rows(MAKER_USER)[0].last_sent)

	def test_who_sent_it_on_is_not_told(self):
		_on(BOSS_USER)
		frappe.set_user(BOSS_USER)
		self._submit_for_approval()
		self.work()
		self.assertEqual(self.relay.calls, [])

	def test_a_rush_rings_once_and_the_rest_follows(self):
		_on(BOSS_USER)
		for _i in range(3):
			self._submit_for_approval()
		self.work()
		self.assertEqual(len(self.relay.calls), 1)
		(row,) = _rows(BOSS_USER)
		self.assertTrue(row.waiting_since)
		phones._set(row.name, last_sent=add_to_date(now_datetime(), minutes=-5))
		phones.send_waiting()
		self.assertEqual(len(self.relay.calls), 2)
		self.assertIsNone(_rows(BOSS_USER)[0].waiting_since)
		phones.send_waiting()
		self.assertEqual(len(self.relay.calls), 2)

	def test_decided_before_it_could_ring(self):
		_on(BOSS_USER)
		self._submit_for_approval()
		frappe.db.set_value(DT, self.name, {"state": POSTED, "docstatus": 1})
		self.work()
		self.assertEqual(self.relay.calls, [])

	def test_decided_while_it_was_held_back(self):
		_on(BOSS_USER)
		phones._mark(_rows(BOSS_USER), now_datetime())
		with patch("frappe_mcp.approval_tools.count_waiting", return_value=0):
			phones.send_waiting()
		self.assertEqual(self.relay.calls, [])
		self.assertIsNone(_rows(BOSS_USER)[0].waiting_since)

	def test_rows_of_deleted_documents_are_not_counted_and_do_not_hide_the_rest(self):
		for i in range(25):
			frappe.get_doc(
				{
					"doctype": "Workflow Action",
					"reference_doctype": DT,
					"reference_name": f"gone-{i}",
					"status": "Open",
					"permitted_roles": [{"role": BOSS}],
				}
			).insert(ignore_permissions=True, ignore_links=True)
		frappe.db.delete("Workflow Action", {"reference_name": self.name})
		self._submit_for_approval()
		frappe.set_user(BOSS_USER)
		listed = call_tool("waiting_approvals", {"limit": 20})["approvals"]
		self.assertEqual(count_waiting(), min(len(listed), 20))
		self.assertIn(self.name, [c["name"] for c in listed])

	def test_crenya_down_is_tried_again_for_an_hour(self):
		_on(BOSS_USER)
		self._submit_for_approval()
		self.relay.answer = "down"
		self.work()
		(row,) = _rows(BOSS_USER)
		self.assertTrue(row.waiting_since)
		self.assertIsNone(row.last_sent)
		phones._set(row.name, waiting_since=add_to_date(now_datetime(), minutes=-70))
		phones.send_waiting()
		self.assertIsNone(_rows(BOSS_USER)[0].waiting_since)

	def test_a_phone_without_the_app_is_forgotten(self):
		_on(BOSS_USER)
		self._submit_for_approval()
		self.relay.answer = "gone"
		self.work()
		self.assertEqual(_rows(BOSS_USER), [])

	def test_switched_off_for_the_site(self):
		_on(BOSS_USER)
		frappe.db.set_single_value("MCP Settings", "allow_phone_notifications", 0)
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		self._submit_for_approval()
		self.work()
		self.assertEqual(self.relay.calls, [])

	def test_no_phone_no_work(self):
		self._submit_for_approval()
		self.assertEqual(self.jobs, [])

	def test_a_broken_queue_does_not_stop_the_document(self):
		_on(BOSS_USER)
		with patch("frappe_mcp.phones.frappe.enqueue", side_effect=ConnectionError):
			self._submit_for_approval()
		self.assertTrue(frappe.db.exists("Workflow Action", {"reference_name": self.name}))


class TestPhone(_Phones, FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.start_phones()

	def test_on_status_off(self):
		slot = _on("Administrator")
		ask = {"slot": slot}
		self.assertTrue(phones.register(_settings(), "Administrator", {**ask, "action": "status"})["on"])
		_on("Administrator", slot=slot, key="n" * 43)
		self.assertEqual(len(_rows("Administrator")), 1)
		self.assertFalse(phones.register(_settings(), "Administrator", {**ask, "action": "off"})["on"])
		self.assertEqual(_rows("Administrator"), [])

	def test_nobody_reaches_another_users_phone(self):
		slot = _on("Administrator")
		phones.register(_settings(), BOSS_USER, {"action": "off", "slot": slot})
		self.assertEqual(len(_rows("Administrator")), 1)
		self.assertFalse(phones.register(_settings(), BOSS_USER, {"action": "status", "slot": slot})["on"])

	def test_the_key_is_not_kept_readable(self):
		_on("Administrator")
		self.assertNotIn(KEY, frappe.db.get_value(phones.DOCTYPE, {"user": "Administrator"}, "push_key"))

	def test_refusals(self):
		good = {"action": "on", "slot": str(uuid.uuid4()), "key": KEY, "platform": "ios"}
		for bad in ({"slot": "x"}, {"key": "short"}, {"key": None}, {"platform": "web"}, {"action": "x"}):
			with self.assertRaises(ToolError):
				phones.register(_settings(), "Administrator", {**good, **bad})
		with self.assertRaises(ToolError):
			phones.register(_settings(), "Guest", good)
		with self.assertRaises(ToolError):
			phones.register(frappe._dict(allow_phone_notifications=0), "Administrator", good)

	def test_only_so_many_phones(self):
		for _i in range(phones.MAX_PHONES_PER_USER + 3):
			_on("Administrator")
		self.assertEqual(len(_rows("Administrator")), phones.MAX_PHONES_PER_USER)

	def test_a_followed_number_rings(self):
		_on("Administrator")
		phones.on_metric_alert("Administrator")
		self.work()
		self.assertEqual(self.relay.calls[0][1], {"keys": [KEY], "kind": "alert", "count": 1})

	def test_never_offered_to_a_model(self):
		self.assertFalse([t for t in available_tools() if "phone" in t])

	def test_through_the_endpoint(self):
		from frappe_mcp.tests.test_api import _json, _rpc

		slot = str(uuid.uuid4())
		ask = {"action": "on", "slot": slot, "key": KEY, "platform": "android"}
		self.assertTrue(_json(_rpc(phones.METHOD, ask))["result"]["on"])
		error = _json(_rpc(phones.METHOD, {**ask, "slot": "x"}))["error"]
		self.assertNotEqual(error["code"], METHOD_NOT_FOUND)


@unittest.skipUnless("hrms" in frappe.get_installed_apps(), "HRMS is not installed")
class TestHrRings(FrappeTestCase):
	def _leave(self, before=None, **kw):
		doc = frappe._dict(
			doctype="Leave Application", name="L", docstatus=0, status="Open", leave_approver="a"
		)
		doc.update(kw)
		doc.get_doc_before_save = lambda: before
		with (
			patch("frappe_mcp.phones._tell_later") as tell,
			patch("frappe_mcp.approval_tools._has_workflow", return_value=None),
		):
			phones.on_hr_document(doc)
		return tell.called

	def test_new_or_moved_to_another_approver(self):
		self.assertTrue(self._leave())
		self.assertTrue(self._leave(before=frappe._dict(status="Open", leave_approver="b")))
		self.assertFalse(self._leave(before=frappe._dict(status="Open", leave_approver="a")))
		self.assertFalse(self._leave(status="Approved"))
		self.assertFalse(self._leave(leave_approver=None))
