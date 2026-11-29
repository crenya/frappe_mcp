"""OAuth discovery for the MCP connector.

- Protected Resource Metadata (RFC 9728) and Authorization Server Metadata (RFC 8414), both
  reachable from `/.well-known/...` through `website_redirects` in hooks.py.
- Dynamic Client Registration (RFC 7591) that creates a Frappe `OAuth Client` restricted to the
  redirect URIs allow-listed in MCP Settings.
- The `WWW-Authenticate` challenge for 401s on the MCP endpoint, including the 401s Frappe raises
  itself (in `validate_auth`) before the endpoint runs, added by the `after_request` hook.

Authorization, consent, token issuing (with PKCE) and revocation are Frappe's own
`frappe.integrations.oauth2` endpoints.
"""

import json
import re
import time
import unicodedata
from urllib.parse import urlsplit

import frappe
from frappe import _
from frappe.oauth import get_url_delimiter
from frappe.rate_limiter import rate_limit
from frappe.utils import add_days, get_url, now_datetime
from werkzeug.wrappers import Response

from frappe_mcp.settings import get_settings

MCP_ENDPOINT = "/api/method/frappe_mcp.api.mcp"
MCP_PATH_RE = re.compile(r"^/api/(?:v1/|v2/)?method/frappe_mcp\.api\.mcp/?$")
PROTECTED_RESOURCE_PATH = "/.well-known/oauth-protected-resource"

SCOPES = ["all", "openid"]
GRANT_TYPES = ["authorization_code", "refresh_token"]
RESPONSE_TYPES = ["code"]
# Frappe's token endpoint reads client credentials from the form body only (no HTTP Basic), so
# client_secret_basic is not advertised; register() substitutes client_secret_post for it.
TOKEN_ENDPOINT_AUTH_METHODS = ["client_secret_post", "none"]
DEFAULT_TOKEN_ENDPOINT_AUTH_METHOD = "client_secret_post"

# OAuth Clients created by register() carry this suffix in app_name (shown on Frappe's consent
# screen) so they can be told apart from manually created clients and rate limited.
CLIENT_NAME_SUFFIX = " (MCP)"
DEFAULT_CLIENT_NAME = "Claude"
MAX_CLIENT_NAME_LENGTH = 100
MAX_CLIENTS_PER_DAY = 50  # global backstop
REGISTER_LIMIT_PER_IP = 10
REGISTER_WINDOW_SECONDS = 3600
# RFC 8252 7.3: native apps (Claude Code, Cursor, VS Code, desktop MCP clients) receive the code on
# a loopback listener whose port is chosen at run time, so these match on any port and path.
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
# The Crenya MCP phone app's own scheme (RFC 8252 private-use URI): iOS suspends an app while the browser
# is open, so phones cannot receive a loopback redirect. Exact match only; PKCE still guards the code.
NATIVE_APP_REDIRECTS = {"crenyamcp://callback"}


def www_authenticate_header():
	return f'Bearer resource_metadata="{get_url()}{PROTECTED_RESOURCE_PATH}"'


def after_request(response, request):
	"""`after_request` hook: Frappe calls it with (response, request) after every request, also when
	`validate_auth` raised 401 for an Authorization header that resolved to Guest (expired or revoked
	Bearer token, wrong API key) — there `mcp()` never ran, so add the challenge here."""
	if response is None or request is None or response.status_code != 401:
		return
	if not MCP_PATH_RE.match(request.path or ""):
		return
	if "WWW-Authenticate" not in response.headers:
		response.headers["WWW-Authenticate"] = www_authenticate_header()


# RFC 9728 metadata must be public (fetched before login); returns only public URLs, no data.
# nosemgrep: frappe-semgrep-rules.rules.security.guest-whitelisted-method
@frappe.whitelist(allow_guest=True, methods=["GET"])
def protected_resource():
	return _json_response(
		{
			"resource": get_url(MCP_ENDPOINT),
			"authorization_servers": [get_url()],
			"scopes_supported": SCOPES,
			"bearer_methods_supported": ["header"],
			"resource_name": frappe.local.site,
		}
	)


# RFC 8414 metadata must be public (fetched before login); returns only public URLs, no data.
# nosemgrep: frappe-semgrep-rules.rules.security.guest-whitelisted-method
@frappe.whitelist(allow_guest=True, methods=["GET"])
def authorization_server():
	site = get_url()
	return _json_response(
		{
			"issuer": site,
			"authorization_endpoint": f"{site}/api/method/frappe.integrations.oauth2.authorize",
			"token_endpoint": f"{site}/api/method/frappe.integrations.oauth2.get_token",
			"revocation_endpoint": f"{site}/api/method/frappe.integrations.oauth2.revoke_token",
			"registration_endpoint": f"{site}/api/method/frappe_mcp.oauth.register",
			"response_types_supported": RESPONSE_TYPES,
			"grant_types_supported": GRANT_TYPES,
			"code_challenge_methods_supported": ["S256"],
			"token_endpoint_auth_methods_supported": TOKEN_ENDPOINT_AUTH_METHODS,
			"scopes_supported": SCOPES,
		}
	)


# RFC 7591 dynamic client registration is unauthenticated by design; gated by the enabled flag,
# the redirect URI allow-list and a per-IP rate limit.
# nosemgrep: frappe-semgrep-rules.rules.security.guest-whitelisted-method
@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=REGISTER_LIMIT_PER_IP, seconds=REGISTER_WINDOW_SECONDS)
def register():
	settings = get_settings()
	if not settings.enabled:
		return _error(403, "access_denied", _("The MCP connector is disabled on this site"))

	try:
		data = json.loads(frappe.request.get_data(as_text=True) or "")
	except ValueError:
		return _error(400, "invalid_client_metadata", _("Request body must be a JSON object"))
	if not isinstance(data, dict):
		return _error(400, "invalid_client_metadata", _("Request body must be a JSON object"))

	redirect_uris = data.get("redirect_uris")
	if (
		not isinstance(redirect_uris, list)
		or not redirect_uris
		or not all(isinstance(uri, str) and uri for uri in redirect_uris)
	):
		return _error(400, "invalid_redirect_uri", _("redirect_uris must be a non-empty list of URIs"))
	redirect_uris = list(dict.fromkeys(redirect_uris))
	allowed = allowed_redirect_uris(settings)
	rejected = [uri for uri in redirect_uris if not is_redirect_allowed(uri, settings, allowed)]
	if rejected:
		return _error(400, "invalid_redirect_uri", _("One or more redirect URIs are not allowed"))

	for key, supported in (("grant_types", GRANT_TYPES), ("response_types", RESPONSE_TYPES)):
		requested = data.get(key)
		if requested is None:
			continue
		if not isinstance(requested, list) or not set(requested) <= set(supported):
			return _error(
				400,
				"invalid_client_metadata",
				_("{0} must be a subset of {1}").format(key, ", ".join(supported)),
			)

	# RFC 7591 3.2.1: the server may replace requested metadata values it does not support
	auth_method = data.get("token_endpoint_auth_method")
	if not isinstance(auth_method, str) or auth_method not in TOKEN_ENDPOINT_AUTH_METHODS:
		auth_method = DEFAULT_TOKEN_ENDPOINT_AUTH_METHOD

	client_name = sanitize_client_name(data.get("client_name"))

	if _clients_created_today() >= MAX_CLIENTS_PER_DAY:
		return _error(429, "too_many_requests", _("Too many client registrations today, try again later"))

	client = frappe.get_doc(
		{
			"doctype": "OAuth Client",
			"app_name": client_name + CLIENT_NAME_SUFFIX,
			"client_secret": frappe.generate_hash(length=32),
			"redirect_uris": get_url_delimiter().join(redirect_uris),
			"default_redirect_uri": redirect_uris[0],
			"grant_type": "Authorization Code",
			"response_type": "Code",
			"scopes": get_url_delimiter().join(SCOPES),
			"skip_authorization": 0,
		}
	)
	client.insert(ignore_permissions=True)

	return _json_response(
		{
			"client_id": client.client_id,
			"client_secret": client.client_secret,
			"client_id_issued_at": int(time.time()),
			"client_secret_expires_at": 0,
			"redirect_uris": redirect_uris,
			"grant_types": GRANT_TYPES,
			"response_types": RESPONSE_TYPES,
			"token_endpoint_auth_method": auth_method,
			"client_name": client_name,
		},
		status=201,
		no_store=True,
	)


def sanitize_client_name(value):
	"""Plain text only: drop `<`, `>`, `"` and control/format characters, collapse whitespace,
	cap the length; falls back to the default name."""
	if not isinstance(value, str):
		return DEFAULT_CLIENT_NAME
	cleaned = "".join(
		" " if ch.isspace() else ch
		for ch in value
		if ch not in '<>"' and (ch.isspace() or unicodedata.category(ch)[0] != "C")
	)
	cleaned = " ".join(cleaned.split())[:MAX_CLIENT_NAME_LENGTH].strip()
	return cleaned or DEFAULT_CLIENT_NAME


def allowed_redirect_uris(settings=None):
	settings = settings or get_settings()
	return {line.strip() for line in (settings.allowed_redirect_uris or "").splitlines() if line.strip()}


def is_redirect_allowed(uri, settings=None, allowed=None):
	settings = settings or get_settings()
	if uri in (allowed if allowed is not None else allowed_redirect_uris(settings)):
		return True
	# native apps (desktop loopback, the phone app's scheme) share the one switch
	return bool(settings.get("allow_loopback_redirects")) and (
		is_loopback_redirect(uri) or uri in NATIVE_APP_REDIRECTS
	)


def is_loopback_redirect(uri):
	"""`http://127.0.0.1|localhost|[::1][:port]/path`, without credentials or a fragment."""
	try:
		parts = urlsplit(uri)
		parts.port  # raises ValueError on a malformed port
	except ValueError:
		return False
	return (
		parts.scheme == "http"
		and parts.hostname in LOOPBACK_HOSTS
		and "@" not in parts.netloc
		and not parts.fragment
	)


def _clients_created_today():
	return frappe.db.count(
		"OAuth Client",
		{
			"app_name": ["like", f"%{CLIENT_NAME_SUFFIX}"],
			"creation": [">", add_days(now_datetime(), -1)],
		},
	)


def _error(status, error, description):
	return _json_response({"error": error, "error_description": description}, status=status, no_store=True)


def _json_response(body, status=200, no_store=False):
	response = Response(json.dumps(body), status=status, content_type="application/json")
	if no_store:
		response.headers["Cache-Control"] = "no-store"
		response.headers["Pragma"] = "no-cache"
	return response
