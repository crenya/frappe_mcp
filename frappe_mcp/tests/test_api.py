import json
import re
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

import frappe_mcp
from frappe_mcp import api, audit
from frappe_mcp.tools import TOOLS, available_tools

API_USER = "mcp_api_user@example.com"
API_ROLE = "_MCP API Reader"
GATE_ROLE = "_MCP Gate Role"
_MISSING = object()


def _request(method="POST", body=_MISSING, raw=None, headers=None):
	if raw is None and body is not _MISSING:
		raw = json.dumps(body)
	builder = EnvironBuilder(
		method=method,
		path="/api/method/frappe_mcp.api.mcp",
		data=raw,
		headers=headers or {},
		content_type="application/json",
	)
	frappe.local.request = Request(builder.get_environ())
	return api.mcp()


def _rpc(method, params=None, id=1, **kw):
	msg = {"jsonrpc": "2.0", "method": method}
	if id is not None:
		msg["id"] = id
	if params is not None:
		msg["params"] = params
	return _request(body=msg, **kw)


def _json(response):
	return json.loads(response.get_data(as_text=True))


class TestMCPEndpoint(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		for role in (API_ROLE, GATE_ROLE):
			if not frappe.db.exists("Role", role):
				frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert()
		if not frappe.db.exists("User", API_USER):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": API_USER,
					"first_name": "MCP API",
					"send_welcome_email": 0,
					"user_type": "System User",
					"roles": [{"role": API_ROLE}],
				}
			).insert()

	def setUp(self):
		self._orig_request = getattr(frappe.local, "request", None)
		settings = frappe.get_single("MCP Settings")
		self._orig_settings = {
			"enabled": settings.enabled,
			"log_requests": settings.log_requests,
			"allowed_roles": [r.role for r in settings.allowed_roles],
		}
		frappe.set_user("Administrator")

	def tearDown(self):
		frappe.set_user("Administrator")
		self._set_settings(**self._orig_settings)
		frappe.local.request = self._orig_request

	def _set_settings(self, enabled=None, log_requests=None, allowed_roles=None):
		current_user = frappe.session.user
		frappe.set_user("Administrator")
		settings = frappe.get_single("MCP Settings")
		if enabled is not None:
			settings.enabled = enabled
		if log_requests is not None:
			settings.log_requests = log_requests
		if allowed_roles is not None:
			settings.set("allowed_roles", [{"role": r} for r in allowed_roles])
		settings.save()
		frappe.set_user(current_user)

	# --- HTTP level -------------------------------------------------------

	def test_get_and_delete_return_405(self):
		for method in ("GET", "DELETE"):
			res = _request(method=method)
			self.assertEqual(res.status_code, 405, method)
			self.assertEqual(res.headers.get("Allow"), "POST")
			self.assertEqual(_json(res)["error"]["code"], -32000)

	def test_get_405_even_for_guest(self):
		frappe.set_user("Guest")
		self.assertEqual(_request(method="GET").status_code, 405)

	def test_guest_gets_401_with_resource_metadata(self):
		frappe.set_user("Guest")
		res = _rpc("initialize", {"protocolVersion": "2025-06-18"})
		self.assertEqual(res.status_code, 401)
		expected = f'Bearer resource_metadata="{frappe.utils.get_url()}/.well-known/oauth-protected-resource/api/method/frappe_mcp.api.mcp"'
		self.assertEqual(res.headers.get("WWW-Authenticate"), expected)
		self.assertEqual(res.headers.get("Content-Type"), "application/json")
		self.assertIn("error", _json(res))

	def test_disabled_returns_503(self):
		self._set_settings(enabled=0)
		res = _rpc("ping")
		self.assertEqual(res.status_code, 503)
		body = _json(res)
		self.assertEqual(body["jsonrpc"], "2.0")
		self.assertIn("error", body)

	def test_role_restriction_403(self):
		self._set_settings(allowed_roles=[GATE_ROLE], log_requests=1)
		frappe.set_user(API_USER)
		res = _rpc("tools/list")
		self.assertEqual(res.status_code, 403)
		self.assertIn("error", _json(res))
		frappe.set_user("Administrator")
		self.assertTrue(
			frappe.db.exists(
				"MCP Request Log", {"user": API_USER, "status": "Denied", "method": "tools/list"}
			)
		)

	def test_role_restriction_allows_member(self):
		self._set_settings(allowed_roles=[API_ROLE])
		frappe.set_user(API_USER)
		self.assertEqual(_rpc("ping").status_code, 200)

	def test_website_user_denied_when_no_roles_configured(self):
		self._set_settings(allowed_roles=[])
		frappe.set_user("Administrator")
		frappe.db.set_value("User", API_USER, "user_type", "Website User")
		try:
			frappe.set_user(API_USER)
			self.assertEqual(_rpc("ping").status_code, 403)
		finally:
			frappe.set_user("Administrator")
			frappe.db.set_value("User", API_USER, "user_type", "System User")

	def test_invalid_json(self):
		res = _request(raw="{not json")
		self.assertEqual(res.status_code, 400)
		self.assertEqual(_json(res)["error"]["code"], -32700)

	def test_rejected_notification_400(self):
		# a message without an id that we cannot accept: HTTP 400, JSON-RPC error body with id null
		res = _request(body={"method": "notifications/initialized"})
		self.assertEqual(res.status_code, 400)
		body = _json(res)
		self.assertEqual(body["error"]["code"], -32600)
		self.assertIsNone(body["id"])
		res = _request(body={"jsonrpc": "2.0"})
		self.assertEqual(res.status_code, 400)

	def test_batch_rejected(self):
		res = _request(body=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
		body = _json(res)
		self.assertEqual(body["error"]["code"], -32600)
		self.assertIn("batch", body["error"]["message"].lower())

	def test_invalid_request(self):
		self.assertEqual(_json(_request(body={"id": 1}))["error"]["code"], -32600)
		self.assertEqual(_json(_request(body="ping"))["error"]["code"], -32600)

	# --- protocol ---------------------------------------------------------

	def test_initialize_echoes_supported_version(self):
		res = _rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}})
		self.assertEqual(res.status_code, 200)
		self.assertEqual(res.headers.get("Content-Type"), "application/json")
		body = _json(res)
		self.assertEqual(body["id"], 1)
		result = body["result"]
		self.assertEqual(result["protocolVersion"], "2025-03-26")
		self.assertEqual(
			result["capabilities"],
			{
				"tools": {"listChanged": False},
				"prompts": {"listChanged": False},
				"experimental": {
					"crenya/mask_text": {"always": False},
					"crenya/phone": {"allowed": True},
				},
			},
		)
		self.assertEqual(
			result["serverInfo"],
			{"name": "frappe_mcp", "title": "crenyaMCP", "version": frappe_mcp.__version__},
		)
		self.assertIn("describe_doctype", result["instructions"])

	def test_initialize_falls_back_to_latest(self):
		result = _json(_rpc("initialize", {"protocolVersion": "1999-01-01"}))["result"]
		self.assertEqual(result["protocolVersion"], "2025-11-25")
		result = _json(_rpc("initialize"))["result"]
		self.assertEqual(result["protocolVersion"], "2025-11-25")
		for version in ("2025-06-18", "2025-03-26"):  # older clients keep their version
			result = _json(_rpc("initialize", {"protocolVersion": version}))["result"]
			self.assertEqual(result["protocolVersion"], version)

	def test_ping(self):
		body = _json(_rpc("ping", id="abc"))
		self.assertEqual(body, {"jsonrpc": "2.0", "id": "abc", "result": {}})

	def test_notification_returns_202(self):
		res = _rpc("notifications/initialized", id=None)
		self.assertEqual(res.status_code, 202)
		self.assertEqual(res.get_data(), b"")

	def test_unknown_method(self):
		self.assertEqual(_json(_rpc("resources/list"))["error"]["code"], -32601)

	def test_tools_list(self):
		tools = _json(_rpc("tools/list"))["result"]["tools"]
		self.assertEqual({t["name"] for t in tools}, set(available_tools()))
		for tool in tools:
			self.assertTrue(tool["description"])
			self.assertEqual(tool["inputSchema"]["type"], "object")
			self.assertIs(
				tool["annotations"]["readOnlyHint"], TOOLS[tool["name"]]["annotations"]["readOnlyHint"]
			)
			# only these reach outside the site (emailing a report, reading docs.frappe.io)
			self.assertIs(
				tool["annotations"]["openWorldHint"],
				tool["name"] in ("save_agent_report", "email_report", "frappe_docs"),
			)
			self.assertTrue(tool["annotations"]["title"])
			for path in _untyped(tool["inputSchema"]):
				self.fail(f"{tool['name']}: parameter {path} has no type")

	def test_tools_call_success(self):
		frappe.get_doc({"doctype": "ToDo", "description": "_mcp api todo"}).insert()
		body = _json(_rpc("tools/call", {"name": "count_documents", "arguments": {"doctype": "ToDo"}}))
		result = body["result"]
		self.assertIs(result["isError"], False)
		self.assertEqual(result["structuredContent"]["doctype"], "ToDo")
		self.assertGreaterEqual(result["structuredContent"]["count"], 1)
		self.assertEqual(result["content"][0]["type"], "text")
		self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])

	def test_tools_call_tool_error_is_result(self):
		body = _json(
			_rpc("tools/call", {"name": "get_document", "arguments": {"doctype": "User", "name": "x"}})
		)
		self.assertNotIn("error", body)
		result = body["result"]
		self.assertIs(result["isError"], True)
		self.assertIn("not available", result["content"][0]["text"])

	def test_tools_call_bad_arguments_is_result(self):
		result = _json(_rpc("tools/call", {"name": "count_documents", "arguments": {"sql": "x"}}))["result"]
		self.assertIs(result["isError"], True)

	def test_tools_call_unknown_tool(self):
		body = _json(_rpc("tools/call", {"name": "drop_everything", "arguments": {}}))
		self.assertEqual(body["error"]["code"], -32602)

	def test_tools_call_invalid_params(self):
		for params in ({}, {"name": 5}, {"name": "count_documents", "arguments": [1]}, None):
			body = _json(_rpc("tools/call", params))
			self.assertEqual(body["error"]["code"], -32602, params)

	# --- logging ----------------------------------------------------------

	def test_log_row_written(self):
		self._set_settings(log_requests=1)
		frappe.get_doc({"doctype": "ToDo", "description": "_mcp api log todo"}).insert()
		_rpc(
			"tools/call",
			{"name": "search_documents", "arguments": {"doctype": "ToDo", "fields": ["name"], "limit": 2}},
		)
		log = frappe.get_last_doc("MCP Request Log")
		self.assertEqual(log.user, "Administrator")
		self.assertEqual(log.method, "tools/call")
		self.assertEqual(log.tool, "search_documents")
		self.assertEqual(log.status, "Success")
		self.assertEqual(json.loads(log.arguments)["doctype"], "ToDo")
		self.assertGreaterEqual(log.row_count, 1)
		self.assertLessEqual(log.row_count, 2)
		self.assertIsNotNone(log.duration_ms)

	def test_log_error_row_and_truncation(self):
		self._set_settings(log_requests=1)
		_rpc("tools/call", {"name": "get_document", "arguments": {"doctype": "User", "name": "x" * 5000}})
		log = frappe.get_last_doc("MCP Request Log")
		self.assertEqual(log.status, "Error")
		self.assertTrue(log.error)
		self.assertLessEqual(len(log.arguments), 2000)

	def test_read_tool_log_redacts_secrets(self):
		self._set_settings(log_requests=1)
		_rpc(
			"tools/call",
			{
				"name": "search_documents",
				"arguments": {"doctype": "ToDo", "filters": {"password": "hunter2"}, "api_key": "hunter3"},
			},
		)
		log = frappe.get_last_doc("MCP Request Log")
		self.assertEqual(log.tool, "search_documents")
		self.assertNotIn("hunter2", log.arguments)
		self.assertNotIn("hunter3", log.arguments)

	def test_write_call_logged_once(self):
		self._set_settings(log_requests=1)
		settings = frappe.get_single("MCP Settings")
		orig = settings.allow_write
		settings.allow_write = 1
		settings.save()
		self.addCleanup(self._set_allow_write, orig)
		before = frappe.db.count("MCP Request Log", {"tool": "create_document"})
		body = _json(
			_rpc(
				"tools/call",
				{
					"name": "create_document",
					"arguments": {"doctype": "ToDo", "values": {"description": "_mcp log once"}},
				},
			)
		)
		self.assertFalse(body["result"]["isError"], body)
		self.assertEqual(frappe.db.count("MCP Request Log", {"tool": "create_document"}), before + 1)

	def test_write_call_falls_back_to_generic_log(self):
		# if the detailed write row cannot be stored, the endpoint still writes its generic row
		self._set_settings(log_requests=1)
		settings = frappe.get_single("MCP Settings")
		orig = settings.allow_write
		settings.allow_write = 1
		settings.save()
		self.addCleanup(self._set_allow_write, orig)
		real_insert = audit._insert

		def failing_detailed_row(**fields):
			if fields.get("reference_doctype"):
				raise frappe.ValidationError("log table unavailable")
			return real_insert(**fields)

		before = frappe.db.count("MCP Request Log", {"tool": "create_document"})
		with (
			patch.object(audit, "_insert", side_effect=failing_detailed_row),
			patch.object(audit, "_log_failure"),
		):
			body = _json(
				_rpc(
					"tools/call",
					{
						"name": "create_document",
						"arguments": {"doctype": "ToDo", "values": {"description": "_mcp log fallback"}},
					},
				)
			)
		self.assertFalse(body["result"]["isError"], body)
		self.assertEqual(frappe.db.count("MCP Request Log", {"tool": "create_document"}), before + 1)

	def _set_allow_write(self, value):
		frappe.set_user("Administrator")
		settings = frappe.get_single("MCP Settings")
		settings.allow_write = value
		settings.save()

	def test_tools_list_is_byte_stable(self):
		# clients cache the prompt prefix the tool list starts: the same user must get the very same
		# bytes on every call (sorted by name, nothing dynamic such as dates or counts in it)
		first = _json(_rpc("tools/list"))["result"]
		second = _json(_rpc("tools/list"))["result"]
		self.assertEqual(json.dumps(first, sort_keys=False), json.dumps(second, sort_keys=False))
		names = [t["name"] for t in first["tools"]]
		self.assertEqual(names, sorted(names))
		text = json.dumps(first["tools"])
		self.assertNotIn(frappe.utils.today(), text)
		self.assertNotRegex(text, r"\b20\d\d-\d\d-\d\d\b")
		self.assertNotIn(frappe.local.site, text)

	def test_descriptions_only_describe_the_tool(self):
		# Connector directories reject tool descriptions that instruct the model or point to other
		# tools; that guidance lives in the server instructions instead.
		tools = _json(_rpc("tools/list"))["result"]["tools"]
		names = {t["name"] for t in tools}
		for tool in tools:
			texts = [tool["description"]] + [
				p.get("description", "") for p in (tool["inputSchema"].get("properties") or {}).values()
			]
			for text in texts:
				others = {n for n in names - {tool["name"]} if re.search(rf"\b{n}\b", text)}
				self.assertFalse(others, f"{tool['name']} mentions {others}")
				self.assertNotIn("before retrying", text, tool["name"])
		instructions = _json(_rpc("initialize", {"protocolVersion": "2025-06-18"}))["result"]["instructions"]
		self.assertIn(api.RETRY_HINT, instructions)
		self.assertIn("search for the document before retrying", api.RETRY_HINT)

	def test_no_log_when_disabled(self):
		self._set_settings(log_requests=0)
		before = frappe.db.count("MCP Request Log")
		_rpc("tools/call", {"name": "count_documents", "arguments": {"doctype": "ToDo"}})
		self.assertEqual(frappe.db.count("MCP Request Log"), before)

	def test_guest_not_logged(self):
		self._set_settings(log_requests=1)
		before = frappe.db.count("MCP Request Log")
		frappe.set_user("Guest")
		_rpc("tools/call", {"name": "count_documents", "arguments": {"doctype": "ToDo"}})
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.count("MCP Request Log"), before)

	def test_logging_failure_does_not_break_response(self):
		self._set_settings(log_requests=1)
		orig = audit._insert

		def boom(**kwargs):
			raise RuntimeError("log store down")

		audit._insert = boom
		try:
			body = _json(_rpc("tools/call", {"name": "count_documents", "arguments": {"doctype": "ToDo"}}))
		finally:
			audit._insert = orig
		self.assertIs(body["result"]["isError"], False)


class TestStatelessProtocol(FrappeTestCase):
	"""MCP 2026-07-28: no handshake; each request names its version in a header and in _meta."""

	V = "2026-07-28"

	def setUp(self):
		frappe.set_user("Administrator")

	def _call(self, method, params=None, headers=None, meta=True):
		params = dict(params or {})
		if meta:
			params["_meta"] = {api.META_VERSION: self.V}
		hdrs = {"MCP-Protocol-Version": self.V, "Mcp-Method": method}
		if method in api.NAMED_METHODS:
			hdrs["Mcp-Name"] = params.get("name")
		hdrs.update(headers or {})
		return _rpc(method, params, headers={k: v for k, v in hdrs.items() if v is not None})

	def test_discover(self):
		body = _json(self._call("server/discover"))
		result = body["result"]
		self.assertEqual(result["supportedVersions"][0], self.V)
		self.assertIn("2025-11-25", result["supportedVersions"])
		self.assertEqual(result["serverInfo"]["title"], "crenyaMCP")
		self.assertEqual(result["resultType"], "complete")
		self.assertEqual(result["_meta"][api.META_SERVER_INFO]["name"], "frappe_mcp")

	def test_tools_list_is_cacheable_per_user_and_sorted(self):
		result = _json(self._call("tools/list"))["result"]
		self.assertEqual(result["cacheScope"], "private")
		self.assertGreater(result["ttlMs"], 0)
		names = [t["name"] for t in result["tools"]]
		self.assertEqual(names, sorted(names))

	def test_tools_call_without_initialize(self):
		response = self._call("tools/call", {"name": "site_info", "arguments": {}})
		result = _json(response)["result"]
		self.assertFalse(result["isError"])
		self.assertEqual(result["resultType"], "complete")

	def test_unsupported_version_is_400_with_the_list(self):
		response = _rpc("tools/list", {}, headers={"MCP-Protocol-Version": "2099-01-01"})
		self.assertEqual(response.status_code, 400)
		error = _json(response)["error"]
		self.assertEqual(error["code"], api.UNSUPPORTED_PROTOCOL_VERSION)
		self.assertIn(self.V, error["data"]["supported"])

	def test_header_mismatches_are_400(self):
		for headers, params in (
			({"Mcp-Method": "prompts/list"}, None),
			({"MCP-Protocol-Version": "2025-11-25"}, None),
		):
			response = self._call("tools/list", params, headers=headers)
			self.assertEqual(response.status_code, 400, headers)
			self.assertEqual(_json(response)["error"]["code"], api.HEADER_MISMATCH)
		response = self._call(
			"tools/call", {"name": "site_info", "arguments": {}}, headers={"Mcp-Name": "other"}
		)
		self.assertEqual(response.status_code, 400)

	def test_base64_header_values(self):
		import base64

		encoded = "=?base64?" + base64.b64encode(b"tools/list").decode() + "?="
		response = self._call("tools/list", headers={"Mcp-Method": encoded})
		self.assertEqual(response.status_code, 200)

	def test_old_clients_unchanged(self):
		result = _json(_rpc("initialize", {"protocolVersion": "2025-11-25"}))["result"]
		self.assertEqual(result["protocolVersion"], "2025-11-25")
		self.assertNotIn("resultType", result)
		result = _json(_rpc("initialize", {"protocolVersion": self.V}))["result"]
		self.assertEqual(result["protocolVersion"], "2025-11-25")  # a handshake only negotiates 2025 versions
		self.assertNotIn("cacheScope", _json(_rpc("tools/list"))["result"])


def _untyped(node, path=""):
	"""Schema paths without a "type" (connector directories reject them), e.g. an enum on its own."""
	if not isinstance(node, dict):
		return []
	found = []
	if path and "type" not in node and not any(k in node for k in ("anyOf", "oneOf", "allOf", "$ref")):
		found.append(path)
	for key, child in (node.get("properties") or {}).items():
		found += _untyped(child, f"{path}.{key}" if path else key)
	if isinstance(node.get("items"), dict):
		found += _untyped(node["items"], path + "[]")
	for key in ("anyOf", "oneOf", "allOf"):
		for i, child in enumerate(node.get(key) or []):
			found += _untyped(child, f"{path}<{key}{i}>")
	return found
