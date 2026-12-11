"""OAuth discovery for the MCP connector.

- Protected Resource Metadata (RFC 9728) and Authorization Server Metadata (RFC 8414), both
  reachable from `/.well-known/...` through `website_redirects` in hooks.py.
- Dynamic Client Registration (RFC 7591) that creates a Frappe `OAuth Client` restricted to the
  redirect URIs allow-listed in MCP Settings.
- The `WWW-Authenticate` challenge for 401s on the MCP endpoint, including the 401s Frappe raises
  itself (in `validate_auth`) before the endpoint runs, added by the `after_request` hook.
- Client ID Metadata Documents (the MCP spec's preferred registration): a client whose client_id is
  an https URL is accepted by fetching that document and keeping an `OAuth Client` named by the URL,
  restricted to the allow-listed redirect URIs (`before_request` hook).
- RFC 8707 resource indicators: a `resource` sent to the authorize, approve or token endpoint must
  name this site's MCP endpoint; anything else is refused (`before_request` hook).
- RFC 9207: the authorization response carries `iss` (added to the approve redirect in
  `after_request`).

Authorization, consent, token issuing (with PKCE) and revocation are Frappe's own
`frappe.integrations.oauth2` endpoints.
"""

import ipaddress
import json
import re
import socket
import time
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import frappe
from frappe import _
from frappe.oauth import get_url_delimiter
from frappe.rate_limiter import rate_limit
from frappe.utils import add_days, get_url, now_datetime
from werkzeug.exceptions import HTTPException
from werkzeug.wrappers import Response

from frappe_mcp.settings import get_settings

MCP_ENDPOINT = "/api/method/frappe_mcp.api.mcp"
AUTHORIZE_PATH = "/api/method/frappe.integrations.oauth2.authorize"
APPROVE_PATH = "/api/method/frappe.integrations.oauth2.approve"
TOKEN_PATH = "/api/method/frappe.integrations.oauth2.get_token"
OAUTH_PATHS = (AUTHORIZE_PATH, APPROVE_PATH, TOKEN_PATH)
CIMD_MAX_BYTES = 16 * 1024
CIMD_TIMEOUT_SECONDS = 5
CIMD_REFRESH_SECONDS = 3600
MAX_CLIENT_ID_LENGTH = 140  # Frappe's name column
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
DEFAULT_CLIENT_NAME = "MCP client"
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


MCP_PROTECTED_RESOURCE_PATH = PROTECTED_RESOURCE_PATH + MCP_ENDPOINT  # RFC 9728 path-suffixed form
AUTH_SERVER_PATH = "/.well-known/oauth-authorization-server"


def www_authenticate_header():
	# the resource-specific metadata, which this app always serves (also on Frappe v16, where the
	# site-wide /.well-known/ paths may belong to Frappe's own OAuth metadata)
	return f'Bearer resource_metadata="{get_url()}{MCP_PROTECTED_RESOURCE_PATH}"'


def after_request(response, request):
	"""`after_request` hook: Frappe calls it with (response, request) after every request.

	- 401 on the MCP endpoint: also when `validate_auth` raised 401 for an Authorization header that
	  resolved to Guest (expired or revoked Bearer token, wrong API key) — there `mcp()` never ran, so
	  add the challenge here.
	- The approve redirect back to the client: add `iss` (RFC 9207), so the client can tell which
	  authorization server answered.
	"""
	if response is None or request is None:
		return
	path = request.path or ""
	if response.status_code == 401 and MCP_PATH_RE.match(path):
		# always this app's challenge: Frappe v16 adds its own (after this hook), pointing at site-wide
		# metadata whose resource is the site, not the MCP endpoint; v16 applies
		# frappe.local.response_headers last, so the challenge goes there too
		challenge = www_authenticate_header()
		response.headers["WWW-Authenticate"] = challenge
		extra = getattr(frappe.local, "response_headers", None)
		if extra is not None:
			extra["WWW-Authenticate"] = challenge
	elif path == APPROVE_PATH and response.status_code in (301, 302, 303, 307):
		location = response.headers.get("Location")
		if location:
			response.headers["Location"] = with_issuer(location)


def with_issuer(location):
	"""`location` with iss=<this site> added to its query, when it is an authorization response."""
	parts = urlsplit(location)
	query = parse_qsl(parts.query, keep_blank_values=True)
	keys = {k for k, _v in query}
	if "iss" in keys or not ({"code", "error"} & keys):
		return location
	return urlunsplit(parts._replace(query=urlencode([*query, ("iss", get_url())])))


def accepted_resources():
	"""The resource identifiers this site answers for: its MCP endpoint (any API version prefix,
	with or without a trailing slash) and the site itself."""
	site = get_url()
	paths = (
		"/api/method/frappe_mcp.api.mcp",
		"/api/v1/method/frappe_mcp.api.mcp",
		"/api/v2/method/frappe_mcp.api.mcp",
	)
	return {site, site + "/"} | {site + p for p in paths} | {site + p + "/" for p in paths}


class InvalidTarget(frappe.ValidationError):
	http_status_code = 400


class _Answered(HTTPException):
	"""Ends the request with a ready response (Frappe returns an HTTPException's own response)."""

	def __init__(self, response):
		super().__init__(response=response)


def _core_serves(kind):
	"""Frappe v16 answers /.well-known/ itself when its OAuth Settings switch the metadata on."""
	try:
		from frappe.integrations.oauth2 import is_oauth_metadata_enabled
	except ImportError:
		return False  # Frappe v15: the paths reach this app through website_redirects
	return bool(is_oauth_metadata_enabled(kind))


def _well_known(path):
	"""This app's discovery documents for a /.well-known/ path, or None to leave the path alone."""
	if path.rstrip("/") == MCP_PROTECTED_RESOURCE_PATH:
		return protected_resource()
	if path.rstrip("/") == PROTECTED_RESOURCE_PATH and not _core_serves("resource"):
		return protected_resource()
	if path.rstrip("/") == AUTH_SERVER_PATH and not _core_serves("auth_server"):
		return authorization_server()
	return None


def before_request():
	"""`before_request` hook: this app's /.well-known/ discovery documents (answered here because
	Frappe v16 routes every /.well-known/ path to its own handler before website redirects run), and,
	for Frappe's OAuth endpoints, the RFC 8707 resource check and the OAuth Client of a client that
	identifies itself with a metadata document URL."""
	request = getattr(frappe, "request", None)
	if request is None:
		return
	path = request.path or ""
	if path.startswith("/.well-known/") and request.method in ("GET", "HEAD"):
		if get_settings().enabled and (response := _well_known(path)) is not None:
			raise _Answered(response)
		return
	if path not in OAUTH_PATHS:
		return
	form = frappe.form_dict
	resources = request.args.getlist("resource") + request.form.getlist("resource")
	if resources and not set(resources) <= accepted_resources():
		raise InvalidTarget(
			_("invalid_target: this server only issues tokens for {0}").format(get_url(MCP_ENDPOINT))
		)
	client_id = form.get("client_id")
	if isinstance(client_id, str) and client_id.startswith("https://"):
		ensure_metadata_client(client_id)
	if request.path in (AUTHORIZE_PATH, APPROVE_PATH) and isinstance(client_id, str):
		one_line_redirect_uris(client_id)
		allow_loopback_port(client_id, form.get("redirect_uri"))


MAX_LOOPBACK_URIS = 20


def one_line_redirect_uris(client_id):
	"""Frappe's own client registration (v16 `register_client`) and the OAuth Client form keep one
	redirect URI per line, but Frappe checks a redirect against the list split on spaces, so a client
	with more than one URI fails with "Mismatching redirect URI". Store them space-separated."""
	uris = frappe.db.get_value("OAuth Client", client_id, "redirect_uris")
	if not uris or ("\n" not in uris and "\r" not in uris and "\t" not in uris):
		return
	frappe.db.set_value("OAuth Client", client_id, "redirect_uris", get_url_delimiter().join(uris.split()))


def _without_port(uri):
	parts = urlsplit(uri)
	return urlunsplit(
		parts._replace(netloc=parts.hostname if ":" not in (parts.hostname or "") else f"[{parts.hostname}]")
	)


def allow_loopback_port(client_id, redirect_uri):
	"""RFC 8252 7.3: a native client registers http://localhost/callback and redirects to
	http://localhost:<any port>/callback. Frappe matches redirect URIs exactly, so add the exact
	loopback URI to an MCP client (signed-in user only) when the same host and path is registered."""
	if (
		frappe.session.user == "Guest"
		or not isinstance(redirect_uri, str)
		or not is_loopback_redirect(redirect_uri)
	):
		return
	settings = get_settings()
	if not settings.get("allow_loopback_redirects"):
		return
	row = frappe.db.get_value("OAuth Client", client_id, ["app_name", "redirect_uris"], as_dict=True)
	if not row or not (row.app_name or "").endswith(CLIENT_NAME_SUFFIX):
		return
	delimiter = get_url_delimiter()
	registered = [u for u in (row.redirect_uris or "").strip().split(delimiter) if u]
	if redirect_uri in registered:
		return
	if _without_port(redirect_uri) not in {_without_port(u) for u in registered if is_loopback_redirect(u)}:
		return
	fixed = [u for u in registered if not is_loopback_redirect(u) or urlsplit(u).port is None]
	extra = [u for u in registered if is_loopback_redirect(u) and urlsplit(u).port is not None]
	updated = fixed + [*extra, redirect_uri][-MAX_LOOPBACK_URIS:]
	frappe.db.set_value("OAuth Client", client_id, "redirect_uris", delimiter.join(updated))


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
			"client_id_metadata_document_supported": True,
			"authorization_response_iss_parameter_supported": True,
		}
	)


# RFC 7591 dynamic client registration is unauthenticated by design; gated by the enabled flag,
# the redirect URI allow-list and a per-IP rate limit.
# nosemgrep: frappe-semgrep-rules.rules.security.guest-whitelisted-method
@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=REGISTER_LIMIT_PER_IP, seconds=REGISTER_WINDOW_SECONDS)
def register():
	_count_registration()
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


# ---------------------------------------------------------------- Client ID Metadata Documents


class MetadataClientError(frappe.ValidationError):
	http_status_code = 400


def ensure_metadata_client(client_id):
	"""Keep an OAuth Client named `client_id` (an https URL) in step with the document at that URL.

	Only for a signed-in user (the authorize step after login), so anonymous requests cannot make the
	site fetch URLs or create clients; refreshed at most once an hour. A client registered this way is
	public: it authenticates with PKCE, and gets only redirect URIs MCP Settings allows.
	"""
	settings = get_settings()
	if not settings.enabled or frappe.session.user == "Guest":
		return
	if len(client_id) > MAX_CLIENT_ID_LENGTH:
		raise MetadataClientError(_("invalid_client: client_id URL is too long"))
	cache_key = f"frappe_mcp:cimd:{client_id}"
	exists = frappe.db.exists("OAuth Client", client_id)
	if exists and frappe.cache.get_value(cache_key):
		return

	document = fetch_client_metadata(client_id)
	if document.get("client_id") != client_id:
		raise MetadataClientError(_("invalid_client: the metadata document's client_id must equal its URL"))
	redirect_uris = document.get("redirect_uris")
	if not isinstance(redirect_uris, list) or not all(isinstance(u, str) for u in redirect_uris):
		raise MetadataClientError(_("invalid_client: the metadata document needs redirect_uris"))
	allowed = allowed_redirect_uris(settings)
	usable = [u for u in dict.fromkeys(redirect_uris) if is_redirect_allowed(u, settings, allowed)]
	if not usable:
		raise MetadataClientError(
			_("invalid_redirect_uri: none of the client's redirect URIs are allowed here")
		)

	values = {
		"app_name": sanitize_client_name(document.get("client_name")) + CLIENT_NAME_SUFFIX,
		"redirect_uris": get_url_delimiter().join(usable),
		"default_redirect_uri": usable[0],
		"grant_type": "Authorization Code",
		"response_type": "Code",
		"scopes": get_url_delimiter().join(SCOPES),
		"skip_authorization": 0,
	}
	if exists:
		client = frappe.get_doc("OAuth Client", client_id)
		client.update(values)
		client.save(ignore_permissions=True)
	else:
		if _clients_created_today() >= MAX_CLIENTS_PER_DAY:
			raise MetadataClientError(_("Too many client registrations today, try again later"))
		client = frappe.get_doc(
			{"doctype": "OAuth Client", "client_secret": frappe.generate_hash(length=32), **values}
		)
		client.insert(ignore_permissions=True, set_name=client_id)
	frappe.cache.set_value(cache_key, 1, expires_in_sec=CIMD_REFRESH_SECONDS)


def fetch_client_metadata(url):
	"""GET a client metadata document: https only, a public address only, no redirects, small."""
	import requests

	parts = urlsplit(url)
	if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.fragment:
		raise MetadataClientError(_("invalid_client: client_id must be a plain https URL"))
	if not _is_public_host(parts.hostname):
		raise MetadataClientError(_("invalid_client: client_id must point at a public address"))
	try:
		with requests.get(
			url,
			timeout=CIMD_TIMEOUT_SECONDS,
			allow_redirects=False,
			stream=True,
			headers={"Accept": "application/json"},
		) as response:
			if response.status_code != 200:
				raise MetadataClientError(_("invalid_client: the metadata document could not be fetched"))
			body = response.raw.read(CIMD_MAX_BYTES + 1, decode_content=True)
	except requests.RequestException:
		raise MetadataClientError(_("invalid_client: the metadata document could not be fetched")) from None
	if len(body) > CIMD_MAX_BYTES:
		raise MetadataClientError(_("invalid_client: the metadata document is too large"))
	try:
		document = json.loads(body)
	except ValueError:
		raise MetadataClientError(_("invalid_client: the metadata document is not JSON")) from None
	if not isinstance(document, dict):
		raise MetadataClientError(_("invalid_client: the metadata document is not a JSON object"))
	return document


def _is_public_host(hostname):
	try:
		infos = socket.getaddrinfo(hostname, 443, proto=socket.IPPROTO_TCP)
	except OSError:
		return False
	return bool(infos) and all(ipaddress.ip_address(info[4][0]).is_global for info in infos)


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


def _registration_key():
	return frappe.cache.make_key(f"frappe_mcp:register:{frappe.local.request_ip or 'unknown'}")


def _count_registration():
	"""Mirrors the register rate limit in a key of our own (Frappe's limiter key differs between
	versions), so the status check can say how many registrations this address has left."""
	key = _registration_key()
	if not frappe.cache.get(key):
		frappe.cache.setex(key, REGISTER_WINDOW_SECONDS, 0)
	frappe.cache.incrby(key, 1)


def _registrations_left():
	key = _registration_key()
	used = int(frappe.cache.get(key) or 0)
	ttl = frappe.cache.ttl(key) if used else 0
	return max(REGISTER_LIMIT_PER_IP - used, 0), max(int(ttl or 0), 0)


# Public by design, like the discovery documents: the connection check in apps runs before sign-in.
# It names only what an app needs to connect, never data or settings beyond these switches.
# nosemgrep: frappe-semgrep-rules.rules.security.guest-whitelisted-method
@frappe.whitelist(allow_guest=True, methods=["GET"])
@rate_limit(limit=60, seconds=60)
def status():
	from frappe_mcp import __version__

	settings = get_settings()
	left, reset_seconds = _registrations_left()
	return {
		"frappe_mcp": __version__,
		"frappe": int(str(frappe.__version__).split(".")[0] or 0),
		"enabled": bool(settings.enabled),
		"site": get_url(),
		"mcp_endpoint": get_url(MCP_ENDPOINT),
		"registration_endpoint": get_url("/api/method/frappe_mcp.oauth.register"),
		"desktop_sign_in": bool(settings.allow_loopback_redirects),
		"registrations_left": left,
		"registration_limit": REGISTER_LIMIT_PER_IP,
		"registrations_reset_seconds": reset_seconds,
		# how many installed apps' access rules refuse everyone on this Frappe (names: site_info)
		"permission_hook_issues": _permission_hook_issues(),
	}


def _permission_hook_issues() -> int:
	from frappe_mcp.permission_audit import hook_issues

	try:
		return len(hook_issues())
	except Exception:
		return 0
