"""The factory, measured a week at a time: throughput, flow, human load, yield, cost.

:mod:`ephor.audit` answers *what did each session cost and did its PR ship*.
That is the agent's view. The question that decides how many agents are worth
running is a different one — *is the whole line delivering more, and what is
it costing the one human it all queues on?* — and it is answered per ticket,
per week, from the tape ephor already keeps:

* **Done tickets per week** — tickets, not PRs: a PR is a means.
* **Lead time** In Progress → Done, and **cycle time per lane** — from the
  ``ticket_transitioned`` lines the flows tick writes. A ticket that came
  onto the board already in progress (a board of "my tickets" sees most
  tickets first the moment they are assigned and started) starts at Jira's
  status-category change date, and the report counts how many did.
* **Human wait per Done ticket** — minutes its sessions spent in
  ``WAITING_PERMISSION`` / ``WAITING_ANSWER`` (the dashboard's
  ``status_changed`` lines) plus the confirm latency of its flow runs
  (``flow_created`` awaiting → ``flow_approved`` / ``flow_cancelled``). This
  is the factory's load on its constraint.
* **Agent success** — merged ÷ (merged + closed-unmerged) PRs, with the close
  reasons ``ephor work close-reason`` recorded ("unrecorded" otherwise); and
  the stricter merged ÷ (merged + closed for ``agent-output`` or with no
  reason recorded), which leaves out PRs closed for spec and WIP reasons.
* **Rework** — backward lane moves (Peer Review → In Progress, Done → …).
* **Equivalent $ per Done ticket** — :mod:`ephor.audit`'s per-session cost,
  summed over the sessions that started in that Done's cycle. Still not a
  bill.
* **Review findings** — :mod:`ephor.review_findings`, per week and per
  reviewer.

Three rules this module keeps, because a weekly number is read once and
trusted:

**Medians and p85, never means.** One ticket that sat a fortnight in review
moves a mean by days and a median by nothing. p85 is the "most tickets, not
the outlier" ceiling a promise can be made against.

**Every figure carries its n.** A solo developer's factory finishes tens of
tickets a month. "p50 2d (n=3)" is honest; "p50 2d" from three tickets reads
like a trend.

**Unobserved is excluded, not zero.** A ticket whose start is unknown has
no lead time — it is counted in the notes, not as a zero. Waits are only seen while the dashboard
runs (it is the only writer of session status lines), and the report says so.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any

from ephor import eventlog, tracker
from ephor.board import BoardSettings
from ephor.review_findings import (
    Finding,
    FindingStats,
    Unmatched,
    by_label,
    by_reviewer,
    finding_time,
    stats,
)

# Why a PR closed without merging. Most closed agent PRs did not fail on the
# agent's output: they were the wrong approach, superseded or abandoned —
# spec and WIP problems — which is the distinction the breakdown exists for.
CLOSE_REASONS = (
    "wrong-approach",
    "superseded",
    "abandoned",
    "design-rejected",
    "exploration",
    "agent-output",
)
UNRECORDED = "unrecorded"
AGENT_OUTPUT = "agent-output"

WAITING = frozenset({"WAITING_PERMISSION", "WAITING_ANSWER"})
_DEAD = "DEAD"
# One wait longer than this is counted as this long: a session left at a
# prompt overnight (or over a weekend) is a window nobody was looking at,
# not a measure of the load on the human. ``ephor audit --wait-cap``.
DEFAULT_WAIT_CAP_SEC = 8 * 3600.0
_IN_PROGRESS = "indeterminate"  # Jira's status-category key
_DONE = "done"
_NEW = "new"
# "A → B" (status names may hold spaces); "→ B" for a ticket new to the board.
_ARROW = re.compile(r"^\s*(.*?)\s*→\s*(.+?)\s*$")
_PR_DETAIL = re.compile(r"^#(\d+):\s*(\S+)\s*→\s*(\S+)\s*$")


def percentile(values: Sequence[float], p: float) -> float | None:
    """Nearest-rank percentile (``p`` in (0, 1]), or None for no values.

    Nearest-rank rather than interpolated: with n=3 an interpolated p85 is a
    number no ticket ever had, and small n is the normal case here.
    """
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(p * len(ordered)))
    return ordered[rank - 1]


def spread(values: Sequence[float]) -> dict[str, Any]:
    """``{"n", "p50", "p85"}`` for ``values``."""
    return {"n": len(values), "p50": percentile(values, 0.5), "p85": percentile(values, 0.85)}


def parse_time(raw: str) -> datetime | None:
    """An aware datetime from an ISO-8601 string, or None (naive or unreadable)."""
    try:
        moment = datetime.fromisoformat((raw or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def week_of(moment: datetime) -> str:
    """The ISO week ``moment`` falls in, in local time: ``2026-W47``."""
    year, week, _ = moment.astimezone().isocalendar()
    return f"{year}-W{week:02d}"


def week_starts(now: datetime, weeks: int) -> list[date]:
    """The Mondays of the last ``weeks`` ISO weeks, oldest first, ending with ``now``'s."""
    local = now.astimezone()
    monday = local.date() - timedelta(days=local.weekday())
    return [monday - timedelta(weeks=back) for back in range(weeks - 1, -1, -1)]


# --- the tape, folded ------------------------------------------------------------


@dataclass(frozen=True)
class Move:
    """One logged status transition, with its category and lane resolved."""

    ticket: str
    at: datetime
    from_status: str
    to_status: str
    from_category: str
    to_category: str
    from_lane: str
    to_lane: str
    from_index: int
    to_index: int
    appeared: bool
    # A ticket new to the board: when Jira says its status category last
    # changed (an estimate of when its current spell began), else None.
    entered_at: datetime | None = None
    # The snapshot's per-ticket entry counter (see ephor.flows.snapshot):
    # with to_status, it names one visit. None on lines that predate it.
    seq: int | None = None

    @property
    def backward(self) -> bool:
        """A move to an earlier lane: rework (review bounced it, Done reopened)."""
        return not self.appeared and self.from_index >= 0 and 0 <= self.to_index < self.from_index


def _category(status: str, logged: str, board: BoardSettings | None) -> str:
    """The status category: as logged, else inferred from the board's lanes, else by name.

    Lines written before categories were logged carry none. The current
    board is the best guess for them — first lane new, last lane done — and
    without a board, ``EPHOR_JIRA_DONE_STATUSES``' names.
    """
    if logged:
        return logged.lower()
    if not status:
        return ""
    if board is not None and board.columns:
        lane = board.column_for(status)
        names = [c.name for c in board.columns]
        if lane == names[-1]:
            return _DONE
        if lane == names[0]:
            return _NEW
        if lane in names:
            return _IN_PROGRESS
        return ""
    return _DONE if status.strip().lower() in tracker.active().done_statuses() else ""


def _lane(status: str, logged: object, board: BoardSettings | None) -> tuple[str, int]:
    names = [c.name for c in board.columns] if board is not None else []
    if isinstance(logged, str) and logged:
        lane = logged
    elif board is not None and status:
        lane = board.column_for(status)
    else:
        lane = status
    return lane, (names.index(lane) if lane in names else -1)


def moves(events: Iterable[eventlog.Event], board: BoardSettings | None = None) -> list[Move]:
    """Every ``ticket_transitioned`` line as a :class:`Move`, oldest first.

    A move is logged before the snapshot that records it is saved, so a
    tick whose save fails logs it again on the next tick. ``(ticket, seq,
    to_status)`` names one visit, and its first line is the one kept — a
    repeat would read as a second completion and a zero-second lane visit.
    Lines without a ``seq`` (older ones) are taken as they are.
    """
    found: list[Move] = []
    seen: set[tuple[str, int, str]] = set()
    for event in events:
        if event.kind is not eventlog.EventKind.TICKET_TRANSITIONED or not event.ticket:
            continue
        when = parse_time(event.at)
        if when is None:
            continue
        extra = event.extra or {}
        appeared = bool(extra.get("appeared"))
        frm = str(extra.get("from_status") or "")
        to = str(extra.get("to_status") or "")
        if not to:
            match = _ARROW.match(event.detail.replace("(new on board)", ""))
            if match is None:
                continue
            frm, to = match.group(1), match.group(2)
        if "appeared" not in extra:
            appeared = not frm
        from_lane, from_index = _lane(frm, extra.get("from_lane"), board) if frm else ("", -1)
        to_lane, to_index = _lane(to, extra.get("to_lane"), board)
        # A logged position beats a recomputed one: it is the board of the time.
        logged_from, logged_to = extra.get("from_lane_index"), extra.get("to_lane_index")
        if isinstance(logged_from, int) and not isinstance(logged_from, bool):
            from_index = logged_from
        if isinstance(logged_to, int) and not isinstance(logged_to, bool):
            to_index = logged_to
        raw_seq = extra.get("seq")
        seq = raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else None
        if seq is not None:
            visit = (event.ticket.upper(), seq, to.strip().lower())
            if visit in seen:
                continue
            seen.add(visit)
        found.append(
            Move(
                ticket=event.ticket.upper(),
                at=when,
                from_status=frm,
                to_status=to,
                from_category=_category(frm, str(extra.get("from_category") or ""), board),
                to_category=_category(to, str(extra.get("to_category") or ""), board),
                from_lane=from_lane,
                to_lane=to_lane,
                from_index=from_index,
                to_index=to_index,
                appeared=appeared,
                entered_at=parse_time(str(extra.get("entered_at") or "")) if appeared else None,
                seq=seq,
            )
        )
    found.sort(key=lambda m: m.at)
    return found


@dataclass(frozen=True)
class Completion:
    """A ticket reaching Done, and what its cycle up to then looked like."""

    ticket: str
    done_at: datetime
    started_at: datetime | None  # None: the start of this cycle is unknown
    backward_moves: int
    # The start is Jira's category-change date for a ticket that came into
    # view already in progress, not a move the tick saw.
    start_estimated: bool = False
    # The ticket's previous completion, if any: nothing before it belongs
    # to this cycle, whether or not this cycle's start was seen.
    previous_done_at: datetime | None = None

    @property
    def floor(self) -> datetime:
        """The earliest moment that can belong to this cycle."""
        return (
            self.started_at
            or self.previous_done_at
            or datetime.min.replace(tzinfo=self.done_at.tzinfo)
        )


def completions(all_moves: Sequence[Move]) -> list[Completion]:
    """One per observed move into a done-category status from outside one.

    The cycle is everything since the ticket's previous completion, or
    since it last came (back) onto the board; its start is the first
    observed move into an in-progress status in it. A ticket that appeared
    on the board already in progress starts at Jira's category-change date
    when that was logged; one that skipped straight to done has no start.
    """
    by_ticket: dict[str, list[Move]] = {}
    for move in all_moves:
        by_ticket.setdefault(move.ticket, []).append(move)
    done: list[Completion] = []
    for ticket, history in by_ticket.items():
        cycle: list[Move] = []
        previous: datetime | None = None
        for move in history:
            if move.appeared:
                # Back on the board after a spell out of view: whatever began
                # before it may have finished (or restarted) unseen, so the
                # cycle starts over at Jira's date for this appearance.
                cycle = [move]
                continue
            finishing = move.to_category == _DONE and move.from_category != _DONE
            if not finishing:
                cycle.append(move)
                continue
            start: datetime | None = None
            estimated = False
            for earlier in cycle:
                if earlier.appeared and earlier.to_category == _IN_PROGRESS:
                    # Already under way when it came into view (the usual case
                    # for a board of "my tickets": assigned as it is started).
                    # Jira's category-change date is when it left to-do.
                    if earlier.entered_at is not None and earlier.entered_at <= move.at:
                        start, estimated = earlier.entered_at, True
                    break
                if (
                    not earlier.appeared
                    and earlier.to_category == _IN_PROGRESS
                    and earlier.from_category != _IN_PROGRESS
                ):
                    start = earlier.at
                    break
            done.append(
                Completion(
                    ticket=ticket,
                    done_at=move.at,
                    started_at=start,
                    backward_moves=sum(1 for m in cycle if m.backward),
                    start_estimated=estimated,
                    previous_done_at=previous,
                )
            )
            previous = move.at
            cycle = []
    done.sort(key=lambda c: c.done_at)
    return done


def lane_visits(all_moves: Sequence[Move]) -> list[tuple[str, datetime, float]]:
    """``(lane, left_at, seconds)`` for every lane visit whose entry *and* exit were seen.

    A visit is the span between moves that change the ticket's lane;
    moves between statuses of one lane are part of it.
    """
    by_ticket: dict[str, list[Move]] = {}
    for move in all_moves:
        by_ticket.setdefault(move.ticket, []).append(move)
    visits: list[tuple[str, datetime, float]] = []
    for history in by_ticket.values():
        entered: Move | None = None  # the move that began the current visit
        for move in history:
            if entered is not None and not move.appeared and move.to_lane == entered.to_lane:
                # A status change inside one lane (In Progress → In Dev)
                # continues the visit; it does not end one and start another.
                continue
            # A visit that began before ephor saw it has no entry time, and
            # one the ticket left the board during has no exit time; time
            # spent in a done status is not cycle time.
            if (
                entered is not None
                and not move.appeared
                and not entered.appeared
                and entered.to_lane
                and entered.to_category != _DONE
            ):
                visits.append((entered.to_lane, move.at, (move.at - entered.at).total_seconds()))
            entered = move
    return visits


@dataclass(frozen=True)
class Interval:
    """A span a human was being waited on, attributed to a ticket."""

    ticket: str
    start: datetime
    end: datetime
    kind: str  # WAITING_PERMISSION | WAITING_ANSWER | confirm

    @property
    def seconds(self) -> float:
        return max(0.0, (self.end - self.start).total_seconds())


def session_tickets(
    events: Iterable[eventlog.Event], work: Mapping[str, Iterable[str]] | None = None
) -> dict[str, str]:
    """session id -> ticket, from the log (its latest non-empty ticket) and the work records."""
    found: dict[str, str] = {}
    for ticket, sessions in (work or {}).items():
        for sid in sessions:
            found.setdefault(sid, ticket.upper())
    for event in events:
        if event.session_id and event.ticket:
            found[event.session_id] = event.ticket.upper()
    return found


def session_waits(
    events: Iterable[eventlog.Event], tickets: Mapping[str, str], now: datetime
) -> list[Interval]:
    """Every WAITING_* spell of a ticket-bound session, from the dashboard's status lines.

    A session first seen already waiting is known to have been waiting
    since at least that sighting (its ``A → B`` line names A). A spell still
    open is cut at ``now``. A spell that ended with the session (killed,
    closed, gone DEAD) is dropped: nobody answered it, so it measures how
    long a window was left open, not how long the work waited on you. Only
    what the dashboard saw continuously counts: a restart re-sights every
    session, and a spell open across it is dropped rather than guessed.
    """
    state: dict[str, tuple[str, datetime]] = {}
    spells: list[Interval] = []

    def close(sid: str, status: str, since: datetime, at: datetime) -> None:
        ticket = tickets.get(sid, "")
        if status in WAITING and ticket:
            spells.append(Interval(ticket=ticket, start=since, end=at, kind=status))

    for event in events:
        sid = event.session_id
        when = parse_time(event.at)
        if not sid or when is None:
            continue
        if event.kind is eventlog.EventKind.SESSION_STARTED:
            # A sighting of a session already being tracked is a dashboard
            # restart: whatever happened while it was closed is unseen. The
            # open spell is dropped, not stretched across the gap — an
            # answer given meanwhile must not read as hours of waiting.
            state[sid] = ("", when)
        elif event.kind is eventlog.EventKind.STATUS_CHANGED:
            match = _ARROW.match(event.detail)
            if match is None:
                continue
            before, after = match.group(1), match.group(2)
            status, since = state.get(sid, (before, when))
            if after.upper() != _DEAD:
                close(sid, status or before, since, when)
            state[sid] = (after, when)
        elif event.kind is eventlog.EventKind.SESSION_ENDED:
            state.pop(sid, None)
    for sid, (status, since) in state.items():
        close(sid, status, since, max(now, since))
    return spells


def confirm_waits(events: Iterable[eventlog.Event]) -> list[Interval]:
    """Each flow run's time awaiting confirmation, up to the approval or denial.

    An expiry is not a latency — nobody answered — so a run that expired
    while waiting contributes nothing. A run re-armed by ``ephor flows
    retry`` waits again, and that second wait counts too.
    """
    asked: dict[str, tuple[str, datetime]] = {}
    spans: list[Interval] = []
    for event in events:
        extra = event.extra or {}
        run_id = str(extra.get("run_id") or "")
        when = parse_time(event.at)
        if not run_id or when is None:
            continue
        if (
            event.kind is eventlog.EventKind.FLOW_CREATED
            and extra.get("state") == "awaiting_confirm"
        ) or event.kind is eventlog.EventKind.FLOW_REARMED:
            asked[run_id] = (event.ticket.upper(), when)
        elif event.kind in (eventlog.EventKind.FLOW_APPROVED, eventlog.EventKind.FLOW_CANCELLED):
            pending = asked.pop(run_id, None)
            if pending is not None:
                spans.append(
                    Interval(ticket=pending[0], start=pending[1], end=when, kind="confirm")
                )
        elif event.kind is eventlog.EventKind.FLOW_EXPIRED:
            asked.pop(run_id, None)
    return spans


@dataclass(frozen=True)
class PrOutcome:
    ticket: str
    number: int
    state: str  # MERGED | CLOSED
    at: datetime
    reason: str = ""  # for CLOSED: the recorded close reason, or UNRECORDED


def pr_outcomes(events: Sequence[eventlog.Event], tickets: Mapping[str, str]) -> list[PrOutcome]:
    """The latest terminal state of each PR, from the dashboard's and the tick's lines.

    Both writers may log the same merge, and the tick logs it again after
    a failed snapshot save; keyed on (ticket, number) the latest line wins,
    so a PR closed and later reopened and merged is one merge. A dashboard
    line with no ticket is dropped when a ticketed line has the same PR
    number and state. Close reasons come from ``close_reason`` lines: the latest naming
    the PR, else the latest naming the ticket.
    """
    latest: dict[tuple[str, int], PrOutcome] = {}
    reasons: dict[tuple[str, int], str] = {}
    for event in events:
        when = parse_time(event.at)
        if when is None:
            continue
        if event.kind is eventlog.EventKind.CLOSE_REASON and event.ticket:
            extra = event.extra or {}
            pr = extra.get("pr")
            number = pr if isinstance(pr, int) and not isinstance(pr, bool) else 0
            reasons[(event.ticket.upper(), number)] = str(extra.get("reason") or UNRECORDED)
            continue
        if event.kind is not eventlog.EventKind.PR_STATE_CHANGED:
            continue
        match = _PR_DETAIL.match(event.detail)
        if match is None:
            continue
        state = match.group(3).upper()
        if state not in ("MERGED", "CLOSED"):
            # Reopened: no longer an outcome.
            ticket = (event.ticket or tickets.get(event.session_id, "")).upper()
            latest.pop((ticket, int(match.group(1))), None)
            continue
        ticket = (event.ticket or tickets.get(event.session_id, "")).upper()
        number = int(match.group(1))
        latest[(ticket, number)] = PrOutcome(ticket=ticket, number=number, state=state, at=when)
    # A dashboard line whose session was never bound to a ticket keys on "";
    # the tick logs the same PR under its ticket. One PR, one outcome.
    for ticket, number in [k for k in latest if not k[0]]:
        bare = latest[(ticket, number)]
        if any(t and n == number and o.state == bare.state for (t, n), o in latest.items()):
            del latest[(ticket, number)]
    found: list[PrOutcome] = []
    for (ticket, number), outcome in latest.items():
        if outcome.state == "CLOSED":
            reason = reasons.get((ticket, number)) or reasons.get((ticket, 0)) or UNRECORDED
            outcome = PrOutcome(ticket, number, outcome.state, outcome.at, reason)
        found.append(outcome)
    found.sort(key=lambda o: o.at)
    return found


# A session's start (None when unknown) and its equivalent cost, in USD.
SessionCost = tuple[datetime | None, float]


def cycle_cost(done: Completion, sessions: Iterable[SessionCost]) -> float | None:
    """What the sessions started in ``done``'s cycle cost, or None for none known.

    The cycle runs from the ticket's previous Done (exclusive) to this one
    (inclusive). Not from its observed start: the agent is often launched
    before the ticket is moved into progress, and that is this cycle's work.
    """
    total: float | None = None
    for when, cost in sessions:
        if when is None or when > done.done_at:
            continue
        if done.previous_done_at is not None and when <= done.previous_done_at:
            continue
        total = (total or 0.0) + cost
    return total


def _left_the_board(
    all_moves: Sequence[Move],
    bucket: Callable[[datetime], Week | None],
    on_board: Collection[str] | None,
) -> tuple[set[str], int]:
    """Tickets that left the board before Done: (gone now, count that came back).

    Gone: moved in the window, last seen in a status outside done, and not
    on the board now (only when ``on_board`` is known). Came back: appeared
    in the window after having been seen outside done before.
    """
    last: dict[str, Move] = {}
    moved: set[str] = set()
    returned = 0
    for move in all_moves:
        before = last.get(move.ticket)
        in_window = bucket(move.at) is not None
        if in_window:
            moved.add(move.ticket)
            if move.appeared and before is not None and before.to_category != _DONE:
                returned += 1
        last[move.ticket] = move
    gone: set[str] = set()
    if on_board is not None:
        board = {key.upper() for key in on_board}
        gone = {
            ticket for ticket in moved if ticket not in board and last[ticket].to_category != _DONE
        }
    return gone, returned


# --- the report ------------------------------------------------------------------


@dataclass
class Week:
    """One ISO week's figures. Lists hold one value per ticket (or visit, or run)."""

    label: str
    start: date
    partial: bool = False
    done: list[str] = field(default_factory=list)
    lead_sec: list[float] = field(default_factory=list)
    no_start: int = 0
    estimated_start: int = 0
    human_wait_min: list[float] = field(default_factory=list)
    confirm_sec: list[float] = field(default_factory=list)
    merged: int = 0
    closed: int = 0
    # Closed for agent-output, or with no reason recorded (it may have been).
    closed_agent: int = 0
    backward_moves: int = 0
    rework_tickets: set[str] = field(default_factory=set)
    done_with_rework: int = 0
    cost_per_done: list[float] = field(default_factory=list)
    cost_unknown: int = 0
    findings: FindingStats = field(default_factory=FindingStats)

    @property
    def success_rate(self) -> float | None:
        total = self.merged + self.closed
        return self.merged / total if total else None

    @property
    def agent_success_rate(self) -> float | None:
        """merged ÷ (merged + closed for the agent's output, or for no recorded reason)."""
        total = self.merged + self.closed_agent
        return self.merged / total if total else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "week": self.label,
            "start": self.start.isoformat(),
            "partial": self.partial,
            "done": {"n": len(self.done), "tickets": sorted(self.done)},
            "lead_time_sec": {
                **spread(self.lead_sec),
                "no_observed_start": self.no_start,
                "estimated_start": self.estimated_start,
            },
            "human_wait_min_per_done": spread(self.human_wait_min),
            "confirm_latency_sec": spread(self.confirm_sec),
            "agent_success": {
                "merged": self.merged,
                "closed_unmerged": self.closed,
                "n": self.merged + self.closed,
                "rate": self.success_rate,
                "closed_agent_output_or_unrecorded": self.closed_agent,
                "agent_output_n": self.merged + self.closed_agent,
                "agent_output_rate": self.agent_success_rate,
            },
            "rework": {
                "backward_moves": self.backward_moves,
                "tickets": len(self.rework_tickets),
                "done_with_rework": self.done_with_rework,
                "done_n": len(self.done),
            },
            # Sessions started in each Done ticket's cycle (see compute).
            "equiv_cost_usd_per_done": {
                **spread(self.cost_per_done),
                "no_session_in_cycle": self.cost_unknown,
            },
            "review_findings": self.findings.to_dict(),
        }


@dataclass
class Report:
    weeks: list[Week]
    total: Week
    lanes: dict[str, list[float]]
    close_reasons: dict[str, int]
    reviewers: dict[str, FindingStats]
    labels: dict[str, FindingStats]
    notes: list[str]
    waits_capped: int = 0
    wait_cap_sec: float | None = None
    # Dispositions in the window with no finding line, per reviewer · model.
    unmatched: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "weeks": [w.to_dict() for w in self.weeks],
            "total": self.total.to_dict(),
            "cycle_time_sec_by_lane": {lane: spread(v) for lane, v in self.lanes.items()},
            "close_reasons": dict(self.close_reasons),
            "review_findings": {
                "by_reviewer": {k: v.to_dict() for k, v in self.reviewers.items()},
                "by_label": {k: v.to_dict() for k, v in self.labels.items()},
                "unmatched_dispositions": dict(self.unmatched),
            },
            "waits_capped": {"n": self.waits_capped, "cap_sec": self.wait_cap_sec},
            "notes": list(self.notes),
            "cost_note": "equivalent API cost at list price — not a bill",
        }


def compute(
    events: Sequence[eventlog.Event],
    *,
    now: datetime,
    weeks: int = 4,
    board: BoardSettings | None = None,
    work_sessions: Mapping[str, Iterable[str]] | None = None,
    session_costs: Mapping[str, Sequence[SessionCost]] | None = None,
    findings: Iterable[Finding] = (),
    wait_cap_sec: float | None = DEFAULT_WAIT_CAP_SEC,
    unmatched: Iterable[Unmatched] = (),
    on_board: Collection[str] | None = None,
) -> Report:
    """Fold the tape (and the cost and findings joined to it) into ``weeks`` ISO weeks.

    Pure: everything it reads is passed in, so ``ephor audit --weekly`` and
    the tests differ only in where the inputs came from.

    ``session_costs`` (ticket -> each session's start and equivalent cost)
    None means "not computed". A Done ticket is charged the sessions that
    started in *its cycle* — after the ticket's previous Done, up to this
    one — so a ticket reopened and finished again is not charged twice, and
    the work in flight on it now is not charged to the last Done. A cycle
    none of whose sessions are known is left out of the $ figures rather
    than counted as free.

    ``on_board`` is the tickets the flows snapshot holds now (None: not
    known); a ticket moved in the window whose last move was not into done
    and that is no longer on the board left before Done, and is noted.

    ``wait_cap_sec`` caps each session wait (not a confirm latency, which
    ``confirm_ttl`` already bounds); None or 0 leaves them uncapped.
    """
    weeks = max(1, weeks)
    starts = week_starts(now, weeks)
    table = [
        Week(label=week_of(datetime.combine(s, datetime.min.time()).astimezone()), start=s)
        for s in starts
    ]
    table[-1].partial = True
    by_label_ = {w.label: w for w in table}
    total = Week(label="total", start=starts[0])
    window_start = datetime.combine(starts[0], datetime.min.time()).astimezone()

    def bucket(moment: datetime) -> Week | None:
        if moment < window_start or moment > now:
            return None
        return by_label_.get(week_of(moment))

    all_moves = moves(events, board)
    tickets = session_tickets(events, work_sessions)
    waits: list[Interval] = []
    capped = 0
    for wait in session_waits(events, tickets, now):
        if wait_cap_sec and wait.seconds > wait_cap_sec:
            wait = replace(wait, end=wait.start + timedelta(seconds=wait_cap_sec))
            capped += wait.end >= window_start
        waits.append(wait)
    waits += confirm_waits(events)
    notes: list[str] = []

    for done in completions(all_moves):
        week = bucket(done.done_at)
        if week is None:
            continue
        # Waits in this cycle: from its observed start; when the start was
        # never seen, from the ticket's previous completion (or any time
        # before this one, for its first) — never a wait already counted.
        floor = done.floor
        waited = 0.0
        for wait in waits:
            if wait.ticket != done.ticket:
                continue
            start, end = max(wait.start, floor), min(wait.end, done.done_at)
            if end > start:
                waited += (end - start).total_seconds()
        for target in (week, total):
            target.done.append(done.ticket)
            target.human_wait_min.append(waited / 60.0)
            if done.started_at is not None:
                target.lead_sec.append((done.done_at - done.started_at).total_seconds())
                target.estimated_start += done.start_estimated
            else:
                target.no_start += 1
            if done.backward_moves:
                target.done_with_rework += 1
        if session_costs is not None:
            cost = cycle_cost(done, session_costs.get(done.ticket, ()))
            for target in (week, total):
                if cost is None:
                    target.cost_unknown += 1
                else:
                    target.cost_per_done.append(cost)

    for move in all_moves:
        week = bucket(move.at)
        if week is None or not move.backward:
            continue
        for target in (week, total):
            target.backward_moves += 1
            target.rework_tickets.add(move.ticket)

    for wait in waits:
        if wait.kind != "confirm":
            continue
        week = bucket(wait.end)
        if week is not None:
            week.confirm_sec.append(wait.seconds)
            total.confirm_sec.append(wait.seconds)

    close_reasons: dict[str, int] = {}
    for outcome in pr_outcomes(events, tickets):
        week = bucket(outcome.at)
        if week is None:
            continue
        for target in (week, total):
            if outcome.state == "MERGED":
                target.merged += 1
            else:
                target.closed += 1
                target.closed_agent += outcome.reason in (AGENT_OUTPUT, UNRECORDED)
        if outcome.state == "CLOSED":
            close_reasons[outcome.reason] = close_reasons.get(outcome.reason, 0) + 1

    lanes: dict[str, list[float]] = {}
    for lane, left_at, seconds in lane_visits(all_moves):
        if bucket(left_at) is not None:
            lanes.setdefault(lane, []).append(seconds)
    if board is not None:
        order = {c.name: i for i, c in enumerate(board.columns)}
        lanes = dict(sorted(lanes.items(), key=lambda kv: (order.get(kv[0], len(order)), kv[0])))

    in_window: list[Finding] = []
    per_week: dict[str, list[Finding]] = {}
    undated = 0
    for finding in findings:
        when = finding_time(finding)
        if when is None:
            undated += 1
            continue
        week = bucket(when)
        if week is None:
            continue
        in_window.append(finding)
        per_week.setdefault(week.label, []).append(finding)
    for week in table:
        week.findings = stats(per_week.get(week.label, []))
    total.findings = stats(in_window)
    orphans: dict[str, int] = {}
    for loose in unmatched:
        when = parse_time(loose.ts)
        if when is not None and bucket(when) is not None:
            orphans[loose.reviewer_model] = orphans.get(loose.reviewer_model, 0) + 1
    orphans = dict(sorted(orphans.items(), key=lambda kv: (-kv[1], kv[0])))

    if total.estimated_start:
        notes.append(
            f"{total.estimated_start} of {len(total.lead_sec)} lead time(s) start at Jira's "
            "status-category change date: the ticket was already in progress when it came "
            "onto the board"
        )
    if total.no_start:
        notes.append(
            f"{total.no_start} Done ticket(s) have no known start (already in progress when "
            "first seen, before ephor logged Jira's date for it, or never in progress): no "
            "lead time for them"
        )
    left, returned = _left_the_board(all_moves, bucket, on_board)
    if left:
        notes.append(
            f"{len(left)} ticket(s) moved in this window left the board before Done "
            f"({', '.join(sorted(left)[:5])}{'…' if len(left) > 5 else ''}): no completion "
            "is counted for them"
        )
    if returned:
        notes.append(
            f"{returned} ticket(s) left the board before Done and came back: their cycle "
            "restarts at the return"
        )
    oldest = min((t for t in (parse_time(e.at) for e in events) if t is not None), default=None)
    if oldest is not None and oldest > window_start:
        notes.append(
            f"the oldest event read is from {oldest.astimezone():%Y-%m-%d %H:%M}, after the "
            f"window starts ({window_start:%Y-%m-%d}): the log was rotated or started then, so "
            "the first weeks are incomplete"
        )
    if not all_moves:
        notes.append(
            "no ticket_transitioned lines: throughput, lead time and rework need the flows "
            "tick (board.toml + Jira) to have been running"
        )
    notes.append(
        "human wait counts WAITING_* time only while the dashboard was running (it is the "
        "one writer of session status lines), plus flow confirm latency; a wait that ended "
        "with its session (killed, closed, DEAD) is not counted"
    )
    if capped and wait_cap_sec:
        notes.append(
            f"{capped} session wait(s) longer than {wait_cap_sec / 3600:g}h were counted as "
            f"{wait_cap_sec / 3600:g}h (--wait-cap)"
        )
    if total.merged or total.closed:
        notes.append(
            "PR outcomes are seen only for tickets the flows tick looks PRs up for (on_pr "
            "rules) and for sessions while the dashboard runs; agent success is over those"
        )
    if session_costs is None:
        notes.append("cost not computed")
    else:
        undated_sessions = sum(
            1 for sessions in session_costs.values() for when, _ in sessions if when is None
        )
        if total.cost_unknown:
            notes.append(
                f"{total.cost_unknown} Done ticket(s) have no audited session in their cycle: "
                "left out of $ / Done"
            )
        if undated_sessions:
            notes.append(
                f"{undated_sessions} audited session(s) with no start time are in no cycle's $"
            )
    if undated:
        notes.append(f"{undated} review finding(s) with an unreadable ts were left out")
    if orphans:
        notes.append(
            f"{sum(orphans.values())} review disposition(s) have no finding line (human or bot "
            "comments the address skills logged): unmatched, in no rate"
        )
    if total.findings.findings and not total.findings.gated:
        notes.append(
            "no submitted/edited dispositions: nothing writes them yet, so 'submitted as-is' "
            "is empty"
        )
    return Report(
        weeks=table,
        total=total,
        lanes=lanes,
        close_reasons=dict(sorted(close_reasons.items(), key=lambda kv: (-kv[1], kv[0]))),
        reviewers=by_reviewer(in_window),
        labels=by_label(in_window),
        notes=notes,
        waits_capped=capped,
        wait_cap_sec=wait_cap_sec or None,
        unmatched=orphans,
    )
