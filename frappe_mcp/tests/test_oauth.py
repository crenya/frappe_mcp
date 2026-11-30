import base64
import hashlib
import json
import re
import secrets
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import frappe
from frappe.app import application
from frappe.integrations.oauth2 import encode_params
from frappe.tests.test_api import make_request
from frappe.tests.utils import FrappeTestCase
from frappe.utils import get_url
from werkzeug.test import Client, EnvironBuilder
from werkzeug.wrappers import Request

from frappe_mcp import oauth
from frappe_mcp.settings import DEFAULT_REDIRECT_URIS
from frappe_mcp.tools import TOOLS

REGISTER_CMD = "frappe_mcp.oauth.register"

MCP_PATH = "/api/method/frappe_mcp.api.mcp"
CALLBACK = DEFAULT_REDIRECT_URIS[0]
E2E_USER = "mcp_oauth_user@example.com"
E2E_PASSWORD = "Mcp-OAuth_Test-9f2b!"
E2E_ROLE = "_MCP OAuth Reader"


def _set_request(method="GET", path="/", body=None, raw=None):
	if raw is None and body is not None:
		raw = json.dumps(body)
	builder = EnvironBuilder(method=method, path=path, data=raw, content_type="application/json")
	frappe.local.request = Request(builder.get_environ())


def _json(response):
	return json.loads(response.get_data(as_text=True))


def _register(body):
	_set_request("POST", "/api/method/frappe_mcp.oauth.register", body=body)
	return oauth.register()


def _pkce_pair():
	verifier = secrets.token_urlsafe(48)
	challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
	return verifier, challenge


class TestOAuthMetadata(FrappeTestCase):
	def setUp(self):
		self._orig_request = getattr(frappe.local, "request", None)
		_set_request()

	def tearDown(self):
		frappe.local.request = self._orig_request

	def test_protected_resource(self):
		res = oauth.protected_resource()
		self.assertEqual(res.status_code, 200)
		self.assertEqual(res.headers.get("Content-Type"), "application/json")
		body = _json(res)
		self.assertEqual(body["resource"], get_url(MCP_PATH))
		self.assertEqual(body["authorization_servers"], [get_url()])
		self.assertEqual(body["scopes_supported"], ["all", "openid"])
		self.assertEqual(body["bearer_methods_supported"], ["header"])
		self.assertEqual(body["resource_name"], frappe.local.site)

	def test_authorization_server(self):
		body = _json(oauth.authorization_server())
		site = get_url()
		self.assertEqual(body["issuer"], site)
		self.assertEqual(
			body["authorization_endpoint"], f"{site}/api/method/frappe.integrations.oauth2.authorize"
		)
		self.assertEqual(body["token_endpoint"], f"{site}/api/method/frappe.integrations.oauth2.get_token")
		self.assertEqual(
			body["revocation_endpoint"], f"{site}/api/method/frappe.integrations.oauth2.revoke_token"
		)
		self.assertEqual(body["registration_endpoint"], f"{site}/api/method/frappe_mcp.oauth.register")
		self.assertEqual(body["response_types_supported"], ["code"])
		self.assertEqual(body["grant_types_supported"], ["authorization_code", "refresh_token"])
		self.assertEqual(body["code_challenge_methods_supported"], ["S256"])
		self.assertEqual(
			body["token_endpoint_auth_methods_supported"],
			["client_secret_post", "none"],
		)
		self.assertEqual(body["scopes_supported"], ["all", "openid"])

	def test_www_authenticate_header(self):
		self.assertEqual(
			oauth.www_authenticate_header(),
			f'Bearer resource_metadata="{get_url()}/.well-known/oauth-protected-resource/api/method/frappe_mcp.api.mcp"',
		)

	def test_well_known_redirect_hooks(self):
		redirects = {r["source"]: r["target"] for r in frappe.get_hooks("website_redirects")}
		self.assertEqual(
			redirects.get("/.well-known/oauth-protected-resource"),
			"/api/method/frappe_mcp.oauth.protected_resource",
		)
		self.assertEqual(
			redirects.get("/.well-known/oauth-protected-resource/api/method/frappe_mcp.api.mcp"),
			"/api/method/frappe_mcp.oauth.protected_resource",
		)
		self.assertEqual(
			redirects.get("/.well-known/oauth-authorization-server"),
			"/api/method/frappe_mcp.oauth.authorization_server",
		)


class TestAfterRequestHook(FrappeTestCase):
	def _response(self, status, headers=None):
		from werkzeug.wrappers import Response

		return Response("{}", status=status, headers=headers or {})

	def _request(self, path):
		return Request(EnvironBuilder(method="POST", path=path).get_environ())

	def test_hook_registered(self):
		self.assertIn("frappe_mcp.oauth.after_request", frappe.get_hooks("after_request"))

	def test_adds_header_on_mcp_401(self):
		for path in (MCP_PATH, "/api/v1/method/frappe_mcp.api.mcp", "/api/v2/method/frappe_mcp.api.mcp"):
			response = self._response(401)
			oauth.after_request(response, self._request(path))
			self.assertEqual(response.headers.get("WWW-Authenticate"), oauth.www_authenticate_header(), path)

	def test_ignores_other_paths_and_statuses(self):
		response = self._response(401)
		oauth.after_request(response, self._request("/api/method/frappe.auth.get_logged_user"))
		self.assertIsNone(response.headers.get("WWW-Authenticate"))

		response = self._response(403)
		oauth.after_request(response, self._request(MCP_PATH))
		self.assertIsNone(response.headers.get("WWW-Authenticate"))

	def test_replaces_another_challenge_and_tolerates_none(self):
		# Frappe v16 adds its own challenge pointing at site-wide metadata: the MCP endpoint's wins
		response = self._response(401, {"WWW-Authenticate": "Bearer"})
		oauth.after_request(response, self._request(MCP_PATH))
		self.assertEqual(response.headers.get("WWW-Authenticate"), oauth.www_authenticate_header())
		oauth.after_request(None, self._request(MCP_PATH))


def _random_ip():
	return f"198.51.{secrets.randbelow(256)}.{secrets.randbelow(254) + 1}"


def _rate_key(ip, cmd=REGISTER_CMD):
	return frappe.cache.make_key(f"rl:{cmd}:{ip}")


class TestDynamicClientRegistration(FrappeTestCase):
	def setUp(self):
		self._orig_request = getattr(frappe.local, "request", None)
		self._orig_form_dict = frappe.local.form_dict
		self._orig_ip = getattr(frappe.local, "request_ip", None)
		self._ips = []

		frappe.set_user("Administrator")
		settings = frappe.get_single("MCP Settings")
		settings.enabled = 1
		settings.allowed_redirect_uris = "\n".join(DEFAULT_REDIRECT_URIS)
		settings.allow_loopback_redirects = 1
		settings.save(ignore_permissions=True)  # rolled back in tearDown
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		frappe.set_user("Guest")  # resets form_dict: set the request identity afterwards
		self._use_ip(_random_ip())

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.local.request = self._orig_request
		frappe.local.form_dict = self._orig_form_dict
		frappe.local.request_ip = self._orig_ip
		for ip in self._ips:
			frappe.cache.delete(_rate_key(ip), _rate_key(ip, cmd=None))
		frappe.db.rollback()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

	def _use_ip(self, ip):
		# what Frappe's request pipeline sets before a whitelisted method runs (rate_limit keys on these)
		self._ips.append(ip)
		frappe.local.request_ip = ip
		frappe.local.form_dict = frappe._dict(cmd=REGISTER_CMD)

	def test_status_counts_registrations(self):
		from frappe_mcp import __version__

		before = oauth.status()
		self.assertEqual(before["frappe_mcp"], __version__)
		self.assertTrue(before["enabled"])
		self.assertTrue(before["desktop_sign_in"])
		self.assertTrue(before["mcp_endpoint"].endswith("/api/method/frappe_mcp.api.mcp"))
		self.assertGreaterEqual(before["frappe"], 15)
		self.assertEqual(before["registrations_left"], before["registration_limit"])
		self.assertEqual(_register({"redirect_uris": ["http://127.0.0.1:53682/callback"]}).status_code, 201)
		self._use_ip(frappe.local.request_ip)
		after = oauth.status()
		self.assertEqual(after["registrations_left"], before["registration_limit"] - 1)
		self.assertGreater(after["registrations_reset_seconds"], 0)
		frappe.cache.delete(oauth._registration_key())

	def test_register_creates_client(self):
		res = _register(
			{
				"client_name": "Claude",
				"redirect_uris": [CALLBACK],
				"grant_types": ["authorization_code", "refresh_token"],
				"response_types": ["code"],
				"token_endpoint_auth_method": "none",
			}
		)
		self.assertEqual(res.status_code, 201)
		self.assertEqual(res.headers.get("Cache-Control"), "no-store")
		body = _json(res)
		self.assertTrue(body["client_id"])
		self.assertTrue(body["client_secret"])
		self.assertIsInstance(body["client_id_issued_at"], int)
		self.assertEqual(body["client_secret_expires_at"], 0)
		self.assertEqual(body["redirect_uris"], [CALLBACK])
		self.assertEqual(body["grant_types"], ["authorization_code", "refresh_token"])
		self.assertEqual(body["response_types"], ["code"])
		self.assertEqual(body["token_endpoint_auth_method"], "none")
		self.assertEqual(body["client_name"], "Claude")

		frappe.set_user("Administrator")
		client = frappe.get_doc("OAuth Client", body["client_id"])
		self.assertEqual(client.client_secret, body["client_secret"])
		self.assertEqual(client.redirect_uris, CALLBACK)
		self.assertEqual(client.default_redirect_uri, CALLBACK)
		self.assertEqual(client.grant_type, "Authorization Code")
		self.assertEqual(client.response_type, "Code")
		self.assertEqual(client.scopes, "all openid")
		self.assertEqual(client.skip_authorization, 0)
		self.assertTrue(client.app_name.startswith("Claude"))

	def test_register_multiple_uris_uses_frappe_delimiter(self):
		from frappe.oauth import get_url_delimiter

		res = _register({"redirect_uris": DEFAULT_REDIRECT_URIS})
		self.assertEqual(res.status_code, 201)
		body = _json(res)
		self.assertEqual(body["client_name"], "MCP client")
		self.assertEqual(body["token_endpoint_auth_method"], "client_secret_post")
		frappe.set_user("Administrator")
		client = frappe.get_doc("OAuth Client", body["client_id"])
		self.assertEqual(client.redirect_uris.split(get_url_delimiter()), DEFAULT_REDIRECT_URIS)
		self.assertEqual(client.default_redirect_uri, DEFAULT_REDIRECT_URIS[0])

	def test_unsupported_auth_method_replaced_by_client_secret_post(self):
		# RFC 7591 3.2.1: the server may substitute metadata it does not support
		for method in ("client_secret_basic", "private_key_jwt", 42):
			res = _register({"redirect_uris": [CALLBACK], "token_endpoint_auth_method": method})
			self.assertEqual(res.status_code, 201, repr(method))
			self.assertEqual(_json(res)["token_endpoint_auth_method"], "client_secret_post", repr(method))

	def test_supported_auth_methods_kept(self):
		for method in ("client_secret_post", "none"):
			res = _register({"redirect_uris": [CALLBACK], "token_endpoint_auth_method": method})
			self.assertEqual(_json(res)["token_endpoint_auth_method"], method)

	def test_disallowed_redirect_400(self):
		before = frappe.db.count("OAuth Client")
		res = _register({"redirect_uris": [CALLBACK, "https://evil.example.com/callback"]})
		self.assertEqual(res.status_code, 400)
		self.assertEqual(_json(res)["error"], "invalid_redirect_uri")
		self.assertNotIn("evil.example.com", res.get_data(as_text=True))
		self.assertEqual(frappe.db.count("OAuth Client"), before)

	def test_loopback_redirects_any_port(self):
		uris = [
			"http://127.0.0.1:53682/callback",
			"http://localhost:3334/oauth/callback",
			"http://[::1]:8080/cb",
			"http://127.0.0.1/callback",
		]
		res = _register({"client_name": "Cursor", "redirect_uris": uris})
		self.assertEqual(res.status_code, 201)
		frappe.set_user("Administrator")
		client = frappe.get_doc("OAuth Client", _json(res)["client_id"])
		self.assertEqual(client.default_redirect_uri, uris[0])

	def test_phone_app_scheme_allowed_exactly(self):
		res = _register({"client_name": "Crenya MCP", "redirect_uris": ["crenyamcp://callback"]})
		self.assertEqual(res.status_code, 201)
		self._use_ip(_random_ip())
		for uri in ("crenyamcp://callback/evil", "crenyamcpx://callback", "crenyamcp://evil"):
			res = _register({"redirect_uris": [uri]})
			self.assertEqual(res.status_code, 400, uri)

	def test_loopback_lookalikes_rejected(self):
		for uri in (
			"https://127.0.0.1:53682/callback",  # RFC 8252 loopback is plain http
			"http://127.0.0.1.evil.example.com/callback",
			"http://localhost@evil.example.com/callback",
			"http://user@127.0.0.1/callback",
			"http://localhost:99999/callback",
			"http://localhost/callback#frag",
			"http://evil.example.com/callback",
		):
			res = _register({"redirect_uris": [uri]})
			self.assertEqual(res.status_code, 400, uri)
			self.assertEqual(_json(res)["error"], "invalid_redirect_uri", uri)

	def test_loopback_redirects_can_be_disabled(self):
		frappe.set_user("Administrator")
		frappe.db.set_single_value("MCP Settings", "allow_loopback_redirects", 0)
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		frappe.set_user("Guest")
		self._use_ip(_random_ip())
		res = _register({"redirect_uris": ["http://127.0.0.1:53682/callback"]})
		self.assertEqual(res.status_code, 400)
		# explicitly allow-listed entries (e.g. custom schemes) still work
		self.assertEqual(_register({"redirect_uris": [CALLBACK]}).status_code, 201)

	def test_missing_or_bad_redirect_400(self):
		for body in ({}, {"redirect_uris": []}, {"redirect_uris": CALLBACK}, {"redirect_uris": [None]}):
			res = _register(body)
			self.assertEqual(res.status_code, 400, body)
			self.assertEqual(_json(res)["error"], "invalid_redirect_uri", body)

	def test_bad_metadata_400(self):
		res = _register({"redirect_uris": [CALLBACK], "grant_types": ["client_credentials"]})
		self.assertEqual(res.status_code, 400)
		self.assertEqual(_json(res)["error"], "invalid_client_metadata")

		res = _register({"redirect_uris": [CALLBACK], "response_types": ["token"]})
		self.assertEqual(res.status_code, 400)

		_set_request("POST", "/api/method/frappe_mcp.oauth.register", raw="[1, 2]")
		self.assertEqual(oauth.register().status_code, 400)

	def test_disabled_403(self):
		frappe.set_user("Administrator")
		frappe.db.set_single_value("MCP Settings", "enabled", 0)
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		frappe.set_user("Guest")
		self._use_ip(self._ips[0])
		res = _register({"redirect_uris": [CALLBACK]})
		self.assertEqual(res.status_code, 403)

	def test_global_cap_429(self):
		with patch.object(oauth, "MAX_CLIENTS_PER_DAY", 0):
			res = _register({"redirect_uris": [CALLBACK]})
		self.assertEqual(res.status_code, 429)

	def test_per_ip_rate_limit(self):
		self.assertEqual(oauth.REGISTER_LIMIT_PER_IP, 10)
		with patch.object(oauth, "MAX_CLIENTS_PER_DAY", 10_000):
			for i in range(10):
				self.assertEqual(_register({"redirect_uris": [CALLBACK]}).status_code, 201, i)
			# 11th from the same IP inside the window: Frappe's RateLimitExceededError (HTTP 429)
			with self.assertRaises(frappe.RateLimitExceededError):
				_register({"redirect_uris": [CALLBACK]})
			self.assertEqual(frappe.RateLimitExceededError.http_status_code, 429)
			# rejected requests count too, and a different IP is unaffected
			self._use_ip(_random_ip())
			self.assertEqual(_register({"redirect_uris": [CALLBACK]}).status_code, 201)
		ttl = frappe.cache.ttl(_rate_key(self._ips[0]))
		if ttl != -2:  # -2: the key is named differently in this Frappe version; the 429 above is the check
			self.assertTrue(0 < ttl <= oauth.REGISTER_WINDOW_SECONDS, ttl)

	def test_client_name_sanitised(self):
		cases = {
			'<script>alert("x")</script> Claude\x00\x07\u200b': "scriptalert(x)/script Claude",
			"  Claude\n\tDesktop  ": "Claude Desktop",
			'<>"\x01': "MCP client",
			123: "MCP client",
			"x" * 300: "x" * 100,
		}
		for given, expected in cases.items():
			self.assertEqual(oauth.sanitize_client_name(given), expected, repr(given))

		res = _register({"redirect_uris": [CALLBACK], "client_name": '<b>"Evil"</b>\x1b[31m'})
		self.assertEqual(res.status_code, 201)
		body = _json(res)
		self.assertEqual(body["client_name"], "bEvil/b[31m")
		frappe.set_user("Administrator")
		self.assertEqual(
			frappe.db.get_value("OAuth Client", body["client_id"], "app_name"), "bEvil/b[31m (MCP)"
		)


class TestOAuthEndToEnd(FrappeTestCase):
	"""Full flow through the real WSGI app (same technique as frappe/tests/test_oauth20.py):
	discovery -> DCR -> login -> authorize (consent) -> approve -> token (PKCE S256) -> MCP with Bearer."""

	site = frappe.local.site

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		settings = frappe.get_single("MCP Settings")
		cls._orig_settings = (
			settings.enabled,
			[r.role for r in settings.allowed_roles],
			settings.allowed_redirect_uris,
		)
		settings.enabled = 1
		settings.set("allowed_roles", [])
		settings.allowed_redirect_uris = "\n".join(DEFAULT_REDIRECT_URIS)
		settings.save(ignore_permissions=True)
		cls._orig_consent = frappe.db.get_single_value("OAuth Provider Settings", "skip_authorization")
		frappe.db.set_single_value("OAuth Provider Settings", "skip_authorization", "Force")

		if not frappe.db.exists("Role", E2E_ROLE):
			frappe.get_doc({"doctype": "Role", "role_name": E2E_ROLE, "desk_access": 1}).insert()
		if frappe.db.exists("User", E2E_USER):
			frappe.delete_doc("User", E2E_USER, force=True, ignore_permissions=True)
		frappe.get_doc(
			{
				"doctype": "User",
				"email": E2E_USER,
				"first_name": "MCP OAuth",
				"send_welcome_email": 0,
				"user_type": "System User",
				"new_password": E2E_PASSWORD,
				"roles": [{"role": E2E_ROLE}],
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")

	@classmethod
	def tearDownClass(cls):
		frappe.db.rollback()  # drop the stale snapshot before deleting rows the requests wrote
		frappe.set_user("Administrator")
		for client in getattr(cls, "_clients", []):
			for doctype in ("OAuth Bearer Token", "OAuth Authorization Code"):
				frappe.db.delete(doctype, {"client": client})
			frappe.delete_doc("OAuth Client", client, force=True, ignore_permissions=True)
		frappe.delete_doc("User", E2E_USER, force=True, ignore_permissions=True)
		settings = frappe.get_single("MCP Settings")
		settings.enabled = cls._orig_settings[0]
		settings.set("allowed_roles", [{"role": r} for r in cls._orig_settings[1]])
		settings.allowed_redirect_uris = cls._orig_settings[2]
		settings.save(ignore_permissions=True)
		frappe.db.set_single_value("OAuth Provider Settings", "skip_authorization", cls._orig_consent)
		frappe.cache.delete(_rate_key(cls._ip))
		frappe.db.commit()
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		super().tearDownClass()

	_ip = _random_ip()

	def setUp(self):
		self.api = Client(application, use_cookies=False)
		self.browser = Client(application, use_cookies=True)

	def _call(self, client, method, path, **kwargs):
		# same Host as get_url() in this process, so URLs built inside requests match
		kwargs.setdefault("base_url", get_url())
		return make_request(target=getattr(client, method), args=(path,), kwargs=kwargs, site=self.site)

	def _mcp(self, message, token=None, authorization=None):
		headers = {"Accept": "application/json, text/event-stream"}
		if token:
			headers["Authorization"] = f"Bearer {token}"
		if authorization:
			headers["Authorization"] = authorization
		return self._call(self.api, "post", MCP_PATH, json=message, headers=headers)

	def test_full_flow(self):
		expected_header = f'Bearer resource_metadata="{get_url()}/.well-known/oauth-protected-resource/api/method/frappe_mcp.api.mcp"'

		# 1. unauthenticated MCP call -> 401 pointing to the protected resource metadata
		res = self._mcp({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
		self.assertEqual(res.status_code, 401)
		self.assertEqual(res.headers.get("WWW-Authenticate"), expected_header)

		# 1b. Authorization header that resolves to Guest: Frappe rejects before mcp(); the
		# after_request hook must still add the header
		for bad in ("Bearer not-a-real-token", "token nokey:nosecret"):
			res = self._mcp({"jsonrpc": "2.0", "id": 1, "method": "ping"}, authorization=bad)
			self.assertEqual(res.status_code, 401, bad)
			self.assertEqual(res.headers.get("WWW-Authenticate"), expected_header, bad)

		# 2. discovery through the /.well-known redirects
		for path in (
			"/.well-known/oauth-protected-resource",
			"/.well-known/oauth-protected-resource/api/method/frappe_mcp.api.mcp",
		):
			res = self._call(self.api, "get", path, follow_redirects=True)
			self.assertEqual(res.status_code, 200, path)
			# the site-wide path is Frappe's own on v16 when its OAuth Settings show resource metadata;
			# the MCP endpoint's path is always this app's
			site_wide_is_core = path == "/.well-known/oauth-protected-resource" and oauth._core_serves(
				"resource"
			)
			self.assertEqual(
				res.json["resource"], get_url() if site_wide_is_core else get_url(MCP_PATH), path
			)
		res = self._call(self.api, "get", "/.well-known/oauth-authorization-server", follow_redirects=True)
		self.assertEqual(res.status_code, 200)
		metadata = res.json
		self.assertIn("S256", metadata["code_challenge_methods_supported"])
		registration_path = urlparse(metadata["registration_endpoint"]).path
		token_path = urlparse(metadata["token_endpoint"]).path
		authorize_path = urlparse(metadata["authorization_endpoint"]).path
		revoke_path = urlparse(metadata["revocation_endpoint"]).path

		# 3. dynamic client registration (as Guest, no cookies)
		res = self._call(
			self.api,
			"post",
			registration_path,
			environ_overrides={"REMOTE_ADDR": self._ip},
			json={
				"client_name": "Claude",
				"redirect_uris": [CALLBACK],
				"grant_types": ["authorization_code", "refresh_token"],
				"response_types": ["code"],
				"token_endpoint_auth_method": "client_secret_post",
			},
		)
		self.assertEqual(res.status_code, 201, res.get_data(as_text=True))
		client_id, client_secret = res.json["client_id"], res.json["client_secret"]
		type(self)._clients = [*getattr(type(self), "_clients", []), client_id]

		# 4. the user logs in in the browser
		res = self._call(
			self.browser, "post", "/api/method/login", data={"usr": E2E_USER, "pwd": E2E_PASSWORD}
		)
		self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
		self.assertEqual(frappe.db.get_value("User", E2E_USER, "user_type"), "System User")

		# 5. authorize with PKCE S256 -> consent screen (skip_authorization is 0 for DCR clients)
		verifier, challenge = _pkce_pair()
		params = {
			"response_type": "code",
			"client_id": client_id,
			"redirect_uri": CALLBACK,
			"code_challenge": challenge,
			"code_challenge_method": "S256",
			"state": "xyz-state",
			"resource": get_url(MCP_PATH),
		}
		res = self._call(self.browser, "get", authorize_path, query_string=params)
		self.assertEqual(res.status_code, 200, res.get_data(as_text=True)[:2000])
		consent = res.get_data(as_text=True)
		self.assertIn("frappe.integrations.oauth2.approve", consent)
		self.assertIn("Confirm Access", consent)
		if int(frappe.__version__.split(".")[0]) < 16:  # v16's consent template leaves the client name out
			self.assertIn("Claude (MCP)", consent)

		# 6. the user clicks Allow -> redirect to claude.ai with the code. Frappe v15 since the
		# Aug 2026 OAuth hardening whitelists approve for POST only (a CSRF-protected form on the
		# consent page); older v15 releases navigate there with GET, which also accepts POST.
		csrf = re.search(r'name="csrf_token" value="([^"]+)"', consent)
		res = self._call(
			self.browser,
			"post",
			"/api/method/frappe.integrations.oauth2.approve?" + encode_params(params),
			data={"csrf_token": csrf.group(1)} if csrf else {},
		)
		self.assertIn(res.status_code, (301, 302, 303), res.get_data(as_text=True))
		location = urlparse(res.headers["Location"])
		self.assertEqual(f"{location.scheme}://{location.netloc}{location.path}", CALLBACK)
		query = parse_qs(location.query)
		self.assertEqual(query["state"], ["xyz-state"])
		code = query["code"][0]

		token_request = {
			"grant_type": "authorization_code",
			"code": code,
			"redirect_uri": CALLBACK,
			"client_id": client_id,
			"client_secret": client_secret,
			"resource": get_url(MCP_PATH),
		}

		# 7a. PKCE is enforced: wrong verifier is refused
		res = self._call(self.api, "post", token_path, data={**token_request, "code_verifier": "wrong" * 10})
		self.assertEqual(res.status_code, 400)
		self.assertFalse(res.json.get("access_token"))

		# 7b. right verifier -> bearer token
		res = self._call(self.api, "post", token_path, data={**token_request, "code_verifier": verifier})
		self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
		token = res.json
		self.assertEqual(token["token_type"], "Bearer")
		self.assertTrue(token["access_token"])
		self.assertTrue(token["refresh_token"])

		# 8. MCP calls with the Bearer token run as that user
		res = self._mcp(
			{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
			token=token["access_token"],
		)
		self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
		self.assertEqual(res.json["result"]["serverInfo"]["name"], "frappe_mcp")

		res = self._mcp({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, token=token["access_token"])
		self.assertEqual(res.status_code, 200)
		from frappe_mcp.tools import available_tools

		frappe.set_user("Administrator")
		self.assertEqual(len(res.json["result"]["tools"]), len(available_tools()))

		res = self._mcp(
			{
				"jsonrpc": "2.0",
				"id": 3,
				"method": "tools/call",
				"params": {"name": "list_doctypes", "arguments": {}},
			},
			token=token["access_token"],
		)
		self.assertEqual(res.status_code, 200)
		self.assertFalse(res.json["result"]["isError"], res.get_data(as_text=True))

		frappe.db.rollback()  # new snapshot: the requests committed in their own connections
		self.assertEqual(frappe.db.get_value("OAuth Bearer Token", token["access_token"], "user"), E2E_USER)

		# 9. revoked token -> 401 with WWW-Authenticate again (via the after_request hook)
		res = self._call(
			self.api,
			"post",
			revoke_path,
			data={"token": token["access_token"], "token_type_hint": "access_token", "client_id": client_id},
		)
		self.assertEqual(res.status_code, 200)
		res = self._mcp({"jsonrpc": "2.0", "id": 4, "method": "ping"}, token=token["access_token"])
		self.assertEqual(res.status_code, 401)
		self.assertEqual(res.headers.get("WWW-Authenticate"), expected_header)
