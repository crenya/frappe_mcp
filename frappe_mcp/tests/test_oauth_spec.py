from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import get_url
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request, Response

from frappe_mcp import oauth
from frappe_mcp.settings import DEFAULT_REDIRECT_URIS

CLIENT_URL = "https://client.example.com/oauth/metadata.json"
CALLBACK = DEFAULT_REDIRECT_URIS[0]


def _request(path, query=None, method="GET", form=None):
	builder = EnvironBuilder(method=method, path=path, query_string=query, data=form)
	request = Request(builder.get_environ())
	frappe.local.request = request
	frappe.local.form_dict = frappe._dict({**request.args.to_dict(), **request.form.to_dict()})
	return request


class TestIssuer(FrappeTestCase):
	def test_iss_added_to_authorization_responses_only(self):
		site = get_url()
		got = parse_qs(urlparse(oauth.with_issuer(f"{CALLBACK}?code=abc&state=s")).query)
		self.assertEqual(got["iss"], [site])
		self.assertEqual(got["code"], ["abc"])
		self.assertIn("iss=", oauth.with_issuer(f"{CALLBACK}?error=access_denied"))
		self.assertEqual(oauth.with_issuer("/app/home"), "/app/home")
		already = f"{CALLBACK}?code=abc&iss=x"
		self.assertEqual(oauth.with_issuer(already), already)

	def test_after_request_rewrites_the_approve_redirect(self):
		response = Response(status=302, headers={"Location": f"{CALLBACK}?code=abc"})
		oauth.after_request(response, _request(oauth.APPROVE_PATH))
		self.assertIn("iss=", response.headers["Location"])
		other = Response(status=302, headers={"Location": f"{CALLBACK}?code=abc"})
		oauth.after_request(other, _request("/api/method/frappe.auth.get_logged_user"))
		self.assertNotIn("iss=", other.headers["Location"])

	def test_metadata_advertises_the_new_capabilities(self):
		_request("/.well-known/oauth-authorization-server")
		import json

		body = json.loads(oauth.authorization_server().get_data(as_text=True))
		self.assertTrue(body["client_id_metadata_document_supported"])
		self.assertTrue(body["authorization_response_iss_parameter_supported"])
		self.assertIn("none", body["token_endpoint_auth_methods_supported"])


class TestResourceIndicator(FrappeTestCase):
	def tearDown(self):
		frappe.set_user("Administrator")

	def test_own_endpoint_accepted_others_refused(self):
		ok = get_url(oauth.MCP_ENDPOINT)
		_request(oauth.AUTHORIZE_PATH, {"client_id": "abc", "resource": ok})
		oauth.before_request()
		_request(
			oauth.TOKEN_PATH, method="POST", form={"grant_type": "authorization_code", "resource": ok + "/"}
		)
		oauth.before_request()
		_request(oauth.AUTHORIZE_PATH, {"client_id": "abc", "resource": "https://evil.example.com/mcp"})
		with self.assertRaisesRegex(oauth.InvalidTarget, "invalid_target"):
			oauth.before_request()

	def test_other_paths_ignored(self):
		_request("/api/method/frappe.auth.get_logged_user", {"resource": "https://evil.example.com"})
		oauth.before_request()


class TestClientMetadataDocument(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.cache.delete_value(f"frappe_mcp:cimd:{CLIENT_URL}")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def _authorize(self):
		_request(oauth.AUTHORIZE_PATH, {"client_id": CLIENT_URL, "redirect_uri": CALLBACK})
		oauth.before_request()

	def test_client_created_with_allowed_redirects_only(self):
		doc = {
			"client_id": CLIENT_URL,
			"client_name": "Example",
			"redirect_uris": [CALLBACK, "https://evil.example.com/cb"],
		}
		with patch.object(oauth, "fetch_client_metadata", return_value=doc):
			self._authorize()
		client = frappe.get_doc("OAuth Client", CLIENT_URL)
		self.assertEqual(client.client_id, CLIENT_URL)
		self.assertEqual(client.redirect_uris.split(), [CALLBACK])
		self.assertEqual(client.app_name, "Example (MCP)")

	def test_cached_then_refreshed(self):
		doc = {"client_id": CLIENT_URL, "redirect_uris": [CALLBACK]}
		with patch.object(oauth, "fetch_client_metadata", return_value=doc) as fetch:
			self._authorize()
			self._authorize()
			self.assertEqual(fetch.call_count, 1)

	def test_bad_documents_refused(self):
		for doc, message in (
			({"client_id": "https://other.example.com/x", "redirect_uris": [CALLBACK]}, "must equal its URL"),
			({"client_id": CLIENT_URL}, "needs redirect_uris"),
			({"client_id": CLIENT_URL, "redirect_uris": ["https://evil.example.com/cb"]}, "allowed here"),
		):
			frappe.cache.delete_value(f"frappe_mcp:cimd:{CLIENT_URL}")
			with patch.object(oauth, "fetch_client_metadata", return_value=doc):
				with self.assertRaisesRegex(oauth.MetadataClientError, message):
					self._authorize()

	def test_guest_never_triggers_a_fetch(self):
		frappe.set_user("Guest")
		with patch.object(oauth, "fetch_client_metadata") as fetch:
			self._authorize()
		fetch.assert_not_called()

	def test_fetch_refuses_private_and_odd_urls(self):
		for url in (
			"http://client.example.com/m.json",
			"https://127.0.0.1/m.json",
			"https://localhost/m.json",
			"https://user:pw@client.example.com/m.json",
		):
			with self.assertRaises(oauth.MetadataClientError, msg=url):
				oauth.fetch_client_metadata(url)
		self.assertFalse(oauth._is_public_host("10.0.0.5"))
		self.assertFalse(oauth._is_public_host("169.254.169.254"))

	def test_loopback_any_port_for_a_registered_portless_uri(self):
		doc = {
			"client_id": CLIENT_URL,
			"redirect_uris": ["http://localhost/callback", "http://127.0.0.1/callback"],
		}
		settings = frappe.get_doc("MCP Settings")
		if not settings.allow_loopback_redirects:
			self.skipTest("loopback redirects are off on this site")
		with patch.object(oauth, "fetch_client_metadata", return_value=doc):
			self._authorize()
		_request(
			oauth.AUTHORIZE_PATH, {"client_id": CLIENT_URL, "redirect_uri": "http://localhost:54321/callback"}
		)
		oauth.before_request()
		stored = frappe.db.get_value("OAuth Client", CLIENT_URL, "redirect_uris").split()
		self.assertIn("http://localhost:54321/callback", stored)
		# another path is not covered by the registration
		_request(
			oauth.AUTHORIZE_PATH, {"client_id": CLIENT_URL, "redirect_uri": "http://localhost:54321/other"}
		)
		oauth.before_request()
		self.assertNotIn(
			"http://localhost:54321/other",
			frappe.db.get_value("OAuth Client", CLIENT_URL, "redirect_uris").split(),
		)


class TestRedirectUriLines(FrappeTestCase):
	"""Frappe v16's own registration stores one redirect URI per line; its check splits on spaces."""

	def test_line_separated_uris_are_stored_space_separated(self):
		frappe.set_user("Administrator")
		uris = [f"http://127.0.0.1:{port}/callback" for port in (53682, 53683, 53684)]
		client = frappe.get_doc(
			{
				"doctype": "OAuth Client",
				"app_name": "Lines test",
				"scopes": "all openid",
				"redirect_uris": "\n".join(uris),
				"default_redirect_uri": uris[0],
			}
		).insert(ignore_permissions=True)
		_request(oauth.AUTHORIZE_PATH, {"client_id": client.name, "redirect_uri": uris[1]})
		oauth.before_request()
		stored = frappe.db.get_value("OAuth Client", client.name, "redirect_uris")
		self.assertEqual(stored, " ".join(uris))
		from frappe.oauth import OAuthWebRequestValidator

		self.assertTrue(OAuthWebRequestValidator().validate_redirect_uri(client.name, uris[1], None))
		frappe.db.rollback()
