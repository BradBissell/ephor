"""The Linear tracker: mapping, paging, and refusing anything malformed."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from ephor import linear_tracker, mcp_client
from ephor.linear_tracker import LinearTracker, encode_query, parse_issue
from ephor.mcp_oauth import McpSettings

NOW = datetime.now(UTC)


@pytest.fixture(autouse=True)
def _forget_learned_urls():
    linear_tracker._URLS.clear()
    linear_tracker._BASES.clear()
    yield
    linear_tracker._URLS.clear()
    linear_tracker._BASES.clear()


def _issue(key="ENG-1", status="In Review", kind="started", **extra):
    base = {
        "id": key,
        "title": "Do the thing",
        "status": status,
        "statusType": kind,
        "assignee": "Pat",
        "assigneeId": "u1",
        "priority": {"value": 2, "name": "High"},
        "url": f"https://tracker.example.com/acme/issue/{key}",
        "updatedAt": NOW.isoformat(),
        "startedAt": (NOW - timedelta(days=2)).isoformat(),
        "completedAt": None,
    }
    base.update(extra)
    return base


def _tracker(monkeypatch, pages):
    """A tracker whose server answers list_issues with ``pages`` in order."""
    calls: list[tuple[str, dict]] = []
    queue = list(pages)

    def fake(settings, tool, arguments):
        calls.append((tool, arguments))
        answer = queue.pop(0)
        return answer if answer is None else json.dumps(answer)

    monkeypatch.setattr(mcp_client, "call_tool", fake)
    return LinearTracker(McpSettings(url="https://mcp.example.com/mcp")), calls


@pytest.mark.parametrize(
    ("kind", "category"),
    [
        ("triage", "new"),
        ("backlog", "new"),
        ("unstarted", "new"),
        ("started", "indeterminate"),
        ("completed", "done"),
        ("canceled", "done"),
    ],
)
def test_status_types_map_to_the_shared_categories(kind, category) -> None:
    issue = parse_issue(_issue(kind=kind, completedAt=NOW.isoformat()))
    assert issue is not None and issue.status_category == category
    assert issue.is_done is (category == "done")


def test_parse_issue_carries_the_fields_the_board_uses() -> None:
    issue = parse_issue(_issue())
    assert (issue.key, issue.status, issue.title, issue.assignee, issue.assignee_id) == (
        "ENG-1",
        "In Review",
        "Do the thing",
        "Pat",
        "u1",
    )
    assert issue.priority == "High" and issue.status_changed_at.startswith(
        str((NOW - timedelta(days=2)).year)
    )


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        {},
        {"id": "X"},
        _issue(kind="martian"),
        {**_issue(), "status": None},
        {**_issue(), "id": 7},
    ],
)
def test_unexpected_shapes_are_not_issues(bad) -> None:
    assert parse_issue(bad) is None


def test_search_asks_for_my_issues_per_team_and_merges(monkeypatch) -> None:
    t, calls = _tracker(
        monkeypatch,
        [
            {"issues": [_issue("A-1")], "hasNextPage": False},
            {"issues": [_issue("B-2")], "hasNextPage": False},
        ],
    )
    found = t.search(encode_query(("A", "B"), 7), ("status",))
    assert [i.key for i in found] == ["A-1", "B-2"]
    assert [c[1].get("team") for c in calls] == ["A", "B"]
    assert all(c[0] == "list_issues" and c[1]["assignee"] == "me" for c in calls)


def test_search_without_teams_makes_one_unscoped_call(monkeypatch) -> None:
    t, calls = _tracker(monkeypatch, [{"issues": [_issue()], "hasNextPage": False}])
    assert len(t.search(encode_query((), 7), ())) == 1 and "team" not in calls[0][1]


def test_search_follows_the_cursor(monkeypatch) -> None:
    t, calls = _tracker(
        monkeypatch,
        [
            {"issues": [_issue("A-1")], "hasNextPage": True, "cursor": "c1"},
            {"issues": [_issue("A-2")], "hasNextPage": False},
        ],
    )
    assert [i.key for i in t.search(encode_query((), 7), ())] == ["A-1", "A-2"]
    assert calls[1][1]["cursor"] == "c1"


def test_more_pages_without_a_cursor_is_a_failure_not_a_short_board(monkeypatch) -> None:
    t, _ = _tracker(monkeypatch, [{"issues": [_issue("A-1")], "hasNextPage": True}])
    assert t.search(encode_query((), 7), ()) is None
    assert "cursor" in mcp_client.last_error().message


def test_finished_tickets_age_off_the_board(monkeypatch) -> None:
    old = _issue("A-1", "Done", "completed", completedAt=(NOW - timedelta(days=30)).isoformat())
    recent = _issue("A-2", "Done", "completed", completedAt=(NOW - timedelta(days=1)).isoformat())
    t, _ = _tracker(monkeypatch, [{"issues": [old, recent], "hasNextPage": False}])
    assert [i.key for i in t.search(encode_query((), 7), ())] == ["A-2"]


def test_one_malformed_issue_fails_the_whole_search(monkeypatch) -> None:
    t, _ = _tracker(monkeypatch, [{"issues": [_issue("A-1"), {"id": "A-2"}], "hasNextPage": False}])
    assert t.search(encode_query((), 7), ()) is None


@pytest.mark.parametrize("answer", [None, {"nope": 1}, {"issues": "x"}])
def test_transport_or_shape_failures_are_none(monkeypatch, answer) -> None:
    t, _ = _tracker(monkeypatch, [answer])
    assert t.search(encode_query((), 7), ()) is None


def test_a_query_that_is_not_ours_is_rejected_without_a_request(monkeypatch) -> None:
    t, calls = _tracker(monkeypatch, [])
    assert t.search("project in (X) AND assignee = currentUser()", ()) is None
    assert calls == []


def test_fetch_fresh_and_myself(monkeypatch) -> None:
    t, calls = _tracker(
        monkeypatch, [_issue("A-9"), {"id": "user-1", "name": "Pat"}, {"name": "no id"}]
    )
    assert t.fetch_fresh("A-9").key == "A-9"
    assert calls[0] == ("get_issue", {"id": "A-9"})
    assert t.myself() == "user-1" and calls[1] == ("get_user", {"query": "me"})
    assert t.myself() is None


def test_browse_url_is_learned_from_what_was_read(monkeypatch) -> None:
    t, _ = _tracker(monkeypatch, [{"issues": [_issue("A-1")], "hasNextPage": False}])
    assert t.browse_url("A-1") == ""
    t.search(encode_query((), 7), ())
    assert t.browse_url("A-1") == "https://tracker.example.com/acme/issue/A-1"


def test_configuration_messages_name_what_to_do() -> None:
    assert "[mcp] url" in LinearTracker(McpSettings()).missing_credentials()
    assert (
        "ephor mcp login"
        in LinearTracker(McpSettings(url="https://m.example.com/mcp")).missing_credentials()
    )
    assert not LinearTracker(McpSettings(url="https://m.example.com/mcp")).is_configured()


SETTINGS = McpSettings(url="https://mcp.example.com/mcp")


def test_links_survive_a_new_tracker_object(monkeypatch) -> None:
    # board.load() builds a fresh tracker each time the config is read.
    first, _ = _tracker(monkeypatch, [{"issues": [_issue("A-1")], "hasNextPage": False}])
    first.search(encode_query((), 7), ())
    again = LinearTracker(SETTINGS)
    assert again.browse_url("A-1") == "https://tracker.example.com/acme/issue/A-1"


def test_a_ticket_never_fetched_is_linked_from_the_workspace_url(monkeypatch) -> None:
    t, _ = _tracker(monkeypatch, [{"issues": [_issue("A-1")], "hasNextPage": False}])
    t.search(encode_query((), 7), ())
    assert t.browse_url("B-77") == "https://tracker.example.com/acme/issue/B-77"
    assert t.browse_url("") == ""


def test_the_workspace_url_is_remembered_across_processes(monkeypatch) -> None:
    t, _ = _tracker(monkeypatch, [{"issues": [_issue("A-1")], "hasNextPage": False}])
    t.search(encode_query((), 7), ())
    path = t._base_path()
    assert path.exists() and (path.stat().st_mode & 0o777) == 0o600
    # A new process knows nothing in memory, only what the last run wrote.
    linear_tracker._URLS.clear()
    linear_tracker._BASES.clear()
    assert LinearTracker(SETTINGS).browse_url("A-5") == "https://tracker.example.com/acme/issue/A-5"


def test_no_link_is_invented_before_anything_has_been_seen() -> None:
    assert LinearTracker(SETTINGS).browse_url("A-1") == ""


@pytest.mark.parametrize(
    "url", ["http://tracker.example.com/acme/issue/A-1", "javascript:alert(1)", ""]
)
def test_urls_that_are_not_https_are_never_used(monkeypatch, url) -> None:
    t, _ = _tracker(monkeypatch, [{"issues": [_issue("A-1", url=url)], "hasNextPage": False}])
    t.search(encode_query((), 7), ())
    assert t.browse_url("A-1") == "" and t.browse_url("Z-9") == ""


def test_an_https_url_of_another_shape_links_only_its_own_ticket(monkeypatch) -> None:
    t, _ = _tracker(
        monkeypatch,
        [{"issues": [_issue("A-1", url="https://tracker.example.com/A-1")], "hasNextPage": False}],
    )
    t.search(encode_query((), 7), ())
    assert t.browse_url("A-1") == "https://tracker.example.com/A-1"
    assert t.browse_url("Z-9") == ""  # no workspace prefix was learned from it


def test_a_corrupt_remembered_url_is_ignored() -> None:
    t = LinearTracker(SETTINGS)
    path = t._base_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"base": "javascript:alert(1)//issue/"}))
    assert t.browse_url("A-1") == ""
    path.write_text("not json")
    assert t.browse_url("A-1") == ""
