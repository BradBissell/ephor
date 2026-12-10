"""A small MCP client for the streamable-HTTP transport.

An MCP server over HTTP is a JSON-RPC endpoint: POST a message to one URL
with a bearer token, read back JSON (or a short server-sent-event stream
holding one JSON message). ephor only needs three things from it:

* the handshake (``initialize`` then the ``initialized`` notification),
* ``tools/call`` to run one tool, and
* the tool's answer, which the server wraps as text blocks.

:func:`call_tool` does all three for one call and returns the tool's text.
Any failure — no token, a refused connection, an error status, a JSON-RPC
error, a tool that reports ``isError`` — returns ``None`` and records a
:class:`~ephor.jira_api.RequestError` (:func:`last_error`). It never returns
a partial answer: the tick treats ``None`` as "unknown" and changes nothing.
A 401 refreshes the token once and retries.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from typing import Any

from ephor import mcp_oauth
from ephor.jira_api import RequestError
from ephor.mcp_oauth import McpSettings

PROTOCOL_VERSION = "2025-06-18"
_TIMEOUT_SEC = 30.0
_ERROR_TEXT_LIMIT = 160

_LAST = threading.local()


def last_error() -> RequestError | None:
    found = getattr(_LAST, "error", None)
    return found if isinstance(found, RequestError) else None


def _fail(status: int, message: str, retry_after: float | None = None) -> None:
    text = " ".join(message.split())
    if len(text) > _ERROR_TEXT_LIMIT:
        text = text[: _ERROR_TEXT_LIMIT - 1] + "…"
    _LAST.error = RequestError(status, text, retry_after)


class _Unauthorized(Exception):
    pass


def _post(
    settings: McpSettings, token: str, message: dict[str, Any], session: str | None
) -> tuple[dict[str, Any] | None, str | None]:
    """Send one message. Returns (the JSON-RPC reply or None for a notification, session id)."""
    headers = {
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
        "authorization": f"Bearer {token}",
        "mcp-protocol-version": PROTOCOL_VERSION,
    }
    if session:
        headers["mcp-session-id"] = session
    request = urllib.request.Request(  # noqa: S310 - settings.url is validated as https
        settings.url, json.dumps(message).encode(), headers, method="POST"
    )
    try:
        with urllib.request.urlopen(  # noqa: S310 - settings.url is validated as https
            request, timeout=_TIMEOUT_SEC, context=mcp_oauth._ssl_context()
        ) as resp:
            session = resp.headers.get("mcp-session-id") or session
            raw = resp.read().decode(errors="replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise _Unauthorized from None
        retry = exc.headers.get("retry-after") if exc.headers else None
        try:
            wait = float(retry) if retry else None
        except ValueError:
            wait = None
        raise _Http(exc.code, str(exc.reason or ""), wait) from None
    except (OSError, ValueError) as exc:
        raise _Http(0, str(exc), None) from None
    if "id" not in message:
        return None, session
    for line in raw.splitlines():
        if line.startswith("data:"):
            raw = line[5:].strip()
            break
    try:
        reply = json.loads(raw)
    except ValueError:
        raise _Http(0, "the server's reply was not JSON", None) from None
    return (reply if isinstance(reply, dict) else None), session


class _Http(Exception):
    def __init__(self, status: int, message: str, retry_after: float | None) -> None:
        super().__init__(message)
        self.status, self.message, self.retry_after = status, message, retry_after


def _session(settings: McpSettings, token: str) -> str | None:
    reply, session = _post(
        settings,
        token,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": settings.client_name, "version": "1"},
            },
        },
        None,
    )
    if reply is None or "result" not in reply:
        raise _Http(0, "the server did not complete the MCP handshake", None)
    _post(settings, token, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session)
    return session


def call_tool(settings: McpSettings, name: str, arguments: dict[str, Any]) -> str | None:
    """Run tool ``settings.tool_prefix + name``; return its text, or None on any failure."""
    _LAST.error = None
    token = mcp_oauth.access_token(settings)
    if token is None:
        failure = mcp_oauth.last_error()
        _LAST.error = failure or RequestError(401, "not logged in — run `ephor mcp login`")
        return None
    for attempt in (0, 1):
        try:
            session = _session(settings, token)
            reply, _ = _post(
                settings,
                token,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": settings.tool_prefix + name, "arguments": arguments},
                },
                session,
            )
        except _Unauthorized:
            refreshed = (
                mcp_oauth.access_token(settings, force_refresh=True) if attempt == 0 else None
            )
            if refreshed is None:
                _fail(401, "the server rejected the token — run `ephor mcp login`")
                return None
            token = refreshed
            continue
        except _Http as exc:
            _fail(exc.status, exc.message, exc.retry_after)
            return None
        break
    else:  # pragma: no cover - the loop always breaks or returns
        return None
    if reply is None:
        _fail(0, "no reply to the tool call")
        return None
    if "error" in reply:
        err = reply["error"]
        _fail(0, f"tool call failed: {err.get('message') if isinstance(err, dict) else err}")
        return None
    result = reply.get("result")
    if not isinstance(result, dict):
        _fail(0, "the tool call returned no result")
        return None
    blocks = result.get("content")
    text = (
        "".join(
            b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"
        )
        if isinstance(blocks, list)
        else ""
    )
    if result.get("isError") is True:
        _fail(0, f"the tool reported an error: {text}")
        return None
    return text
