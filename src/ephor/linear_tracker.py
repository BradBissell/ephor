"""Linear, read through an MCP server.

:class:`LinearTracker` implements :class:`ephor.tracker.Tracker` by calling
three tools on the MCP server named in ``[mcp]``: ``list_issues`` (the
board), ``get_issue`` (one fresh ticket) and ``get_user`` (who "me" is).
It only ever reads.

The query a board hands to :meth:`LinearTracker.search` is a small JSON
document, ``{"teams": [...], "done_days": N}``, built by
:meth:`ephor.board.BoardSettings.search_query`. It means: my assigned
issues, in these teams (all when empty), dropping finished ones that
finished more than N days ago.

Linear's status *types* map onto the three categories the rest of ephor
already uses, so "done", lane fallbacks and ageing work unchanged:

========================  ==============
Linear ``statusType``     category
========================  ==============
triage, backlog, unstarted  ``new``
started                   ``indeterminate``
completed, canceled       ``done``
========================  ==============

A failure anywhere — no login, a network error, a payload that is not the
shape expected — returns ``None``, never a partial board.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from ephor import mcp_client, mcp_oauth
from ephor.jira_api import Issue, RequestError
from ephor.mcp_oauth import McpSettings

_CATEGORY = {
    "triage": "new",
    "backlog": "new",
    "unstarted": "new",
    "started": "indeterminate",
    "completed": "done",
    "canceled": "done",
    "cancelled": "done",
}
_DONE_NAMES = frozenset({"done", "canceled", "cancelled", "completed"})
# ``https://<host>/<workspace>/issue/`` — everything before a ticket key in an
# issue URL. A key alone completes it, which is how a ticket seen only in the
# board snapshot (never fetched by this process) can still be linked.
_ISSUE_BASE_RE = re.compile(r"^(https://[^/\s]+/[^/\s]+/issue/)[^/\s]+")

# What this process has learned, shared by every LinearTracker. board.load()
# builds a fresh tracker each time the config is read, so per-instance
# memory would be forgotten between one dashboard refresh and the next.
_URLS: dict[str, str] = {}
_BASES: dict[str, str] = {}

PAGE_SIZE = 50
MAX_PAGES = 10


def encode_query(teams: tuple[str, ...], done_days: int) -> str:
    return json.dumps({"teams": list(teams), "done_days": done_days}, sort_keys=True)


def _decode_query(query: str) -> tuple[tuple[str, ...], int] | None:
    try:
        data = json.loads(query)
        teams = data["teams"]
        days = data["done_days"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(teams, list) or not all(isinstance(t, str) for t in teams):
        return None
    if not isinstance(days, int) or isinstance(days, bool) or days < 0:
        return None
    return tuple(teams), days


def _when(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _iso(moment: datetime | None) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds") if moment else ""


def parse_issue(payload: object) -> Issue | None:
    """One issue from the server's JSON, or None when it is not the expected shape."""
    if not isinstance(payload, dict):
        return None
    key, status, kind = payload.get("id"), payload.get("status"), payload.get("statusType")
    if not (isinstance(key, str) and key and isinstance(status, str) and isinstance(kind, str)):
        return None
    category = _CATEGORY.get(kind.lower())
    if category is None:
        return None
    title = payload.get("title")
    assignee, assignee_id = payload.get("assignee"), payload.get("assigneeId")
    priority = payload.get("priority")
    # When did this status begin? Linear does not say, so use the nearest
    # timestamp that does: finished → completed/canceled, started → started,
    # otherwise the last update. An estimate, as Jira's category date is.
    if category == "done":
        since = _when(payload.get("completedAt")) or _when(payload.get("canceledAt"))
    elif category == "indeterminate":
        since = _when(payload.get("startedAt"))
    else:
        since = None
    since = since or _when(payload.get("updatedAt"))
    return Issue(
        key=key,
        status=status,
        status_category=category,
        title=title if isinstance(title, str) else "",
        assignee=assignee if isinstance(assignee, str) else "",
        status_id="",
        assignee_id=assignee_id if isinstance(assignee_id, str) else "",
        status_changed_at=_iso(since),
        priority=str(priority.get("name") or "") if isinstance(priority, dict) else "",
    )


class LinearTracker:
    """Linear over an MCP server (see the module docstring)."""

    name = "linear"

    def __init__(self, settings: McpSettings) -> None:
        self.settings = settings
        self._me: str | None = None

    # -- configuration ----------------------------------------------------

    def is_configured(self) -> bool:
        return self.settings.configured and mcp_oauth.logged_in(self.settings)

    def missing_credentials(self) -> str:
        if not self.settings.configured:
            return "[mcp] url (an https:// URL) in board.toml"
        if not mcp_oauth.logged_in(self.settings):
            return "a login (run `ephor mcp login`)"
        return ""

    def identity(self) -> str:
        who = f"{self.settings.url.lower()}\n{self._me or ''}"
        return hashlib.sha256(who.encode()).hexdigest()[:16]

    def browse_url(self, key: str) -> str:
        """The ticket's page: its own URL when seen, else the workspace's issue URL + key."""
        if not key:
            return ""
        if key in _URLS:
            return _URLS[key]
        base = self._issue_base()
        return f"{base}{key}" if base else ""

    def _base_path(self) -> Any:
        path = mcp_oauth.store_path(self.settings)
        return path.with_name(path.stem + ".issues-url.json")

    def _issue_base(self) -> str:
        """The ``…/issue/`` prefix, from this process or from the last run."""
        cached = _BASES.get(self.settings.url)
        if cached:
            return cached
        try:
            data = json.loads(self._base_path().read_text())
        except (OSError, ValueError):
            return ""
        base = data.get("base") if isinstance(data, dict) else None
        if isinstance(base, str) and _ISSUE_BASE_RE.match(base + "x"):
            _BASES[self.settings.url] = base
            return base
        return ""

    def _learn_base(self, url: str) -> None:
        found = _ISSUE_BASE_RE.match(url)
        if not found or _BASES.get(self.settings.url) == found.group(1):
            return
        _BASES[self.settings.url] = found.group(1)
        path = self._base_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as handle:
                json.dump({"base": found.group(1)}, handle)
            os.replace(tmp, path)
        except OSError:
            pass  # a link that is not remembered across runs is a nuisance, not a failure

    def done_statuses(self) -> frozenset[str]:
        return _DONE_NAMES

    def flagged_field_id(self) -> str | None:
        return ""  # Linear has no "flagged" field

    def last_error(self) -> RequestError | None:
        return mcp_client.last_error()

    # -- reads ------------------------------------------------------------

    def _call(self, tool: str, arguments: dict[str, Any]) -> Any:
        text = mcp_client.call_tool(self.settings, tool, arguments)
        if text is None:
            return None
        try:
            return json.loads(text)
        except ValueError:
            mcp_client._fail(0, f"{tool} did not return JSON")
            return None

    def myself(self) -> str | None:
        data = self._call("get_user", {"query": "me"})
        found = data.get("id") if isinstance(data, dict) else None
        if not isinstance(found, str) or not found:
            if data is not None:
                mcp_client._fail(0, "get_user returned no id")
            return None
        self._me = found
        return found

    def fetch_fresh(self, key: str) -> Issue | None:
        data = self._call("get_issue", {"id": key})
        if data is None:
            return None
        issue = parse_issue(data)
        if issue is None:
            mcp_client._fail(0, "get_issue returned an issue in an unexpected shape")
            return None
        self._remember(data)
        return issue

    def _remember(self, payload: dict[str, Any]) -> None:
        url = payload.get("url")
        if (
            isinstance(url, str)
            and url.startswith("https://")
            and isinstance(payload.get("id"), str)
        ):
            _URLS[payload["id"]] = url
            self._learn_base(url)

    def search(
        self, query: str, fields: tuple[str, ...] = (), **options: Any
    ) -> list[Issue] | None:
        decoded = _decode_query(query)
        if decoded is None:
            mcp_client._fail(0, "the board query is not a Linear query — check [board]")
            return None
        teams, done_days = decoded
        size = int(options.get("page_size") or PAGE_SIZE)
        pages = int(options.get("max_pages") or MAX_PAGES)
        cutoff = datetime.now(UTC) - timedelta(days=done_days)
        found: dict[str, Issue] = {}
        for team in teams or ("",):
            cursor = ""
            for _ in range(pages):
                arguments: dict[str, Any] = {
                    "assignee": "me",
                    "limit": size,
                    "orderBy": "updatedAt",
                }
                if team:
                    arguments["team"] = team
                if cursor:
                    arguments["cursor"] = cursor
                data = self._call("list_issues", arguments)
                issues = data.get("issues") if isinstance(data, dict) else None
                if not isinstance(issues, list):
                    if data is not None:
                        mcp_client._fail(0, "list_issues returned an unexpected shape")
                    return None
                for raw in issues:
                    issue = parse_issue(raw)
                    if issue is None:
                        mcp_client._fail(0, "list_issues returned an issue in an unexpected shape")
                        return None
                    if issue.is_done:
                        finished = _when(issue.status_changed_at)
                        if finished is not None and finished < cutoff:
                            continue
                    self._remember(raw)
                    found[issue.key] = issue
                if data.get("hasNextPage") is not True:
                    break
                nxt = data.get("cursor")
                if not isinstance(nxt, str) or not nxt or nxt == cursor:
                    # More pages exist but we cannot ask for them: an
                    # incomplete board must not pass for a complete one.
                    mcp_client._fail(0, "list_issues has more pages but gave no usable cursor")
                    return None
                cursor = nxt
        return list(found.values())
