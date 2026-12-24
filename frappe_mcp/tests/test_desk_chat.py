import json
import os
import re
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import set_request
from werkzeug.wrappers import Response

from frappe_mcp import desk_chat

CHAT_ROLE = "_MCP Desk Chat Role"
PLAIN_ROLE = "_MCP Desk Plain Role"
PLAIN_USER = "desk_chat_plain@example.com"
ROLE_USER = "desk_chat_role@example.com"
WEB_USER = "desk_chat_web@example.com"
FLOW = '<script src="/assets/frappe/dist/js/flow_launcher.bundle.AB12CD34.js" defer data-island="x" data-island-css="y"></script>'
PAGE = "<html><head></head><body><p>desk</p>%s</body></html>"
LAUNCHER = "crenyamcp_launcher.js"


def _user(email, roles=()):
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "Desk Chat",
				"send_welcome_email": 0,
				"user_type": "System User",
				"roles": [{"role": r} for r in roles],
			}
		).insert()
	return email


def _fixtures():
	for role in (CHAT_ROLE, PLAIN_ROLE):
		if not frappe.db.exists("Role", role):
			frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert()
	_user(PLAIN_USER, [PLAIN_ROLE])
	_user(ROLE_USER, [CHAT_ROLE])


def _settings(desk_chat=None, roles=None, enabled=None, allowed_roles=None):
	settings = frappe.get_single("MCP Settings")
	if desk_chat is not None:
		settings.desk_chat = desk_chat
	if enabled is not None:
		settings.enabled = enabled
	if roles is not None:
		settings.set("desk_chat_roles", [{"role": r} for r in roles])
	if allowed_roles is not None:
		settings.set("allowed_roles", [{"role": r} for r in allowed_roles])
	settings.flags.ignore_permissions = True
	settings.flags.ignore_links = True  # a site without HRMS lacks some seeded blocked DocTypes
	settings.save()


class TestDeskChat(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		_fixtures()
		self._request = getattr(frappe.local, "request", None)
		self.addCleanup(setattr, frappe.local, "request", self._request)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def _page(
		self,
		path="/app/home",
		user="Administrator",
		html=None,
		status=200,
		method="GET",
		mimetype="text/html",
	):
		set_request(path=path, method=method)
		frappe.set_user(user)
		response = Response(html if html is not None else PAGE % FLOW, status=status, mimetype=mimetype)
		desk_chat.add_to_page(response, frappe.local.request)
		return response

	def _body(self, *a, **kw):
		return self._page(*a, **kw).get_data(as_text=True)

	# --- the hook ---------------------------------------------------------

	def test_off_leaves_the_page_alone(self):
		_settings(desk_chat=0)
		body = self._body()
		self.assertNotIn(LAUNCHER, body)
		self.assertEqual(body, PAGE % FLOW)  # Flow stays when ours is off

	def test_on_injects_the_launcher_and_removes_flow(self):
		_settings(desk_chat=1)
		body = self._body()
		self.assertEqual(body.count(LAUNCHER), 1)
		self.assertNotIn("flow_launcher", body)
		self.assertIn("<p>desk</p>", body)
		self.assertTrue(body.rstrip().endswith("</body></html>"))
		self.assertLess(body.index(LAUNCHER), body.index("</body>"))

	def test_keep_flow_leaves_both(self):
		_settings(desk_chat=1)
		frappe.db.set_single_value("MCP Settings", "keep_flow", 1)
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		self.addCleanup(frappe.clear_document_cache, "MCP Settings", "MCP Settings")
		body = self._body()
		self.assertIn(FLOW, body)
		self.assertEqual(body.count(LAUNCHER), 1)
		self.assertIn("data-keep-flow", body)
		self.assertLess(body.index("flow_launcher"), body.index(LAUNCHER))
		frappe.db.set_single_value("MCP Settings", "keep_flow", 0)
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		self.assertNotIn("data-keep-flow", self._body())

	def test_hook_runs_after_flow_and_is_idempotent(self):
		_settings(desk_chat=1)
		once = self._body()
		response = Response(once, mimetype="text/html")
		desk_chat.add_to_page(response, frappe.local.request)
		self.assertEqual(response.get_data(as_text=True).count(LAUNCHER), 1)

	def test_flow_removed_even_when_the_user_may_not_use_the_chat(self):
		_settings(desk_chat=1, roles=[CHAT_ROLE])
		body = self._body(user=PLAIN_USER)
		self.assertNotIn(LAUNCHER, body)
		self.assertNotIn("flow_launcher", body)

	def test_roles_limit_who_gets_the_launcher(self):
		_settings(desk_chat=1, roles=[CHAT_ROLE])
		self.assertIn(LAUNCHER, self._body(user=ROLE_USER))
		self.assertNotIn(LAUNCHER, self._body(user=PLAIN_USER))
		_settings(roles=[])
		self.assertIn(LAUNCHER, self._body(user=PLAIN_USER))

	def test_mcp_access_rules_apply(self):
		_settings(desk_chat=1)
		_settings(allowed_roles=[CHAT_ROLE])
		self.assertNotIn(LAUNCHER, self._body(user=PLAIN_USER))
		self.assertIn(LAUNCHER, self._body(user=ROLE_USER))
		_settings(allowed_roles=[], enabled=0)
		self.assertNotIn(LAUNCHER, self._body(user="Administrator"))

	def test_guest_gets_no_launcher(self):
		_settings(desk_chat=1)
		self.assertNotIn(LAUNCHER, self._body(user="Guest"))

	def test_launcher_says_crenya(self):
		# in the desk the chat is called crenya (lowercase): button, panel header and page alike
		js = open(frappe.get_app_path("frappe_mcp", "public", "js", LAUNCHER)).read()
		self.assertIn('var LABEL = "crenya";', js)
		self.assertNotIn("<b>MCP</b>", js)
		self.assertNotRegex(js, r"['\">]crenyaMCP['\"<]")

	def test_open_in_erpnext_keeps_filters_apart(self):
		# a link with filters reaches frappe.set_route as parts plus an object, never one string with "?"
		js = open(frappe.get_app_path("frappe_mcp", "public", "js", LAUNCHER)).read()
		self.assertIn("frappe.set_route.apply(frappe, route_args(data.path))", js)
		self.assertIn("new URLSearchParams(", js)

	def test_only_desk_html_pages(self):
		_settings(desk_chat=1)
		self.assertNotIn(LAUNCHER, self._body(path="/login"))
		self.assertNotIn(LAUNCHER, self._body(path="/some-web-page"))
		self.assertIn(LAUNCHER, self._body(path="/app/customer/new-customer-1"))
		self.assertIn("app", desk_chat.get_roots())

	def test_non_html_non_200_and_non_get_are_untouched(self):
		_settings(desk_chat=1)
		cases = [
			{"mimetype": "application/json", "html": '{"a": 1}'},
			{"status": 404},
			{"status": 302},
			{"method": "POST"},
		]
		for kw in cases:
			html = kw.get("html") or PAGE % FLOW
			self.assertEqual(self._body(**kw), html, kw)

	def test_a_failure_never_breaks_the_page(self):
		_settings(desk_chat=1)
		with patch.object(desk_chat, "access", side_effect=RuntimeError("boom")):
			response = self._page()
		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.get_data(as_text=True), PAGE % FLOW)
		# a response that cannot be read at all
		bad = Response(PAGE % FLOW, mimetype="text/html")
		with patch.object(Response, "get_data", side_effect=ValueError("bad")):
			desk_chat.add_to_page(bad, frappe.local.request)

	def test_page_without_a_body_tag_is_left_alone(self):
		_settings(desk_chat=1)
		self.assertEqual(self._body(html="<p>fragment</p>"), "<p>fragment</p>")

	def test_chat_page_is_framable_by_the_same_origin_only(self):
		_settings(desk_chat=0)
		response = self._page(path="/crenyamcp", html="<html><body>x</body></html>")
		self.assertEqual(response.headers["X-Frame-Options"], "SAMEORIGIN")
		self.assertIn("frame-ancestors 'self'", response.headers["Content-Security-Policy"])

	def test_v16_roots_follow_the_apps_screen(self):
		with (
			patch.object(desk_chat, "frappe_major", return_value=16),
			patch.object(
				frappe,
				"get_hooks",
				return_value=[{"route": "/desk/crenyamcp"}, {"route": "/crm"}, {"route": "/raven"}],
			),
		):
			roots = desk_chat.get_roots()
		self.assertTrue({"app", "desk", "studio", "crm"} <= roots)
		self.assertNotIn("raven", roots)
		with patch.object(desk_chat, "frappe_major", return_value=15):
			self.assertEqual(desk_chat.get_roots(), {"app"})


class TestChatPage(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		_fixtures()
		self._request = getattr(frappe.local, "request", None)
		self.addCleanup(setattr, frappe.local, "request", self._request)
		self.addCleanup(frappe.db.rollback)
		set_request(path="/crenyamcp")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.form_dict.pop("embed", None)
		frappe.form_dict.pop("theme", None)

	def _context(self, user="Administrator", **form):
		from frappe_mcp.www import crenyamcp

		frappe.set_user(user)
		frappe.form_dict.update(form)
		return crenyamcp.get_context(frappe._dict())

	def test_guest_goes_to_login_and_back(self):
		_settings(desk_chat=1)
		with self.assertRaises(frappe.Redirect):
			self._context(user="Guest")
		self.assertEqual(frappe.local.flags.redirect_location, "/login?redirect-to=/crenyamcp")

	def test_off_shows_a_clean_message(self):
		_settings(desk_chat=0)
		context = self._context()
		self.assertIn("not switched on", context.blocked)
		self.assertNotIn("config_json", context)

	def test_disallowed_users_are_refused(self):
		_settings(desk_chat=1, roles=[CHAT_ROLE])
		context = self._context(user=PLAIN_USER)
		self.assertIn("not allowed", context.blocked)
		self.assertNotIn("config_json", context)
		_settings(roles=[], allowed_roles=[CHAT_ROLE])
		self.assertIn("not allowed", self._context(user=PLAIN_USER).blocked)

	def test_allowed_user_gets_the_boot_config(self):
		import frappe_mcp

		_settings(desk_chat=1, roles=[CHAT_ROLE])
		context = self._context(user=ROLE_USER, embed="1", theme="dark")
		self.assertFalse(context.blocked)
		config = json.loads(context.config_json)
		self.assertEqual(
			set(config),
			{
				"origin",
				"site_label",
				"site",
				"user",
				"full_name",
				"csrf_token",
				"version",
				"frappe_major",
				"theme",
				"embed",
				"mcp_path",
			},
		)
		self.assertEqual(config["user"], ROLE_USER)
		self.assertEqual(config["full_name"], "Desk Chat")
		self.assertEqual(config["version"], frappe_mcp.__version__)
		self.assertEqual(config["frappe_major"], desk_chat.frappe_major())
		self.assertEqual(config["theme"], "dark")
		self.assertTrue(config["embed"])
		self.assertEqual(config["mcp_path"], "/api/method/frappe_mcp.api.mcp")
		self.assertTrue(config["csrf_token"])
		self.assertTrue(config["origin"].startswith("http"))
		self.assertTrue(config["site_label"])
		self.assertTrue(context.js_file.startswith("/assets/frappe_mcp/crenyamcp_web/"))

	def test_config_cannot_close_its_script_tag(self):
		_settings(desk_chat=1)
		with patch("frappe_mcp.www.crenyamcp.site_label", return_value="</script><b>x"):
			context = self._context()
		self.assertNotIn("</script>", context.config_json)
		self.assertEqual(json.loads(context.config_json)["site_label"], "</script><b>x")

	def test_unknown_theme_is_not_passed_on(self):
		_settings(desk_chat=1)
		self.assertIn(json.loads(self._context(theme="<x>").config_json)["theme"], ("light", "dark", "auto"))

	def test_manifest_names_the_bundle_files(self):
		"""Works on a scratch folder, never on the shipped bundle."""
		import tempfile

		from frappe_mcp.www import crenyamcp

		with tempfile.TemporaryDirectory() as folder:

			def write(name, text):
				with open(os.path.join(folder, name), "w") as f:
					f.write(text)

			with patch("frappe_mcp.www.crenyamcp.frappe.get_app_path", return_value=folder):
				write("index.js", "//")
				write("index.css", "/**/")
				js, css = crenyamcp.bundle_files()
				self.assertIn("/index.js", js)
				self.assertIn("/index.css", css)
				write("index.1a2b3c.js", "//")
				write("index.4d5e6f.css", "/**/")
				write(
					"manifest.json",
					json.dumps({"index.js": "index.1a2b3c.js", "index.css": "../../index.4d5e6f.css"}),
				)
				js, css = crenyamcp.bundle_files()
				self.assertIn("index.1a2b3c.js", js)
				self.assertIn("index.4d5e6f.css", css)  # a name only, never a path out of the folder
				write(
					"manifest.json",
					json.dumps(
						{
							"src/web/main.tsx": {
								"file": "index.1a2b3c.js",
								"css": ["index.4d5e6f.css"],
								"isEntry": True,
							}
						}
					),
				)
				js, css = crenyamcp.bundle_files()
				self.assertIn("index.1a2b3c.js", js)
				self.assertIn("index.4d5e6f.css", css)

	def test_the_page_renders(self):
		_settings(desk_chat=1)
		html = frappe.render_template("frappe_mcp/www/crenyamcp.html", self._context(embed="1"))
		self.assertIn('id="crenyamcp-config"', html)
		match = re.search(r'type="application/json">(.*?)</script>', html, re.S)
		self.assertEqual(json.loads(match.group(1))["user"], "Administrator")
		self.assertRegex(html, r'src="/assets/frappe_mcp/crenyamcp_web/[^"/]+\.js\?v=')
		_settings(desk_chat=0)
		html = frappe.render_template("frappe_mcp/www/crenyamcp.html", self._context())
		self.assertIn("not switched on", html)
		self.assertNotIn("crenyamcp-config", html)


class TestSessionPostWithCSRF(FrappeTestCase):
	"""The chat calls the MCP endpoint with the session cookie and X-Frappe-CSRF-Token, on a running
	site. Skipped when none answers at CRENYAMCP_TEST_URL (default: the site's URL)."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		import requests

		cls.requests = requests
		cls.url = os.environ.get("CRENYAMCP_TEST_URL") or frappe.utils.get_url()
		cls.password = frappe.generate_hash(length=14)
		frappe.set_user("Administrator")
		if not frappe.db.exists("Role", PLAIN_ROLE):
			frappe.get_doc({"doctype": "Role", "role_name": PLAIN_ROLE, "desk_access": 1}).insert()
		user = _user(WEB_USER, [PLAIN_ROLE])
		from frappe.utils.password import update_password

		update_password(user, cls.password)
		_settings(desk_chat=1)
		frappe.db.commit()  # the running site reads the committed rows
		cls.addClassCleanup(cls._cleanup)

	@classmethod
	def _cleanup(cls):
		frappe.set_user("Administrator")
		frappe.delete_doc("User", WEB_USER, force=True, delete_permanently=True)
		_settings(desk_chat=0)
		frappe.db.commit()

	def setUp(self):
		if frappe.conf.ignore_csrf:
			self.skipTest("ignore_csrf is on")
		self.session = self.requests.Session()
		# lets one dev server answer for this site whatever its default site is
		self.session.headers["X-Frappe-Site-Name"] = frappe.local.site
		try:
			res = self.session.post(
				f"{self.url}/api/method/login", data={"usr": WEB_USER, "pwd": self.password}, timeout=10
			)
		except self.requests.RequestException:
			self.skipTest(f"no site answering at {self.url}")
		if res.status_code != 200:
			self.skipTest(f"cannot sign in at {self.url}: {res.status_code}")
		page = self.session.get(f"{self.url}/crenyamcp?embed=1", timeout=10).text
		self.token = json.loads(re.search(r'type="application/json">(.*?)</script>', page, re.S).group(1))[
			"csrf_token"
		]

	def _post(self, method, params=None, token=True, **extra):
		headers = {"Content-Type": "application/json"}
		if token:
			headers["X-Frappe-CSRF-Token"] = self.token
		body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
		return self.session.post(
			f"{self.url}/api/method/frappe_mcp.api.mcp", headers=headers, data=json.dumps(body), timeout=30
		)

	def test_tools_list_and_call_with_the_csrf_header(self):
		res = self._post("tools/list")
		self.assertEqual(res.status_code, 200)
		tools = res.json()["result"]["tools"]
		self.assertTrue(any(t["name"] == "site_info" for t in tools))
		res = self._post("tools/call", {"name": "site_info", "arguments": {}})
		self.assertEqual(res.status_code, 200)
		self.assertFalse(res.json()["result"].get("isError"))

	def test_session_post_without_the_token_is_refused(self):
		res = self._post("tools/list", token=False)
		self.assertGreaterEqual(res.status_code, 400)
		self.assertEqual(res.json().get("exc_type"), "CSRFTokenError")

	def test_a_bearer_request_needs_no_csrf_token(self):
		res = self.requests.post(
			f"{self.url}/api/method/frappe_mcp.api.mcp",
			headers={"Content-Type": "application/json", "Authorization": "Bearer nope"},
			data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
			timeout=10,
		)
		# the challenge, not a CSRF error: OAuth handling is untouched
		self.assertEqual(res.status_code, 401)
		self.assertIn("resource_metadata", res.headers.get("WWW-Authenticate", ""))
