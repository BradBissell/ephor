"""The ticket tracker behind the board and the flows tick.

Everything ephor asks a tracker goes through :class:`Tracker`: who am I, what
is on the board, what is this one ticket's state right now, and where do I
open it. Today there is one implementation, :class:`JiraTracker`, which
forwards to :mod:`ephor.jira_api`. The seam exists so another tracker can be
added without touching the tick, the snapshot or the dashboard.

The vocabulary callers rely on is deliberately small and tracker-neutral:

* :class:`Issue` carries a status *name* and a status *category*. The category
  uses three values (``new``, ``indeterminate``, ``done``) whatever the
  tracker calls them, so "done" and the lane fallback work the same way
  everywhere.
* ``search`` takes a query string in the tracker's own language. The board
  builds it from ``board.toml``; only the tracker has to understand it.
* A failed call returns ``None``, never a partial answer. The tick's rule
  "unknown never means unmet" depends on that for every implementation.

Implementations are looked up at call time (``jira_api.search`` is read when
``search`` runs, not when this module is imported), so tests and callers that
replace a function on the underlying module keep working.
"""

from __future__ import annotations

from typing import Any, Protocol

from ephor import jira_api
from ephor.jira_api import Issue, RequestError
from ephor.mcp_oauth import McpSettings

__all__ = [
    "NAMES",
    "Issue",
    "JiraTracker",
    "RequestError",
    "Tracker",
    "active",
    "build",
    "by_name",
    "configure",
    "reset",
]

# The values ``[board] tracker`` accepts.
NAMES: tuple[str, ...] = ("jira", "linear")
DEFAULT = "jira"


class Tracker(Protocol):
    """What the board and the tick need from a ticket tracker. Blocking calls."""

    name: str

    def is_configured(self) -> bool:
        """True when a lookup would actually be attempted (credentials present)."""
        ...

    def missing_credentials(self) -> str:
        """What is missing from the configuration, naming it for the user; "" if nothing."""
        ...

    def identity(self) -> str:
        """A short fingerprint of who the credentials sign in as; "" when unconfigured."""
        ...

    def myself(self) -> str | None:
        """The signed-in account's stable id, or None when it could not be read."""
        ...

    def search(self, query: str, fields: tuple[str, ...], **options: Any) -> list[Issue] | None:
        """Every issue ``query`` matches, or None on any failure (never a partial list).

        ``options`` may carry ``page_size``, ``max_pages`` and ``flagged_field``.
        """
        ...

    def fetch_fresh(self, key: str) -> Issue | None:
        """One issue, read uncached, immediately before acting on it."""
        ...

    def last_error(self) -> RequestError | None:
        """Why the most recent request on this thread failed, if it did."""
        ...

    def flagged_field_id(self) -> str | None:
        """The id of the tracker's "flagged" field, "" when it has none, None if unknown."""
        ...

    def browse_url(self, key: str) -> str:
        """The ticket's page in a browser, or "" when that is not known."""
        ...

    def done_statuses(self) -> frozenset[str]:
        """Status names that count as finished, lowercased."""
        ...


class JiraTracker:
    """Jira Cloud over its REST API, via :mod:`ephor.jira_api`."""

    name = "jira"

    def is_configured(self) -> bool:
        return jira_api.is_configured()

    def missing_credentials(self) -> str:
        return jira_api.missing_credentials()

    def identity(self) -> str:
        return jira_api.identity()

    def myself(self) -> str | None:
        return jira_api.myself()

    def search(self, query: str, fields: tuple[str, ...], **options: Any) -> list[Issue] | None:
        return jira_api.search(query, fields, **options)

    def fetch_fresh(self, key: str) -> Issue | None:
        return jira_api.fetch_fresh(key)

    def last_error(self) -> RequestError | None:
        return jira_api.last_error()

    def flagged_field_id(self) -> str | None:
        return jira_api.flagged_field_id()

    def browse_url(self, key: str) -> str:
        return jira_api.browse_url(key)

    def done_statuses(self) -> frozenset[str]:
        return jira_api.done_statuses()


_JIRA = JiraTracker()
_selected: Tracker | None = None


def build(name: str, mcp: McpSettings | None = None) -> Tracker:
    """The tracker called ``name`` (one of :data:`NAMES`)."""
    if name == "jira":
        return _JIRA
    if name == "linear":
        from ephor.linear_tracker import LinearTracker

        return LinearTracker(mcp or McpSettings())
    raise ValueError(f"unknown tracker {name!r}; expected one of {', '.join(NAMES)}")


def by_name(name: str) -> Tracker:
    return build(name)


def configure(config: Any) -> None:
    """Select the board's tracker from a loaded :class:`ephor.board.BoardConfig`.

    Called by :func:`ephor.board.load`, the one place ``board.toml`` is read,
    so every process that reads the board also knows which tracker it names.
    ``None`` (no board file) selects Jira.
    """
    global _selected
    if config is None:
        _selected = _JIRA
        return
    _selected = build(config.board.tracker, config.mcp)


def reset() -> None:
    """Forget the selection (tests)."""
    global _selected
    _selected = None


def active() -> Tracker:
    """The tracker ``[board] tracker`` names; Jira when there is no board file."""
    if _selected is None:
        from ephor import board

        board.load()  # selects the tracker as a side effect
        if _selected is None:
            configure(None)
    assert _selected is not None
    return _selected
