"""The MCP-over-HTTP client: handshake, tool calls, and every way it can fail."""

# ruff: noqa: S105, S106, S107 - the "tokens" and "secrets" in here are made-up test strings
from __future__ import annotations

import json
from typing import ClassVar

import pytest

from ephor import mcp_client, mcp_oauth
from ephor.mcp_oauth import McpSettings

SETTINGS = McpSettings(url="https://mcp.example.com/mcp", tool_prefix="trk__", client_id="c")


def _script(monkeypatch, replies, *, token="tok"):
    """Replace the transport: ``replies`` maps a method/tool to a reply or exception."""
    sent: list[dict] = []
    monkeypatch.setattr(mcp_oauth, "access_token", lambda s, force_refresh=False: token)

    def fake_post(settings, tok, message, session):
        sent.append({"message": message, "token": tok, "session": session})
        method = message.get("method")
        key = message["params"]["name"] if method == "tools/call" else method
        answer = replies[key]
        if callable(answer):
            answer = answer(tok)
        if isinstance(answer, Exception):
            raise answer
        return answer, "sess-1"

    monkeypatch.setattr(mcp_client, "_post", fake_post)
    return sent


INIT = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}


def _result(text: str, *, is_error: bool = False) -> dict:
    result = {"content": [{"type": "text", "text": text}]}
    if is_error:
        result["isError"] = True
    return {"jsonrpc": "2.0", "id": 2, "result": result}


def test_call_tool_handshakes_then_returns_the_text_of_the_tool(monkeypatch) -> None:
    sent = _script(
        monkeypatch,
        {"initialize": INIT, "notifications/initialized": None, "trk__list": _result('{"a": 1}')},
    )
    assert mcp_client.call_tool(SETTINGS, "list", {"x": 1}) == '{"a": 1}'
    assert [s["message"].get("method") for s in sent] == [
        "initialize",
        "notifications/initialized",
        "tools/call",
    ]
    assert sent[-1]["message"]["params"] == {"name": "trk__list", "arguments": {"x": 1}}
    assert sent[-1]["session"] == "sess-1" and mcp_client.last_error() is None


def test_a_jsonrpc_error_is_none_with_a_reason(monkeypatch) -> None:
    _script(
        monkeypatch,
        {
            "initialize": INIT,
            "notifications/initialized": None,
            "trk__list": {
                "jsonrpc": "2.0",
                "id": 2,
                "error": {"code": -32602, "message": "bad arguments"},
            },
        },
    )
    assert mcp_client.call_tool(SETTINGS, "list", {}) is None
    assert "bad arguments" in mcp_client.last_error().message


def test_a_tool_that_reports_iserror_is_none(monkeypatch) -> None:
    _script(
        monkeypatch,
        {
            "initialize": INIT,
            "notifications/initialized": None,
            "trk__list": _result("boom", is_error=True),
        },
    )
    assert mcp_client.call_tool(SETTINGS, "list", {}) is None
    assert "boom" in mcp_client.last_error().message


def test_an_http_failure_is_none_and_keeps_the_status(monkeypatch) -> None:
    _script(monkeypatch, {"initialize": mcp_client._Http(503, "busy", 7.0)})
    assert mcp_client.call_tool(SETTINGS, "list", {}) is None
    error = mcp_client.last_error()
    assert (error.status, error.retry_after) == (503, 7.0)


def test_a_401_refreshes_once_and_retries_with_the_new_token(monkeypatch) -> None:
    seen: list[str] = []

    def init(tok):
        seen.append(tok)
        return mcp_client._Unauthorized() if tok == "stale" else INIT

    sent = _script(
        monkeypatch,
        {"initialize": init, "notifications/initialized": None, "trk__list": _result("ok")},
        token="stale",
    )
    monkeypatch.setattr(
        mcp_oauth,
        "access_token",
        lambda s, force_refresh=False: "fresh" if force_refresh else "stale",
    )
    assert mcp_client.call_tool(SETTINGS, "list", {}) == "ok"
    assert seen == ["stale", "fresh"]
    assert sent[-1]["token"] == "fresh"


def test_a_401_that_survives_the_refresh_is_none(monkeypatch) -> None:
    _script(monkeypatch, {"initialize": mcp_client._Unauthorized()})
    assert mcp_client.call_tool(SETTINGS, "list", {}) is None
    assert "ephor mcp login" in mcp_client.last_error().message


def test_no_token_means_no_request_and_a_login_hint(monkeypatch) -> None:
    monkeypatch.setattr(mcp_oauth, "access_token", lambda s, force_refresh=False: None)
    monkeypatch.setattr(mcp_client, "_post", lambda *a, **k: pytest.fail("no request expected"))
    assert mcp_client.call_tool(SETTINGS, "list", {}) is None
    assert mcp_client.last_error() is not None


def test_post_reads_the_json_message_out_of_an_event_stream(monkeypatch) -> None:
    body = 'event: message\ndata: {"jsonrpc": "2.0", "id": 2, "result": {"content": []}}\n\n'

    class Resp:
        headers: ClassVar[dict[str, str]] = {"mcp-session-id": "s9"}

        def read(self):
            return body.encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(mcp_client.urllib.request, "urlopen", lambda *a, **k: Resp())
    reply, session = mcp_client._post(
        SETTINGS, "t", {"jsonrpc": "2.0", "id": 2, "method": "x"}, None
    )
    assert session == "s9" and reply["result"] == {"content": []}
    assert json.dumps(reply)
