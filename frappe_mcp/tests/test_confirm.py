"""Confirm before posting (MCP 2026-07-28 elicitation): a submit, cancel or delete asks the user first when the
client can show a form; the signed state ties the answer to the user, tool and document."""

import base64
import json
import time
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import api, confirm
from frappe_mcp.tests.test_api import _json, _rpc

V = "2026-07-28"
FORM = {"elicitation": {"form": {}}}


def _call(name, arguments, caps=FORM, extra=None, version=V):
	params = {"name": name, "arguments": arguments, **(extra or {})}
	if version == V:
		params["_meta"] = {api.META_VERSION: V, confirm.CAPABILITIES: caps}
		headers = {"MCP-Protocol-Version": V, "Mcp-Method": "tools/call", "Mcp-Name": name}
	else:
		headers = {"MCP-Protocol-Version": version}
	return _json(_rpc("tools/call", params, headers=headers))["result"]


class TestConfirmInClient(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self._orig_request = getattr(frappe.local, "request", None)
		settings = frappe.get_single("MCP Settings")
		self._orig = {f: settings.get(f) for f in ("allow_write", "write_mode", "confirm_in_client")}
		self._settings(allow_write=1, write_mode="Full", confirm_in_client=1)
		self.todo = frappe.get_doc({"doctype": "ToDo", "description": "mcp confirm test"}).insert()

	def tearDown(self):
		frappe.set_user("Administrator")
		self._settings(**self._orig)
		frappe.local.request = self._orig_request

	def _settings(self, **values):
		# set the fields directly: saving the whole form would also validate unrelated rows of the site
		for field, value in values.items():
			frappe.db.set_single_value("MCP Settings", field, value)
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

	def _args(self):
		return {"doctype": "ToDo", "name": self.todo.name}

	def _ask(self):
		result = _call("delete_document", self._args())
		self.assertEqual(result["resultType"], "input_required")
		return result

	def _reply(self, asked, response):
		return _call(
			"delete_document",
			self._args(),
			extra={"inputResponses": {confirm.KEY: response}, "requestState": asked["requestState"]},
		)

	def test_asks_first_and_does_nothing_yet(self):
		result = self._ask()
		form = result["inputRequests"][confirm.KEY]
		self.assertEqual(form["method"], "elicitation/create")
		self.assertEqual(form["params"]["mode"], "form")
		self.assertIn(f"Delete ToDo {self.todo.name}", form["params"]["message"])
		self.assertEqual(form["params"]["requestedSchema"]["properties"][confirm.KEY]["type"], "boolean")
		self.assertTrue(frappe.db.exists("ToDo", self.todo.name))

	def test_yes_goes_ahead(self):
		result = self._reply(self._ask(), {"action": "accept", "content": {confirm.KEY: True}})
		self.assertEqual(result["resultType"], "complete")
		self.assertFalse(result["isError"])
		self.assertFalse(frappe.db.exists("ToDo", self.todo.name))

	def test_no_decline_or_cancel_stops(self):
		for response in (
			{"action": "accept", "content": {confirm.KEY: False}},
			{"action": "decline"},
			{"action": "cancel"},
		):
			result = self._reply(self._ask(), response)
			self.assertTrue(result["isError"], response)
			self.assertIn("chose not to delete", result["content"][0]["text"])
			self.assertTrue(frappe.db.exists("ToDo", self.todo.name))

	def test_state_bound_to_the_document(self):
		asked = self._ask()
		other = frappe.get_doc({"doctype": "ToDo", "description": "other"}).insert()
		result = _call(
			"delete_document",
			{"doctype": "ToDo", "name": other.name},
			extra={
				"inputResponses": {confirm.KEY: {"action": "accept", "content": {confirm.KEY: True}}},
				"requestState": asked["requestState"],
			},
		)
		# a yes for one document never deletes another: it asks again
		self.assertEqual(result["resultType"], "input_required")
		self.assertTrue(frappe.db.exists("ToDo", other.name))

	def test_tampered_or_expired_state_asks_again(self):
		asked = self._ask()
		raw, mac = asked["requestState"].split(".")
		# change what it says: Python before 3.13 ignores a character added after the padding
		payload = json.loads(base64.urlsafe_b64decode(raw))
		payload["exp"] += 3600
		changed = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
		forged = {**asked, "requestState": base64.urlsafe_b64encode(changed).decode() + "." + mac}
		self.assertEqual(
			self._reply(forged, {"action": "accept", "content": {confirm.KEY: True}})["resultType"],
			"input_required",
		)
		with patch.object(confirm.time, "time", return_value=time.time() + confirm.TTL_SECONDS + 5):
			result = self._reply(asked, {"action": "accept", "content": {confirm.KEY: True}})
		self.assertEqual(result["resultType"], "input_required")
		self.assertTrue(frappe.db.exists("ToDo", self.todo.name))

	def test_state_bound_to_the_user(self):
		asked = self._ask()
		state = asked["requestState"]
		self.assertTrue(confirm._verify(state, "Administrator", "delete_document", self._args()))
		self.assertFalse(confirm._verify(state, "someone@example.com", "delete_document", self._args()))
		self.assertFalse(confirm._verify(state, "Administrator", "cancel_document", self._args()))

	def test_runs_as_before_without_a_form(self):
		# no elicitation declared on the call
		result = _call("delete_document", self._args(), caps={})
		self.assertEqual(result["resultType"], "complete")
		self.assertFalse(frappe.db.exists("ToDo", self.todo.name))

	def test_older_protocol_runs_as_before(self):
		result = _call("delete_document", self._args(), version="2025-11-25")
		self.assertNotIn("resultType", result)
		self.assertFalse(frappe.db.exists("ToDo", self.todo.name))

	def test_setting_off_runs_as_before(self):
		self._settings(confirm_in_client=0)
		result = _call("delete_document", self._args())
		self.assertEqual(result["resultType"], "complete")
		self.assertFalse(frappe.db.exists("ToDo", self.todo.name))

	def test_never_asks_for_a_change_the_settings_refuse(self):
		self._settings(allow_write=0)
		result = _call("delete_document", self._args())
		self.assertEqual(result["resultType"], "complete")
		self.assertTrue(result["isError"])
		self._settings(allow_write=1, write_mode="Drafts Only")
		self.assertFalse(
			confirm.applies(
				frappe.get_cached_doc("MCP Settings"),
				"submit_document",
				{"_meta": {confirm.CAPABILITIES: FORM}},
				True,
			)
		)

	def test_reads_never_ask(self):
		result = _call("site_info", {})
		self.assertEqual(result["resultType"], "complete")

	def test_empty_elicitation_means_form(self):
		self.assertTrue(confirm.wants_form({"_meta": {confirm.CAPABILITIES: {"elicitation": {}}}}))
		self.assertFalse(confirm.wants_form({"_meta": {confirm.CAPABILITIES: {"elicitation": {"url": {}}}}}))
		self.assertFalse(confirm.wants_form({"_meta": {}}))

	def test_message_shows_party_amount_and_date(self):
		if "erpnext" not in frappe.get_installed_apps():
			self.skipTest("ERPNext is not installed")
		name = frappe.db.get_value("Sales Invoice", {"docstatus": 1}, "name")
		if not name:
			self.skipTest("no submitted Sales Invoice")
		text = confirm._summary("Sales Invoice", name)
		values = frappe.db.get_value("Sales Invoice", name, ["customer_name", "posting_date"], as_dict=True)
		self.assertIn(values.customer_name, text)
		self.assertIn(str(values.posting_date), text)
		self.assertIn(json.dumps(name)[1:-1], text)

	def test_booking_bank_lines_asks_only_when_it_posts(self):
		lines = [
			{"date": "2026-12-20", "amount": 14000, "type": "debit", "reference": "X"},
			{"date": "2026-12-21", "amount": 8500, "type": "credit", "reference": "Y"},
		]
		with patch.object(api, "call_tool", return_value={}) as ran:
			asked = _call("book_bank_lines", {"statement_lines": lines, "submit": True})
			self.assertEqual(asked["resultType"], "input_required")
			message = asked["inputRequests"][confirm.KEY]["params"]["message"]
			self.assertIn("Book 2 bank lines", message)
			self.assertIn("14,000", message)
			ran.assert_not_called()
			self.assertEqual(_call("book_bank_lines", {"statement_lines": lines})["resultType"], "complete")
			ran.assert_called_once()
