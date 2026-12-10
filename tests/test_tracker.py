"""The tracker seam: Jira behind a protocol, looked up at call time."""

from __future__ import annotations

import pytest

from ephor import jira_api, tracker


def test_active_tracker_is_jira_and_listed() -> None:
    assert tracker.NAMES == ("jira", "linear")
    assert tracker.active().name == "jira"
    assert tracker.by_name("jira") is tracker.active()


def test_unknown_tracker_name_is_an_error() -> None:
    with pytest.raises(ValueError, match="unknown tracker"):
        tracker.by_name("nope")


def test_calls_reach_the_module_at_call_time(monkeypatch: pytest.MonkeyPatch) -> None:
    # Replacing a function on jira_api after import must still take effect.
    seen: dict[str, object] = {}

    def fake_search(query: str, fields: tuple[str, ...] = (), **options: object) -> list[object]:
        seen.update(query=query, fields=fields, options=options)
        return []

    monkeypatch.setattr(jira_api, "search", fake_search)
    monkeypatch.setattr(jira_api, "myself", lambda: "acct-1")
    t = tracker.active()
    assert t.search("project = X", ("status",), flagged_field="customfield_1") == []
    assert seen == {
        "query": "project = X",
        "fields": ("status",),
        "options": {"flagged_field": "customfield_1"},
    }
    assert t.myself() == "acct-1"


def test_search_failure_stays_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jira_api, "search", lambda *a, **k: None)
    assert tracker.active().search("project = X", ("status",)) is None
