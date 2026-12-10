"""OAuth for an MCP server that fronts a ticket tracker.

A tracker reached through an MCP server over HTTP is authorised with the
standard OAuth 2.1 flow for MCP clients, and nothing here is specific to one
server. Given only the server's URL:

* :func:`discover` finds the authorization server from the server's
  protected-resource metadata (RFC 9728) and reads its metadata (RFC 8414).
* :func:`login` registers ephor as a public client when the server allows it
  (RFC 7591, no secret), then runs the authorization-code flow with PKCE
  (S256) through a loopback redirect and stores the tokens.
* :func:`access_token` returns a usable access token, refreshing it when it
  is about to expire.

Tokens live in ``<config dir>/mcp/<server>.json``, mode 0600, written by
atomic rename. A refresh that fails returns ``None`` and records why
(:func:`last_error`), never an empty answer: callers treat it as "unknown".

Everything that touches the network goes through :func:`_http`, so tests
replace one function. TLS verification is always on.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ephor import filelock
from ephor.config import config_dir
from ephor.jira_api import RequestError

_TIMEOUT_SEC = 15.0
LOGIN_TIMEOUT_SEC = 300.0
# Refresh a little early so a token does not expire between the check and the call.
_EXPIRY_SKEW_SEC = 60.0
DEFAULT_REDIRECT_PORT = 8765
DEFAULT_SCOPES = ("openid", "offline_access")


@dataclass(frozen=True)
class McpSettings:
    """The ``[mcp]`` table: which server, and how ephor presents itself to it."""

    url: str = ""
    # Prepended to the tracker's tool names (a gateway that namespaces tools
    # as ``<connector>__<tool>`` needs ``tool_prefix = "<connector>__"``).
    tool_prefix: str = ""
    client_name: str = "ephor"
    # Pre-registered client id. Empty means register one on first login.
    client_id: str = ""
    redirect_port: int = DEFAULT_REDIRECT_PORT
    scopes: tuple[str, ...] = DEFAULT_SCOPES

    @property
    def redirect_uri(self) -> str:
        return f"http://localhost:{self.redirect_port}/callback"

    @property
    def configured(self) -> bool:
        return self.url.lower().startswith("https://")


@dataclass(frozen=True)
class ServerMetadata:
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str = ""
    resource: str = ""
    scopes_supported: tuple[str, ...] = field(default_factory=tuple)


class OAuthError(Exception):
    """A step of discovery, registration or login failed; the message says which."""


_LAST = threading.local()


def last_error() -> RequestError | None:
    found = getattr(_LAST, "error", None)
    return found if isinstance(found, RequestError) else None


def _set_error(error: RequestError | None) -> None:
    _LAST.error = error


# --------------------------------------------------------------------- network


def _ssl_context() -> ssl.SSLContext:
    """The default context; on a Python without root certificates, the system bundle."""
    ctx = ssl.create_default_context()
    if not ctx.get_ca_certs():
        for bundle in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
            if os.path.exists(bundle):
                return ssl.create_default_context(cafile=bundle)
    return ctx


def _http(
    method: str,
    url: str,
    *,
    form: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One request, JSON in and out. Raises :class:`OAuthError` with a short reason."""
    if not url.lower().startswith("https://"):
        # Endpoints come from server metadata; never follow one off https
        # (file:, http:, ftp:) — that is also what makes urlopen safe here.
        raise OAuthError(f"refusing a non-https endpoint: {url.split(':', 1)[0]}:")
    headers = {"accept": "application/json"}
    data: bytes | None = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["content-type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        headers["content-type"] = "application/json"
    request = urllib.request.Request(url, data, headers, method=method)  # noqa: S310 - https only, checked above
    try:
        with urllib.request.urlopen(  # noqa: S310 - https only, checked above
            request, timeout=_TIMEOUT_SEC, context=_ssl_context()
        ) as resp:
            payload = json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        text = ""
        try:
            detail = json.loads(exc.read(2048) or b"{}")
            if isinstance(detail, dict):
                text = str(detail.get("error_description") or detail.get("error") or "")
        except (OSError, ValueError):
            pass
        raise OAuthError(f"HTTP {exc.code}: {text}".rstrip(": ")) from None
    except (OSError, ValueError) as exc:
        raise OAuthError(
            f"no usable answer from {urllib.parse.urlsplit(url).netloc}: {exc}"
        ) from None
    if not isinstance(payload, dict):
        raise OAuthError("the server answered with something other than a JSON object")
    return payload


# ------------------------------------------------------------------- discovery


def _well_known(base: str, suffix: str) -> str:
    """``<origin>/.well-known/<suffix><path>`` — the path-insertion form RFC 9728/8414 use."""
    parts = urllib.parse.urlsplit(base)
    path = parts.path.rstrip("/")
    return f"{parts.scheme}://{parts.netloc}/.well-known/{suffix}{path}"


def discover(mcp_url: str) -> ServerMetadata:
    """The authorization server behind ``mcp_url``. Raises :class:`OAuthError`."""
    resource = _http("GET", _well_known(mcp_url, "oauth-protected-resource"))
    servers = resource.get("authorization_servers")
    if not isinstance(servers, list) or not servers or not isinstance(servers[0], str):
        raise OAuthError("the server does not name an authorization server")
    issuer = servers[0]
    meta: dict[str, Any] | None = None
    for url in (
        _well_known(issuer, "oauth-authorization-server"),
        _well_known(issuer, "openid-configuration"),
        issuer.rstrip("/") + "/.well-known/oauth-authorization-server",
        issuer.rstrip("/") + "/.well-known/openid-configuration",
    ):
        try:
            meta = _http("GET", url)
            break
        except OAuthError:
            continue
    if meta is None:
        raise OAuthError(f"no authorization-server metadata at {issuer}")
    auth, token = meta.get("authorization_endpoint"), meta.get("token_endpoint")
    if not isinstance(auth, str) or not isinstance(token, str):
        raise OAuthError("the authorization server metadata lacks an authorize or token endpoint")
    methods = meta.get("code_challenge_methods_supported")
    if isinstance(methods, list) and "S256" not in methods:
        raise OAuthError("the authorization server does not support PKCE S256")
    reg = meta.get("registration_endpoint")
    scopes = resource.get("scopes_supported")
    return ServerMetadata(
        authorization_endpoint=auth,
        token_endpoint=token,
        registration_endpoint=reg if isinstance(reg, str) else "",
        resource=str(resource.get("resource") or mcp_url),
        scopes_supported=tuple(s for s in scopes if isinstance(s, str))
        if isinstance(scopes, list)
        else (),
    )


# ----------------------------------------------------------------- token store


def store_path(settings: McpSettings) -> Path:
    key = hashlib.sha256(settings.url.encode()).hexdigest()[:12]
    return config_dir() / "mcp" / f"{key}.json"


def _load(settings: McpSettings) -> dict[str, Any]:
    try:
        data = json.loads(store_path(settings).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) and data.get("url") == settings.url else {}


def _save(settings: McpSettings, data: dict[str, Any]) -> None:
    path = store_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump({**data, "url": settings.url}, handle)
    os.replace(tmp, path)


def logged_in(settings: McpSettings) -> bool:
    return bool(_load(settings).get("refresh_token") or _load(settings).get("access_token"))


def logout(settings: McpSettings) -> bool:
    try:
        store_path(settings).unlink()
    except FileNotFoundError:
        return False
    return True


# ----------------------------------------------------------------------- login


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    return verifier, challenge.decode()


def _register(settings: McpSettings, meta: ServerMetadata) -> str:
    if not meta.registration_endpoint:
        raise OAuthError("the server has no client registration endpoint — set client_id in [mcp]")
    reply = _http(
        "POST",
        meta.registration_endpoint,
        body={
            "client_name": settings.client_name,
            "redirect_uris": [settings.redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
    )
    client_id = reply.get("client_id")
    if not isinstance(client_id, str) or not client_id:
        raise OAuthError("client registration did not return a client_id")
    return client_id


def _wait_for_code(port: int, state: str, timeout: float) -> str:
    """Serve the loopback redirect once; returns the authorization code."""
    got: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            return

        def do_GET(self) -> None:
            parts = urllib.parse.urlsplit(self.path)
            if parts.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            got.update({k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()})
            self.send_response(200)
            self.send_header("content-type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ephor: login received. You can close this tab.")

    try:
        server = http.server.HTTPServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        raise OAuthError(f"cannot listen on port {port} for the login redirect: {exc}") from None
    server.timeout = timeout
    try:
        deadline = time.monotonic() + timeout
        while not got and time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    if got.get("error"):
        raise OAuthError(f"the server refused the login: {got['error']}")
    if got.get("state") != state or "code" not in got:
        raise OAuthError("no valid login redirect arrived (timed out, or the state did not match)")
    return got["code"]


def _store_tokens(
    settings: McpSettings, client_id: str, reply: dict[str, Any], old: dict[str, Any]
) -> None:
    access = reply.get("access_token")
    if not isinstance(access, str) or not access:
        raise OAuthError("the token endpoint did not return an access token")
    expires = reply.get("expires_in")
    lifetime = float(expires) if isinstance(expires, int | float) and expires > 0 else 3600.0
    refresh = reply.get("refresh_token")
    _save(
        settings,
        {
            "client_id": client_id,
            "access_token": access,
            "refresh_token": refresh
            if isinstance(refresh, str) and refresh
            else old.get("refresh_token", ""),
            "expires_at": time.time() + lifetime,
        },
    )


def login(settings: McpSettings, *, open_browser: bool = True, announce: Any = print) -> None:
    """Interactive login. Raises :class:`OAuthError` with the reason on any failure."""
    if not settings.configured:
        raise OAuthError("[mcp] url must be an https:// URL")
    meta = discover(settings.url)
    stored = _load(settings)
    client_id = (
        settings.client_id or str(stored.get("client_id") or "") or _register(settings, meta)
    )
    verifier, challenge = _pkce()
    state = secrets.token_urlsafe(16)
    scope = " ".join(settings.scopes)
    query = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": settings.redirect_uri,
            "scope": scope,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": meta.resource,
        }
    )
    url = f"{meta.authorization_endpoint}?{query}"
    announce("Open this URL to sign in (it should open on its own):")
    announce(url)
    if open_browser:
        webbrowser.open(url)
    code = _wait_for_code(settings.redirect_port, state, LOGIN_TIMEOUT_SEC)
    reply = _http(
        "POST",
        meta.token_endpoint,
        form={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    _store_tokens(settings, client_id, reply, {})


# ---------------------------------------------------------------------- tokens


def access_token(settings: McpSettings, *, force_refresh: bool = False) -> str | None:
    """A valid access token, refreshing when needed; None (see :func:`last_error`) if not."""
    _set_error(None)
    if not settings.configured:
        _set_error(RequestError(0, "[mcp] url is not set"))
        return None
    data = _load(settings)
    token = data.get("access_token")
    expires = data.get("expires_at")
    fresh = isinstance(expires, int | float) and expires - _EXPIRY_SKEW_SEC > time.time()
    if isinstance(token, str) and token and fresh and not force_refresh:
        return token
    refresh = data.get("refresh_token")
    if not isinstance(refresh, str) or not refresh:
        _set_error(RequestError(401, "not logged in — run `ephor mcp login`"))
        return None
    lock = store_path(settings).with_suffix(".lock")
    lock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with filelock.locked(lock, timeout=10.0):
        # Another process may have refreshed while this one waited.
        again = _load(settings)
        exp2 = again.get("expires_at")
        if (
            not force_refresh
            and isinstance(again.get("access_token"), str)
            and isinstance(exp2, int | float)
            and exp2 - _EXPIRY_SKEW_SEC > time.time()
        ):
            return str(again["access_token"])
        try:
            meta = discover(settings.url)
            client_id = settings.client_id or str(again.get("client_id") or "")
            reply = _http(
                "POST",
                meta.token_endpoint,
                form={
                    "grant_type": "refresh_token",
                    "refresh_token": str(again.get("refresh_token") or refresh),
                    "client_id": client_id,
                },
            )
            _store_tokens(settings, client_id, reply, again)
        except OAuthError as exc:
            _set_error(RequestError(401, f"token refresh failed ({exc}) — run `ephor mcp login`"))
            return None
    return str(_load(settings).get("access_token") or "") or None
