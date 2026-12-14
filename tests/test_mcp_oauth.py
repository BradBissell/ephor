"""OAuth for an MCP server: discovery, token storage, refresh, failure modes."""

# ruff: noqa: S105 - the "tokens" and "secrets" in here are made-up test strings
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import stat
import threading
import time
import urllib.request
from typing import Any

import pytest

from ephor import mcp_oauth
from ephor.mcp_oauth import McpSettings, OAuthError

SETTINGS = McpSettings(url="https://mcp.example.com/mcp", client_id="client-1", redirect_port=48123)


def _fake_http(routes: dict[tuple[str, str], Any]):
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake(method: str, url: str, *, form=None, body=None):
        calls.append((method, url, form or body))
        answer = routes.get((method, url))
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            raise OAuthError("HTTP 404")
        return answer

    return fake, calls


RESOURCE = "https://mcp.example.com/.well-known/oauth-protected-resource/mcp"
AS_META = "https://auth.example.com/.well-known/oauth-authorization-server/oauth"
META = {
    "authorization_endpoint": "https://auth.example.com/authorize",
    "token_endpoint": "https://auth.example.com/token",
    "registration_endpoint": "https://auth.example.com/register",
    "code_challenge_methods_supported": ["S256"],
}


def test_discover_follows_protected_resource_to_the_authorization_server(monkeypatch) -> None:
    fake, calls = _fake_http(
        {
            ("GET", RESOURCE): {
                "resource": "https://mcp.example.com/mcp",
                "authorization_servers": ["https://auth.example.com/oauth"],
            },
            ("GET", AS_META): META,
        }
    )
    monkeypatch.setattr(mcp_oauth, "_http", fake)
    found = mcp_oauth.discover("https://mcp.example.com/mcp")
    assert found.token_endpoint == "https://auth.example.com/token"
    assert found.registration_endpoint == "https://auth.example.com/register"
    assert found.resource == "https://mcp.example.com/mcp"
    assert [c[1] for c in calls] == [RESOURCE, AS_META]


def test_discover_rejects_a_server_without_pkce_s256(monkeypatch) -> None:
    weak = {**META, "code_challenge_methods_supported": ["plain"]}
    fake, _ = _fake_http(
        {
            ("GET", RESOURCE): {"authorization_servers": ["https://auth.example.com/oauth"]},
            ("GET", AS_META): weak,
        }
    )
    monkeypatch.setattr(mcp_oauth, "_http", fake)
    with pytest.raises(OAuthError, match="PKCE"):
        mcp_oauth.discover("https://mcp.example.com/mcp")


def test_discover_without_an_authorization_server_is_an_error(monkeypatch) -> None:
    fake, _ = _fake_http({("GET", RESOURCE): {"resource": "x"}})
    monkeypatch.setattr(mcp_oauth, "_http", fake)
    with pytest.raises(OAuthError, match="authorization server"):
        mcp_oauth.discover("https://mcp.example.com/mcp")


def test_http_refuses_endpoints_that_are_not_https() -> None:
    for bad in ("http://auth.example.com/token", "file:///etc/passwd", "ftp://x/y"):
        with pytest.raises(OAuthError, match="non-https"):
            mcp_oauth._http("GET", bad)


def test_pkce_challenge_is_the_s256_of_the_verifier() -> None:
    verifier, challenge = mcp_oauth._pkce()
    digest = hashlib.sha256(verifier.encode()).digest()
    assert challenge == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    assert len(verifier) >= 43


def test_tokens_are_stored_private_and_atomically() -> None:
    mcp_oauth._store_tokens(
        SETTINGS, "client-1", {"access_token": "a", "refresh_token": "r", "expires_in": 3600}, {}
    )
    path = mcp_oauth.store_path(SETTINGS)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert not path.with_suffix(".tmp").exists()
    assert mcp_oauth.logged_in(SETTINGS)
    assert mcp_oauth.logout(SETTINGS) and not mcp_oauth.logged_in(SETTINGS)


def test_a_fresh_token_is_returned_without_any_request(monkeypatch) -> None:
    monkeypatch.setattr(mcp_oauth, "_http", lambda *a, **k: pytest.fail("no request expected"))
    mcp_oauth._save(
        SETTINGS, {"access_token": "live", "refresh_token": "r", "expires_at": time.time() + 3600}
    )
    assert mcp_oauth.access_token(SETTINGS) == "live"


def test_an_expired_token_is_refreshed_and_stored(monkeypatch) -> None:
    fake, calls = _fake_http(
        {
            ("GET", RESOURCE): {"authorization_servers": ["https://auth.example.com/oauth"]},
            ("GET", AS_META): META,
            ("POST", META["token_endpoint"]): {"access_token": "new", "expires_in": 3600},
        }
    )
    monkeypatch.setattr(mcp_oauth, "_http", fake)
    mcp_oauth._save(
        SETTINGS, {"access_token": "old", "refresh_token": "r1", "expires_at": time.time() - 5}
    )
    assert mcp_oauth.access_token(SETTINGS) == "new"
    post = next(c for c in calls if c[0] == "POST")
    assert post[2] == {
        "grant_type": "refresh_token",
        "refresh_token": "r1",
        "client_id": "client-1",
    }
    # The server did not rotate the refresh token, so the old one is kept.
    assert mcp_oauth._load(SETTINGS)["refresh_token"] == "r1"


def test_a_failed_refresh_is_none_with_a_reason_never_a_stale_token(monkeypatch) -> None:
    fake, _ = _fake_http(
        {
            ("GET", RESOURCE): {"authorization_servers": ["https://auth.example.com/oauth"]},
            ("GET", AS_META): META,
            ("POST", META["token_endpoint"]): OAuthError("HTTP 400: invalid_grant"),
        }
    )
    monkeypatch.setattr(mcp_oauth, "_http", fake)
    mcp_oauth._save(
        SETTINGS, {"access_token": "old", "refresh_token": "r1", "expires_at": time.time() - 5}
    )
    assert mcp_oauth.access_token(SETTINGS) is None
    error = mcp_oauth.last_error()
    assert (
        error is not None
        and "ephor mcp login" in error.message
        and "invalid_grant" in error.message
    )


def test_no_login_at_all_is_none_with_a_hint() -> None:
    assert mcp_oauth.access_token(SETTINGS) is None
    error = mcp_oauth.last_error()
    assert error is not None and "ephor mcp login" in error.message


def test_an_unconfigured_server_never_makes_a_request(monkeypatch) -> None:
    monkeypatch.setattr(mcp_oauth, "_http", lambda *a, **k: pytest.fail("no request expected"))
    assert mcp_oauth.access_token(McpSettings(url="http://insecure.example.com")) is None


def test_the_redirect_listener_accepts_only_the_matching_state() -> None:
    def hit(path: str) -> None:
        # Retry until the listener is up: a fixed sleep loses the race on a
        # loaded CI runner.
        for _ in range(100):
            with contextlib.suppress(OSError):
                urllib.request.urlopen(f"http://127.0.0.1:48123{path}", timeout=5).read()
                return
            time.sleep(0.1)

    threading.Thread(target=hit, args=("/callback?code=abc&state=right",), daemon=True).start()
    assert mcp_oauth._wait_for_code(48123, "right", 5) == "abc"

    threading.Thread(target=hit, args=("/callback?code=abc&state=forged",), daemon=True).start()
    with pytest.raises(OAuthError, match="state did not match"):
        mcp_oauth._wait_for_code(48123, "right", 5)


def test_registration_needs_an_endpoint() -> None:
    meta = mcp_oauth.ServerMetadata("https://a/authorize", "https://a/token")
    with pytest.raises(OAuthError, match="client_id"):
        mcp_oauth._register(SETTINGS, meta)


def test_registration_posts_a_public_loopback_client(monkeypatch) -> None:
    fake, calls = _fake_http({("POST", "https://auth.example.com/register"): {"client_id": "abc"}})
    monkeypatch.setattr(mcp_oauth, "_http", fake)
    meta = mcp_oauth.ServerMetadata(
        "https://a/authorize", "https://a/token", "https://auth.example.com/register"
    )
    assert mcp_oauth._register(SETTINGS, meta) == "abc"
    sent = json.loads(json.dumps(calls[0][2]))
    assert sent["token_endpoint_auth_method"] == "none"
    assert sent["redirect_uris"] == ["http://localhost:48123/callback"]
