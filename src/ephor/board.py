"""``board.toml``: which tickets make up the board, and what moving them should do.

The dashboard has always been keyed on sessions. The board adds the other
half of the picture — the tickets you own, laid out in the lanes of your Jira
workflow whether or not anything is running on them — and *flows*: small
rules of the form "when a ticket enters Peer Review, offer to start
``/review-pr`` on it".

This module is only the configuration. It reads ``config_dir()/board.toml``,
validates every part of it, and answers the pure questions the rest of the
board asks: which lane a status belongs in, which repo a ticket's flow runs
in, how a flow's command line is rendered. It talks to no network, starts
nothing and writes nothing; the flows tick (:mod:`ephor.flows`) does those
things with what this returns.

**Errors are collected, not raised.** A config file is edited by hand, and
one typo should produce a list the CLI and the TUI can show — not a
traceback, and not a board that silently drops the half it could not parse.
Two levels of "valid" fall out of that:

* the ``[board]`` table alone decides whether lanes can render, so a broken
  flow rule never hides your tickets;
* *any* error anywhere means nothing is dispatched. A flow rule that was
  half-understood is exactly the rule that launches an agent you did not ask
  for.

A third level sits below both: **warnings**. A warning is something that is
probably a mistake but cannot launch anything you did not ask for — a flow
watching a status that no column names, say, which is a typo as often as it
is a status the lanes simply do not draw. Warnings are shown (``ephor flows
check``, ``ephor doctor``) and never disable anything.

**Agent-launching flows are confirm-only.** ``mode = "auto"`` is accepted on
a ``command =`` flow and rejected on a ``start =`` flow. Your own skills move
tickets through Jira with your own token, so nothing ephor can see tells your
move from an agent's — and an automatic agent launch keyed on an agent's own
move is how one ticket becomes six sessions.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import string
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, TypeVar

from ephor import gitinfo
from ephor import tracker as tracker_module
from ephor.config import config_dir, ticket_projects
from ephor.launcher import valid_tmux_session
from ephor.mcp_oauth import McpSettings
from ephor.providers import PROVIDERS
from ephor.tracker import DEFAULT as DEFAULT_TRACKER
from ephor.tracker import NAMES as TRACKER_NAMES
from ephor.work_items import WorkItem

BOARD_FILE = "board.toml"

# The lane for a ticket whose status no column claims. Always drawn after the
# configured columns, so a newly-added workflow status is visible (in Other)
# the day it appears rather than vanishing until someone edits the config.
OTHER_LANE = "Other"
# The TUI's lane for sessions bound to no ticket at all. Not a Jira status
# lane, but it shares the fold/grouping namespace, so no column may take it.
UNTICKETED_LANE = "Unticketed"

DEFAULT_DONE_DAYS = 7
# How often the board is read from its tracker. Jira keeps the tick's own
# coalescing window (flows.tick.COALESCE_SEC); a Linear board goes through an
# MCP server, so it asks far less often. ``[board] refresh`` overrides either,
# but not below MIN_REFRESH_SEC: a tick closer than that is a polling loop.
LINEAR_REFRESH_SEC = 600.0
MIN_REFRESH_SEC = 30.0
# flows.tick.COALESCE_SEC, which board.py cannot import (tick imports board).
_DEFAULT_TICK_GAP_SEC = 45.0
DEFAULT_JQL = "assignee = currentUser() AND (statusCategory != Done OR updated >= -7d)"
DEFAULT_COLUMNS: tuple[str, ...] = ("To Do", "In Progress", "Done")

# Jira project keys: a letter, then letters/digits, two to ten characters —
# the same shape :mod:`ephor.launcher` accepts in a ticket key. A key that
# passes this needs no quoting inside JQL.
_PROJECT_RE = re.compile(r"^[A-Z][A-Z0-9]{1,9}$")
_FLOW_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)([smhd])")
_DURATION_UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}

# The only names a ``start =`` / ``command =`` template may interpolate.
# Each is "" when the event does not carry it (no PR on a status move).
TEMPLATE_FIELDS = frozenset(
    {"ticket", "title", "status", "from_status", "pr_url", "pr_number", "repo", "session_id"}
)

# The names a ``start_prompt`` (the opening prompt of a session started from
# a ticket row with ``N``) may interpolate.
# ``{context}`` is the board's one-line summary of the ticket — status, lane,
# time in status, flag, PR and CI — so the agent starts from what the board
# already knows. Each is "" when the board does not know it.
START_PROMPT_FIELDS = frozenset(
    {"ticket", "title", "status", "lane", "age", "pr_url", "pr_number", "ci", "context", "repo"}
)


class Trigger(StrEnum):
    """What a flow watches. Exactly one per flow."""

    ON_ENTER = "on_enter"  # ticket's status became X
    ON_EXIT = "on_exit"  # ticket's status stopped being X
    ON_PR = "on_pr"  # opened | merged
    ON_SESSION = "on_session"  # died | idle


PR_EVENTS = frozenset({"opened", "merged"})
SESSION_EVENTS = frozenset({"died", "idle"})


class Mode(StrEnum):
    CONFIRM = "confirm"  # a run waits in awaiting_confirm until approved
    AUTO = "auto"  # a run is claimed and dispatched on the tick that made it


class Assignee(StrEnum):
    ME = "me"  # only tickets assigned to the configured Jira user
    ANY = "any"


@dataclass(frozen=True)
class Column:
    """One lane: a display name and the status names it gathers (lowercased).

    ``wip`` is how many tickets the lane should hold at most, and
    ``warn_after`` / ``alert_after`` how long (seconds) a ticket may sit in
    it before its card is drawn as ageing, then as stuck. All three are for
    the eye only — nothing is blocked or fired on them — and None is "no
    limit".
    """

    name: str
    statuses: tuple[str, ...]
    wip: int | None = None
    warn_after: float | None = None
    alert_after: float | None = None
    # The opening prompt of a session started by hand on one of this lane's
    # tickets; "" falls back on [board] start_prompt.
    start_prompt: str = ""


@dataclass(frozen=True)
class BoardSettings:
    """The ``[board]`` table: which tickets, and in which lanes."""

    projects: tuple[str, ...] = ()
    jql: str = DEFAULT_JQL
    # Which ticket tracker the board reads (see ``ephor.tracker.NAMES``).
    tracker: str = DEFAULT_TRACKER
    # Linear boards: team names to look in (all when empty), and how many days
    # a finished ticket stays on the board. Jira boards use projects and jql.
    teams: tuple[str, ...] = ()
    done_days: int = DEFAULT_DONE_DAYS
    # Seconds between reads of the tracker; 0 means "the tracker's default".
    refresh: float = 0.0
    columns: tuple[Column, ...] = tuple(Column(n, (n.lower(),)) for n in DEFAULT_COLUMNS)
    # The opening prompt of a session started from a ticket row (``N``).
    # "" keeps the old behaviour: ``ephor start``'s fresh worktree and a bare
    # agent. A column's own start_prompt wins for its tickets. ``ephor
    # start`` never reads it: scripts call it and pass their own --prompt.
    start_prompt: str = ""

    def min_tick_gap(self, default: float) -> float:
        """Seconds that must pass between two reads of the tracker.

        ``[board] refresh`` when set; otherwise ten minutes for a Linear
        board and ``default`` (the tick's coalescing window) for Jira. An
        explicit refresh from the dashboard (``r``, ``--force``) ignores it.
        """
        if self.refresh:
            return self.refresh
        return LINEAR_REFRESH_SEC if self.tracker == "linear" else default

    def search_query(self) -> str:
        """The board's search, in the language of its tracker."""
        if self.tracker == "linear":
            from ephor.linear_tracker import encode_query

            return encode_query(self.teams, self.done_days)
        return self.search_jql()

    def search_jql(self) -> str:
        """The board's JQL, scoped to its projects.

        The project clause is ANDed on by ephor rather than left to the user's
        ``jql``, so a board can never accidentally become a search of the
        whole site.
        """
        scope = f"project in ({', '.join(self.projects)})"
        where, order = split_order_by(self.jql)
        # JQL forbids ORDER BY inside parentheses, and a query pasted from a
        # saved filter usually ends in one — so it is lifted out of the
        # wrapped clause and re-attached after the scope.
        query = f"{scope} AND ({where})" if where else scope
        return f"{query} ORDER BY {order}" if order else query

    @property
    def has_start_prompt(self) -> bool:
        """True when the board or any column sets a start_prompt."""
        return bool(self.start_prompt) or any(c.start_prompt for c in self.columns)

    def start_prompt_for(self, lane: str) -> str:
        """The start_prompt template for a ticket in ``lane``: the column's, else the board's."""
        for column in self.columns:
            if column.name == lane and column.start_prompt:
                return column.start_prompt
        return self.start_prompt

    def column_for(self, status: str, category: str = "") -> str:
        """The lane ``status`` belongs in — matched case-insensitively.

        A status no column names falls back on its Jira status *category*:
        ``done`` goes to the last column and ``new`` (to-do) to the first, so
        a team's extra "Won't Do" or "Backlog" lands where it reads right;
        anything else (or no category) goes to Other.
        """
        wanted = (status or "").strip().lower()
        if wanted:
            for column in self.columns:
                if wanted in column.statuses:
                    return column.name
        kind = (category or "").strip().lower()
        if self.columns and kind == "done":
            return self.columns[-1].name
        if self.columns and kind == "new":
            return self.columns[0].name
        return OTHER_LANE

    def has_status(self, status: str) -> bool:
        """True when some column names ``status`` (case-insensitively)."""
        wanted = (status or "").strip().lower()
        return any(wanted in column.statuses for column in self.columns)

    def lane_names(self) -> tuple[str, ...]:
        """Every lane in display order: the configured columns, then Other."""
        return (*(c.name for c in self.columns), OTHER_LANE)


@dataclass(frozen=True)
class FlowSettings:
    """The ``[flows]`` table: guard rails shared by every rule. Durations in seconds."""

    tmux_session: str = ""
    # Agent slots: how many sessions may be *working* before a new agent run
    # queues. A session idle past ``settle`` has finished and frees its slot.
    max_active_agents: int = 4
    max_runs_per_hour: int = 6  # agent (start=) launches only
    ticket_breaker: int = 3  # agent (start=) launches only
    # command= launches have a cap of their own: a notification script is
    # not an agent, and must neither use up nor be held by the agent budget.
    max_commands_per_hour: int = 60
    max_event_age: float = 30 * 60.0
    confirm_ttl: float = 24 * 3600.0
    # How long an approved agent run may wait in the queue for a free slot
    # (max_active_agents) before it expires. Longer than confirm_ttl: a
    # queued run is waiting its turn, not waiting on a guard to clear.
    queue_ttl: float = 3 * 24 * 3600.0
    pr_interval: float = 5 * 60.0
    settle: float = 10 * 60.0
    # Back-pressure from the human: with this many things waiting on you
    # (sessions at a permission prompt or a question, runs awaiting your
    # confirmation), agent runs are held rather than launched — more agents
    # would only lengthen the queue at the one station that cannot scale.
    # 0 turns the guard off.
    max_awaiting_human: int = 0
    # A Claude Code MCP profile (a --mcp-config file) for every start= flow
    # that does not name its own. "" launches agents with their usual servers.
    mcp_config: str = ""
    # Environment variables every agent launch unsets, on top of
    # launcher.DEFAULT_ENV_DROP (the Jira/Atlassian/ntfy tokens).
    env_drop: tuple[str, ...] = ()
    # Claude Code settings files (--settings) every start= flow launches
    # with, merged in order; a flow's own settings come after these.
    settings: tuple[str, ...] = ()
    # Add the sandbox profile (profiles.SANDBOX_PROFILE) in front of them.
    sandbox: bool = False


@dataclass(frozen=True)
class FlowRule:
    """One ``[[flow]]``: a trigger and the thing to run when it fires."""

    name: str
    trigger: Trigger
    value: str  # the status name, PR event or session event the trigger names
    start: str = ""
    command: str = ""
    assignee: Assignee = Assignee.ME
    provider: str = "claude"
    worktree: bool = False
    mode: Mode = Mode.CONFIRM
    # on_enter only: fire only when the ticket came from one of these
    # statuses (lowercased). Empty: from anywhere, including off the board.
    from_statuses: tuple[str, ...] = ()
    # An extra JQL condition the ticket must also meet when the rule fires,
    # checked with one search per tick that has candidates for it.
    jql: str = ""
    # Where the flow runs, instead of the ticket's worktree / [repos] entry.
    repo: str = ""
    # start= only: this flow's MCP profile, over [flows] mcp_config.
    mcp_config: str = ""
    # start= only: settings files merged after [flows] settings.
    settings: tuple[str, ...] = ()

    @property
    def launches_agent(self) -> bool:
        """True for a ``start =`` flow, which opens a coding-agent session."""
        return bool(self.start)

    @property
    def template(self) -> str:
        return self.start or self.command

    def matches_status(self, status: str) -> bool:
        """True when ``status`` is the one an on_enter/on_exit rule names."""
        return (status or "").strip().lower() == self.value.strip().lower()

    def matches_from(self, status: str) -> bool:
        """True when an on_enter rule's ``from =`` accepts ``status`` (always, when unset)."""
        if not self.from_statuses:
            return True
        return (status or "").strip().lower() in self.from_statuses

    @property
    def fingerprint(self) -> str:
        """Identity of *which tickets this rule fires on*, for adopt mode.

        A rule whose fingerprint the snapshot has not seen is new, and a new
        rule adopts the board as it stands rather than firing on every ticket
        already sitting in its status. The fingerprint covers the name and
        the matching half of the rule only — trigger, value, assignee — so
        editing what a rule *runs* does not re-adopt, while pointing it at a
        different status does.
        """
        parts: list[Any] = [
            self.name,
            str(self.trigger),
            self.value.strip().lower(),
            str(self.assignee),
        ]
        # Appended only when set, so a rule that uses neither keeps the
        # fingerprint it had before they existed and does not re-adopt.
        if self.from_statuses:
            parts.append(["from", *self.from_statuses])
        if self.jql:
            parts.append(["jql", self.jql])
        canonical = json.dumps(parts, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()[:16]

    def action_fingerprint(self, flows: FlowSettings) -> str:
        """Identity of *what this rule runs*: kind, template, provider, worktree, MCP profile.

        The other half of :attr:`fingerprint`. A run records it when it is
        created, and the tick refuses to launch a run whose rule now runs
        something else — an approval is for the flow that was shown, and an
        auto ``command =`` run must never come out the other side of an edit
        as an unconfirmed agent launch. ``flows`` supplies the defaults the
        rule launches with: the MCP profile is the effective one, so editing
        ``[flows] mcp_config`` expires the pending runs that inherit it — and
        so does editing the profile file itself, whose content hash is part
        of the fingerprint.
        """
        from ephor import profiles

        mcp_config = effective_mcp_config(self, flows)
        settings = effective_settings(self, flows)
        canonical = json.dumps(
            ["start" if self.launches_agent else "command", self.template, self.provider]
            + ([self.worktree] if self.launches_agent else [])
            + ([["repo", self.repo]] if self.repo else [])
            # Only when set, like repo: a rule that launches without one
            # keeps its old fingerprint, and its pending runs stay valid
            # across the upgrade.
            # With the file's contents: an approval is for the servers the
            # profile named when it was shown, not whatever it says later.
            + (
                [["mcp_config", mcp_config, profiles.content_hash(mcp_config)]]
                if mcp_config
                else []
            )
            # Each settings file with its contents, in merge order: a
            # sandbox loosened after approval must not launch.
            + (
                [["settings", *([p, profiles.content_hash(p)] for p in settings)]]
                if settings
                else []
            ),
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode()).hexdigest()[:16]

    def render(
        self,
        *,
        ticket: str,
        title: str = "",
        status: str = "",
        from_status: str = "",
        pr_url: str = "",
        pr_number: int | str = "",
        repo: str = "",
        session_id: str = "",
    ) -> str:
        """The rule's template with every :data:`TEMPLATE_FIELDS` placeholder filled in.

        A value the event does not carry renders as "" (``{pr_url}`` on a
        status move, a ``{pr_number}`` of 0).

        For a ``command =`` flow every value is shell-quoted: a ticket title
        is text anyone with edit rights on the ticket chose, and it must
        arrive in the command as one argument, never as shell syntax. That
        is only sound because validation has already made sure every
        placeholder stands alone as an unquoted shell word (see
        :func:`_command_placeholder_problems`); an author who wants the
        value inside a larger string uses the environment instead — the
        runner exports ``EPHOR_FLOW_TITLE`` and ``EPHOR_FLOW_STATUS`` beside
        ``EPHOR_FLOW_PAYLOAD``, so ``"$EPHOR_FLOW_TITLE"`` is always safe.
        A ``start =`` prompt is quoted as a whole by the launcher instead,
        and validation makes it begin with literal text, so ticket text can
        never be read as a command-line option; each value is flattened to
        one line without control characters and capped
        (:func:`_prompt_value`), as ``[board] start_prompt`` values are.
        """
        values = {
            "ticket": ticket,
            "title": title,
            "status": status,
            "from_status": from_status,
            "pr_url": pr_url,
            "pr_number": str(pr_number) if pr_number else "",
            "repo": repo,
            "session_id": session_id,
        }
        if self.command:
            values = {k: shlex.quote(v) for k, v in values.items()}
        else:
            # An agent prompt: the same treatment as [board] start_prompt —
            # one line, no control characters, capped — so a ticket title
            # cannot open an instruction of its own on a fresh line.
            values = {k: _prompt_value(v) for k, v in values.items()}
        return self.template.format_map(values)


@dataclass(frozen=True)
class BoardConfig:
    """Everything ``board.toml`` says, plus everything wrong with it."""

    path: Path
    board: BoardSettings = field(default_factory=BoardSettings)
    repos: Mapping[str, str] = field(default_factory=dict)
    flows: FlowSettings = field(default_factory=FlowSettings)
    rules: tuple[FlowRule, ...] = ()
    # The MCP server a non-Jira tracker is read through (``[mcp]``).
    mcp: McpSettings = field(default_factory=McpSettings)
    # Problems in [board] (lanes cannot render) and everywhere else (nothing
    # dispatches). Human-readable, one per problem, each naming where it is.
    board_errors: tuple[str, ...] = ()
    flow_errors: tuple[str, ...] = ()
    # Probably-mistakes that disable nothing (see the module docstring).
    warnings: tuple[str, ...] = ()

    @property
    def errors(self) -> tuple[str, ...]:
        return (*self.board_errors, *self.flow_errors)

    @property
    def lanes_ok(self) -> bool:
        """True when the board can be drawn — ``[board]`` itself is sound."""
        return not self.board_errors

    @property
    def dispatch_ok(self) -> bool:
        """True when flows may run — the whole file is sound."""
        return not self.errors

    def rule(self, name: str) -> FlowRule | None:
        return next((r for r in self.rules if r.name == name), None)

    def resolve_repo(self, ticket: str, work: WorkItem | None = None) -> tuple[Path | None, str]:
        """Where a flow for ``ticket`` runs. Returns (path, how it was chosen).

        The ticket's own worktree wins — it is where its commits already are.
        Next is the ``[repos]`` entry for the ticket's project. A path that
        no longer exists is skipped rather than handed to tmux, which would
        open the window in ``$HOME`` and run the flow in the wrong tree. With
        neither, the answer is None and the reason is ``"no repo"``: a flow
        has nowhere sensible to run, and guessing is how an agent ends up
        editing an unrelated checkout.
        """
        project = (ticket or "").partition("-")[0].upper()
        configured = self.repos.get(project)
        if work is not None and work.worktree:
            path = Path(work.worktree).expanduser()
            # Only a linked worktree is the ticket's own. A session that ran
            # in the repo root (a worktree = false flow, a hand-started
            # agent) gets its checkout written on the work record too, and
            # trusting that would send a worktree = true flow straight into
            # the main checkout.
            if (
                path.is_dir()
                and gitinfo.is_linked_worktree(path)
                and not _same_dir(path, configured)
            ):
                return path, "worktree"
        if configured:
            path = Path(configured).expanduser()
            if path.is_dir():
                return path, f"repos.{project}"
            return None, f"no repo: repos.{project} = {configured} does not exist"
        return None, "no repo"

    def repo_for_rule(
        self, rule: FlowRule, ticket: str, work: WorkItem | None = None
    ) -> tuple[Path | None, str]:
        """Where ``rule``'s flow for ``ticket`` runs: its own ``repo =``, else :meth:`resolve_repo`.

        A rule's ``repo`` that no longer exists is "no repo", never a quiet
        fall back to the ticket's checkout — the author said where it runs.
        """
        if not rule.repo:
            return self.resolve_repo(ticket, work)
        path = Path(rule.repo).expanduser()
        if path.is_dir():
            return path, "rule"
        return None, f"no repo: flow {rule.name} repo = {rule.repo} does not exist"


def _same_dir(path: Path, configured: str | None) -> bool:
    if not configured:
        return False
    try:
        return path.resolve() == Path(configured).expanduser().resolve()
    except (OSError, RuntimeError):
        return False


_ORDER_BY_RE = re.compile(r"(?is)^(.*?)\s*\border\s+by\b(.*)$")


def split_order_by(jql: str) -> tuple[str, str | None]:
    """``jql`` split into (filter, ORDER BY field list).

    The second half is None when there is no ORDER BY at all, and "" when
    there is one with nothing after it — which Jira rejects, so the
    validator reports it.
    """
    text = (jql or "").strip()
    match = _ORDER_BY_RE.match(text)
    if match is None:
        return text, None
    return match.group(1).strip(), match.group(2).strip()


def board_path() -> Path:
    """Where ``board.toml`` lives (``~/.config/ephor/board.toml``)."""
    return config_dir() / BOARD_FILE


def parse_duration(raw: object) -> float | None:
    """Seconds in ``raw`` — ``"90s"``, ``"30m"``, ``"1h30m"``, ``"2d"`` or a number.

    None for anything else, including zero and negatives: every duration in
    the config is a window or an interval, and a zero-length one is a typo.
    """
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int | float):
        return float(raw) if raw > 0 else None
    if not isinstance(raw, str):
        return None
    text = raw.strip().lower().replace(" ", "")
    if not text:
        return None
    total = 0.0
    pos = 0
    for match in _DURATION_PART.finditer(text):
        if match.start() != pos:
            return None
        total += float(match.group(1)) * _DURATION_UNITS[match.group(2)]
        pos = match.end()
    if pos != len(text) or total <= 0:
        return None
    return total


def load(path: Path | None = None) -> BoardConfig | None:
    """Read and validate ``board.toml``. None when there is no file at all.

    No file means the board is switched off — the normal state for anyone
    who has not opted in — and is not an error. A file that exists but does
    not parse is a config whose every part is in error.
    """
    config = _load(path)
    if path is None:
        tracker_module.configure(config)
    return config


def _load(path: Path | None) -> BoardConfig | None:
    target = path or board_path()
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return BoardConfig(path=target, board_errors=(f"{target}: unreadable ({exc})",))
    try:
        data = tomllib.loads(raw.decode())
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        return BoardConfig(path=target, board_errors=(f"{target}: not valid TOML ({exc})",))
    return parse(data, path=target)


def parse(data: Mapping[str, Any], *, path: Path | None = None) -> BoardConfig:
    """Validate an already-decoded ``board.toml`` document."""
    board_errors: list[str] = []
    flow_errors: list[str] = []

    for key in data:
        if key not in {"board", "repos", "flows", "flow", "mcp"}:
            flow_errors.append(f"unknown top-level key {key!r}")

    board = _parse_board(data.get("board", {}), board_errors)
    repos = _parse_repos(data.get("repos", {}), flow_errors)
    flows = _parse_flow_settings(data.get("flows", {}), flow_errors)
    rules = _parse_rules(data.get("flow", []), flow_errors)
    mcp = _parse_mcp(data.get("mcp", {}), board_errors if board.tracker != "jira" else flow_errors)
    if board.tracker != "jira":
        if not mcp.configured:
            board_errors.append(
                f"[board] tracker = {board.tracker!r} needs [mcp] url (an https:// URL)"
            )
        flow_errors.extend(
            f"[[flow]] {rule.name}: jql conditions are Jira-only (tracker = {board.tracker!r})"
            for rule in rules
            if rule.jql
        )
    warnings = status_warnings(board, rules) if not board_errors else []
    warnings.extend(mcp_warnings(flows, rules))
    warnings.extend(settings_warnings(flows, rules))
    gap = board.min_tick_gap(_DEFAULT_TICK_GAP_SEC)
    if gap >= flows.max_event_age:
        warnings.append(
            f"[board] the board is read every {gap:g}s but [flows] max_event_age is "
            f"{flows.max_event_age:g}s: every tick would count as 'after a gap' "
            "and wait for confirmation"
        )

    return BoardConfig(
        path=path or board_path(),
        board=board,
        repos=repos,
        flows=flows,
        rules=rules,
        mcp=mcp,
        board_errors=tuple(board_errors),
        flow_errors=tuple(flow_errors),
        warnings=tuple(warnings),
    )


def status_warnings(
    board: BoardSettings, rules: tuple[FlowRule, ...], seen: frozenset[str] | None = None
) -> list[str]:
    """Status names the rules mention that no column names — and, with ``seen``, none seen.

    A status in no column still works (its tickets sit in Other), so this is
    a warning, not an error: it is a typo as often as it is a status the
    lanes simply do not draw. ``seen`` (lowercased status names from the
    last snapshot) adds the stronger check ``ephor flows check`` can make:
    a status no ticket on the board is in may not exist on this site.
    """
    found: list[str] = []
    for rule in rules:
        if rule.trigger not in (Trigger.ON_ENTER, Trigger.ON_EXIT):
            continue
        names = [(str(rule.trigger), rule.value), *(("from", s) for s in rule.from_statuses)]
        for key, name in names:
            low = name.strip().lower()
            if not board.has_status(low):
                found.append(
                    f"[[flow]] {rule.name}: {key} = {name!r} is not in any [board] column "
                    "(its tickets sit in Other — check the spelling)"
                )
            elif seen is not None and low not in seen:
                found.append(
                    f"[[flow]] {rule.name}: {key} = {name!r} — no ticket on the board is in "
                    "that status right now (fine if none is; check the spelling if one should be)"
                )
    return found


def _parse_board(raw: object, errors: list[str]) -> BoardSettings:
    if not isinstance(raw, dict):
        errors.append("[board] must be a table")
        return BoardSettings()
    for key in raw:
        if key not in {
            "projects",
            "jql",
            "columns",
            "start_prompt",
            "tracker",
            "teams",
            "done_days",
            "refresh",
        }:
            errors.append(f"[board]: unknown key {key!r}")

    tracker_name = raw.get("tracker", DEFAULT_TRACKER)
    if tracker_name not in TRACKER_NAMES:
        errors.append(
            f"[board] tracker must be one of {', '.join(TRACKER_NAMES)}, got {tracker_name!r}"
        )
        tracker_name = DEFAULT_TRACKER

    if tracker_name != "jira":
        return _parse_board_other(raw, tracker_name, errors)

    for key in ("teams", "done_days"):
        if key in raw:
            errors.append(f'[board] {key} is for Linear boards (tracker = "linear")')

    projects: tuple[str, ...]
    if "projects" in raw:
        value = raw["projects"]
        if not isinstance(value, list) or not all(isinstance(p, str) for p in value):
            errors.append("[board] projects must be a list of project keys")
            projects = ()
        else:
            projects = tuple(dict.fromkeys(p.strip().upper() for p in value if p.strip()))
    else:
        projects = tuple(sorted(ticket_projects()))
    for project in projects:
        if not _PROJECT_RE.match(project):
            errors.append(f"[board] projects: {project!r} is not a Jira project key")
    if not projects:
        errors.append(
            "[board] projects is empty and $EPHOR_TICKET_PROJECTS is unset — "
            "the board needs at least one project to scope its search"
        )

    jql = raw.get("jql", DEFAULT_JQL)
    if not isinstance(jql, str):
        errors.append("[board] jql must be a string")
        jql = DEFAULT_JQL
    elif split_order_by(jql)[1] == "":
        errors.append("[board] jql: ORDER BY has no field list")

    columns = _parse_columns(raw.get("columns", list(DEFAULT_COLUMNS)), errors)
    start_prompt = _parse_start_prompt(raw, "[board]", errors)
    return BoardSettings(
        projects=projects,
        jql=jql,
        tracker=tracker_name,
        columns=columns,
        start_prompt=start_prompt,
        refresh=_parse_refresh(raw, errors),
    )


def _parse_board_other(
    raw: Mapping[str, Any], tracker_name: str, errors: list[str]
) -> BoardSettings:
    """``[board]`` for a tracker that is not Jira: teams instead of projects, no JQL."""
    for key in ("projects", "jql"):
        if key in raw:
            errors.append(f"[board] {key} is Jira-only (tracker = {tracker_name!r}); use teams")
    teams_raw = raw.get("teams", [])
    if not isinstance(teams_raw, list) or not all(isinstance(t, str) for t in teams_raw):
        errors.append("[board] teams must be a list of team names")
        teams: tuple[str, ...] = ()
    else:
        teams = tuple(dict.fromkeys(t.strip() for t in teams_raw if t.strip()))
    days = raw.get("done_days", DEFAULT_DONE_DAYS)
    if isinstance(days, bool) or not isinstance(days, int) or days < 0:
        errors.append("[board] done_days must be a whole number of days, 0 or more")
        days = DEFAULT_DONE_DAYS
    columns = _parse_columns(raw.get("columns", list(DEFAULT_COLUMNS)), errors)
    start_prompt = _parse_start_prompt(raw, "[board]", errors)
    return BoardSettings(
        tracker=tracker_name,
        teams=teams,
        done_days=days,
        columns=columns,
        start_prompt=start_prompt,
        refresh=_parse_refresh(raw, errors),
    )


def _parse_mcp(raw: object, errors: list[str]) -> McpSettings:
    """``[mcp]``: the server a non-Jira tracker is read through."""
    if not isinstance(raw, dict):
        errors.append("[mcp] must be a table")
        return McpSettings()
    known = {"url", "tool_prefix", "client_name", "client_id", "redirect_port", "scopes"}
    for key in raw:
        if key not in known:
            errors.append(f"[mcp]: unknown key {key!r}")
    values: dict[str, Any] = {}
    for key in ("url", "tool_prefix", "client_name", "client_id"):
        if key in raw:
            if isinstance(raw[key], str):
                values[key] = raw[key].strip()
            else:
                errors.append(f"[mcp] {key} must be a string")
    url = values.get("url", "")
    if url and not url.lower().startswith("https://"):
        errors.append("[mcp] url must be an https:// URL")
        values["url"] = ""
    if "redirect_port" in raw:
        port = raw["redirect_port"]
        if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
            errors.append("[mcp] redirect_port must be a port number from 1024 to 65535")
        else:
            values["redirect_port"] = port
    if "scopes" in raw:
        scopes = raw["scopes"]
        if isinstance(scopes, list) and all(isinstance(x, str) and x for x in scopes):
            values["scopes"] = tuple(scopes)
        else:
            errors.append("[mcp] scopes must be a list of strings")
    return McpSettings(**values)


def _parse_refresh(raw: Mapping[str, Any], errors: list[str]) -> float:
    """``[board] refresh`` ("10m", "90s", a number of seconds) as seconds; 0 when absent or bad."""
    if "refresh" not in raw:
        return 0.0
    seconds = parse_duration(raw["refresh"])
    if seconds is None:
        errors.append('[board] refresh must be a duration such as "10m", "90s" or "1h"')
        return 0.0
    if seconds < MIN_REFRESH_SEC:
        errors.append(
            f"[board] refresh must be at least {MIN_REFRESH_SEC:g}s (it is how often the tracker is asked)"
        )
        return 0.0
    return seconds


def _parse_start_prompt(entry: Mapping[str, Any], where: str, errors: list[str]) -> str:
    """``start_prompt`` from a [board] table or a column, validated; "" when absent or bad."""
    value = entry.get("start_prompt", "")
    if not isinstance(value, str):
        errors.append(f"{where}: start_prompt must be a string")
        return ""
    value = value.strip()
    problem = _template_problem(value, START_PROMPT_FIELDS)
    if problem:
        errors.append(f"{where}: start_prompt: {problem}")
        return ""
    if value and _starts_with_placeholder_or_dash(value):
        errors.append(
            f"{where}: start_prompt must begin with literal text "
            "(e.g. /next-step {ticket}), not a placeholder or '-'"
        )
        return ""
    return value


# C0/C1 controls, DEL and Unicode line/paragraph separators.
_PROMPT_UNSAFE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
START_PROMPT_VALUE_MAX = 300


def _prompt_value(raw: object) -> str:
    """One placeholder value made safe to splice into an agent prompt.

    Values come from Jira and GitHub, which anyone with edit rights on a
    ticket or PR controls. Each one is flattened to a single line (so a title
    cannot open a fake instruction on a line of its own), stripped of
    terminal escape sequences, and capped in length.
    """
    text = " ".join(_PROMPT_UNSAFE.sub(" ", str(raw or "")).split())
    if len(text) > START_PROMPT_VALUE_MAX:
        text = text[: START_PROMPT_VALUE_MAX - 1].rstrip() + "…"
    return text


def render_start_prompt(template: str, values: Mapping[str, str]) -> str:
    """``template`` with every :data:`START_PROMPT_FIELDS` placeholder filled ("" when unknown).

    The result is one argument to the agent CLI (the launcher quotes it), and
    validation made it begin with literal text, so ticket text cannot arrive
    as an option. Each value is one line with no control characters
    (:func:`_prompt_value`).
    """
    filled = {name: _prompt_value(values.get(name, "")) for name in START_PROMPT_FIELDS}
    return template.format_map(filled).strip()


def _parse_columns(raw: object, errors: list[str]) -> tuple[Column, ...]:
    if not isinstance(raw, list) or not raw:
        errors.append("[board] columns must be a non-empty list")
        return BoardSettings().columns
    columns: list[Column] = []
    names: set[str] = set()
    claimed: dict[str, str] = {}
    for index, entry in enumerate(raw):
        where = f"[board] columns[{index}]"
        limits: dict[str, Any] = {}
        if isinstance(entry, str):
            name, statuses = entry.strip(), [entry]
        elif isinstance(entry, dict):
            extra = set(entry) - {"name", "statuses", "start_prompt", *_COLUMN_LIMITS}
            if extra:
                errors.append(f"{where}: unknown key(s) {', '.join(sorted(extra))}")
            name = str(entry.get("name") or "").strip()
            raw_statuses = entry.get("statuses", [name])
            if not isinstance(raw_statuses, list) or not all(
                isinstance(s, str) for s in raw_statuses
            ):
                errors.append(f"{where}: statuses must be a list of status names")
                continue
            statuses = raw_statuses
            limits = _parse_column_limits(entry, where, errors)
            if "start_prompt" in entry:
                limits["start_prompt"] = _parse_start_prompt(entry, where, errors)
        else:
            errors.append(f"{where}: must be a status name or {{ name, statuses }}")
            continue
        if not name:
            errors.append(f"{where}: column has no name")
            continue
        if name.lower() == OTHER_LANE.lower():
            errors.append(f"{where}: {OTHER_LANE!r} is reserved for unmatched statuses")
            continue
        if name.lower() == UNTICKETED_LANE.lower():
            errors.append(f"{where}: {UNTICKETED_LANE!r} is reserved for sessions with no ticket")
            continue
        if name.lower() in names:
            errors.append(f"{where}: duplicate column {name!r}")
            continue
        names.add(name.lower())
        normalized = tuple(dict.fromkeys(s.strip().lower() for s in statuses if s.strip()))
        if not normalized:
            errors.append(f"{where}: column {name!r} matches no statuses")
            continue
        for status in normalized:
            owner = claimed.get(status)
            if owner is not None:
                errors.append(f"{where}: status {status!r} is already in column {owner!r}")
            else:
                claimed[status] = name
        columns.append(Column(name=name, statuses=normalized, **limits))
    return tuple(columns) or BoardSettings().columns


_COLUMN_LIMITS = ("wip", "warn_after", "alert_after")


def _parse_column_limits(entry: Mapping[str, Any], where: str, errors: list[str]) -> dict[str, Any]:
    """A column's ``wip``, ``warn_after`` and ``alert_after``, as Column keyword arguments."""
    limits: dict[str, Any] = {}
    if "wip" in entry:
        wip = entry["wip"]
        if isinstance(wip, bool) or not isinstance(wip, int) or wip < 1:
            errors.append(f"{where}: wip must be a whole number of at least 1")
        else:
            limits["wip"] = wip
    for key in ("warn_after", "alert_after"):
        if key not in entry:
            continue
        seconds = parse_duration(entry[key])
        if seconds is None:
            errors.append(f'{where}: {key} = {entry[key]!r} is not a duration (e.g. "36h", "3d")')
        else:
            limits[key] = seconds
    warn, alert = limits.get("warn_after"), limits.get("alert_after")
    if warn is not None and alert is not None and alert < warn:
        errors.append(f"{where}: alert_after must not be shorter than warn_after")
    return limits


def _parse_repos(raw: object, errors: list[str]) -> dict[str, str]:
    if not isinstance(raw, dict):
        errors.append("[repos] must be a table of PROJECT = path")
        return {}
    repos: dict[str, str] = {}
    for key, value in raw.items():
        project = str(key).strip().upper()
        if not _PROJECT_RE.match(project):
            errors.append(f"[repos]: {key!r} is not a Jira project key")
            continue
        if not isinstance(value, str) or not value.strip():
            errors.append(f"[repos] {project}: must be a path")
            continue
        # A relative path would resolve against whichever process runs the
        # tick — the dashboard, `flows watch`, a systemd timer — each with
        # its own cwd, so one board.toml could send a flow to different
        # checkouts, or none.
        if not Path(value.strip()).expanduser().is_absolute():
            errors.append(f"[repos] {project}: must be an absolute path (or start with ~)")
            continue
        repos[project] = value.strip()
    return repos


_FLOW_INT_FIELDS = (
    "max_active_agents",
    "max_runs_per_hour",
    "ticket_breaker",
    "max_commands_per_hour",
)
_FLOW_DURATION_FIELDS = ("max_event_age", "confirm_ttl", "queue_ttl", "pr_interval", "settle")


def _parse_flow_settings(raw: object, errors: list[str]) -> FlowSettings:
    if not isinstance(raw, dict):
        errors.append("[flows] must be a table (flow rules are [[flow]], singular)")
        return FlowSettings()
    known = {
        "tmux_session",
        "mcp_config",
        "env_drop",
        "settings",
        "sandbox",
        "max_awaiting_human",
        *_FLOW_INT_FIELDS,
        *_FLOW_DURATION_FIELDS,
    }
    for key in raw:
        if key not in known:
            errors.append(f"[flows]: unknown key {key!r}")
    defaults = FlowSettings()
    values: dict[str, Any] = {}

    session = raw.get("tmux_session", "")
    if not isinstance(session, str):
        errors.append("[flows] tmux_session must be a string")
    elif session.strip() and not valid_tmux_session(session.strip()):
        errors.append(f"[flows] tmux_session {session!r} is not a usable tmux session name")
    else:
        values["tmux_session"] = session.strip()

    if "mcp_config" in raw:
        mcp = _mcp_config_value(raw["mcp_config"], "[flows]", errors)
        if mcp is not None:
            values["mcp_config"] = mcp

    if "env_drop" in raw:
        names = raw["env_drop"]
        if not isinstance(names, list) or not all(
            isinstance(n, str) and _ENV_NAME_RE.fullmatch(n) for n in names
        ):
            errors.append("[flows] env_drop must be a list of environment variable names")
        else:
            values["env_drop"] = tuple(names)

    if "settings" in raw:
        settings = _settings_value(raw["settings"], "[flows]", errors)
        if settings is not None:
            values["settings"] = settings

    if "sandbox" in raw:
        if not isinstance(raw["sandbox"], bool):
            errors.append("[flows] sandbox must be true or false")
        else:
            values["sandbox"] = raw["sandbox"]

    if "max_awaiting_human" in raw:
        limit = raw["max_awaiting_human"]
        # Unlike the caps, 0 is meaningful here: it is "off", the default.
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            errors.append("[flows] max_awaiting_human must be a whole number (0 turns it off)")
        else:
            values["max_awaiting_human"] = limit

    for name in _FLOW_INT_FIELDS:
        if name not in raw:
            continue
        value = raw[name]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            errors.append(f"[flows] {name} must be a whole number of at least 1")
        else:
            values[name] = value

    for name in _FLOW_DURATION_FIELDS:
        if name not in raw:
            continue
        seconds = parse_duration(raw[name])
        if seconds is None:
            errors.append(
                f'[flows] {name} = {raw[name]!r} is not a duration (e.g. "90s", "30m", "24h")'
            )
        else:
            values[name] = seconds

    return replace(defaults, **values)


def _mcp_config_value(raw: object, where: str, errors: list[str]) -> str | None:
    """A ``mcp_config`` path as written (``~`` kept), or None after recording the error.

    Absolute (or ``~``) for the reason ``[repos]`` paths are: each ticker has
    its own working directory. Whether the file exists is ``ephor flows
    check``'s question, not the parser's — a profile created after the board
    must not make the board invalid in between.
    """
    if not isinstance(raw, str) or not raw.strip():
        errors.append(f"{where} mcp_config must be a path to a Claude Code MCP config file")
        return None
    value = raw.strip()
    if not Path(value).expanduser().is_absolute():
        errors.append(f"{where} mcp_config must be an absolute path (or start with ~)")
        return None
    return value


def _settings_value(raw: object, where: str, errors: list[str]) -> tuple[str, ...] | None:
    """``settings`` as a tuple of paths (``~`` kept), or None after recording the error.

    One path or a list of them, each absolute or ``~``, like ``mcp_config``.
    Whether they exist is ``ephor flows check``'s question.
    """
    items = [raw] if isinstance(raw, str) else raw
    if not isinstance(items, list) or not all(isinstance(i, str) and i.strip() for i in items):
        errors.append(f"{where} settings must be a path or a list of paths to settings JSON files")
        return None
    paths = tuple(i.strip() for i in items)
    if any(not Path(p).expanduser().is_absolute() for p in paths):
        errors.append(f"{where} settings must be absolute paths (or start with ~)")
        return None
    return paths


def mcp_warnings(flows: FlowSettings, rules: tuple[FlowRule, ...]) -> list[str]:
    """``mcp_config`` that a flow's provider will ignore (it is Claude Code's flag only)."""
    from ephor.launcher import supports_mcp_config

    found: list[str] = []
    for rule in rules:
        if not rule.launches_agent or supports_mcp_config(rule.provider):
            continue
        if rule.mcp_config:
            found.append(
                f"[[flow]] {rule.name}: mcp_config is ignored for provider {rule.provider!r} "
                "(only claude takes an MCP profile)"
            )
        elif flows.mcp_config:
            found.append(
                f"[[flow]] {rule.name}: [flows] mcp_config is ignored for provider "
                f"{rule.provider!r} (only claude takes an MCP profile)"
            )
    return found


def settings_warnings(flows: FlowSettings, rules: tuple[FlowRule, ...]) -> list[str]:
    """Settings files that a flow's provider will ignore (``--settings`` is Claude Code's)."""
    from ephor.launcher import supports_settings

    return [
        f"[[flow]] {rule.name}: settings (and [flows] sandbox) are ignored for provider "
        f"{rule.provider!r} (only claude takes --settings)"
        for rule in rules
        if rule.launches_agent
        and not supports_settings(rule.provider)
        and effective_settings(rule, flows)
    ]


def effective_settings(rule: FlowRule, flows: FlowSettings) -> tuple[str, ...]:
    """The settings files ``rule`` launches with, in merge order (later wins).

    The sandbox profile when ``[flows] sandbox`` is on, then ``[flows]
    settings``, then the flow's own. Nothing for a ``command =`` flow.
    """
    if not rule.launches_agent:
        return ()
    from ephor.profiles import SANDBOX_PROFILE

    ordered = ([SANDBOX_PROFILE] if flows.sandbox else []) + [*flows.settings, *rule.settings]
    return tuple(dict.fromkeys(ordered))


def effective_mcp_config(rule: FlowRule, flows: FlowSettings) -> str:
    """The MCP profile ``rule`` launches with: its own, else ``[flows]``'s, else ""."""
    if not rule.launches_agent:
        return ""
    return rule.mcp_config or flows.mcp_config


_E = TypeVar("_E", bound=StrEnum)

_RULE_KEYS = frozenset(
    {
        "name",
        "start",
        "command",
        "assignee",
        "provider",
        "worktree",
        "mode",
        "from",
        "jql",
        "repo",
        "mcp_config",
        "settings",
        *map(str, Trigger),
    }
)


def _parse_rules(raw: object, errors: list[str]) -> tuple[FlowRule, ...]:
    if isinstance(raw, dict):
        # `[flow]` instead of `[[flow]]` — one rule written as a table.
        raw = [raw]
    if not isinstance(raw, list):
        errors.append("flow rules must be [[flow]] tables")
        return ()
    rules: list[FlowRule] = []
    names: set[str] = set()
    for index, entry in enumerate(raw):
        rule = _parse_rule(index, entry, errors)
        if rule is None:
            continue
        if rule.name in names:
            errors.append(f"[[flow]] {rule.name}: duplicate flow name")
            continue
        names.add(rule.name)
        rules.append(rule)
    return tuple(rules)


def _parse_rule(index: int, entry: object, errors: list[str]) -> FlowRule | None:
    if not isinstance(entry, dict):
        errors.append(f"[[flow]] #{index + 1}: must be a table")
        return None
    name = entry.get("name")
    where = f"[[flow]] {name}" if isinstance(name, str) and name else f"[[flow]] #{index + 1}"
    count = len(errors)

    for key in entry:
        if key not in _RULE_KEYS:
            errors.append(f"{where}: unknown key {key!r}")

    if not isinstance(name, str) or not _FLOW_NAME_RE.match(name):
        errors.append(f"{where}: name must be lowercase letters, digits and hyphens")

    triggers = [t for t in Trigger if str(t) in entry]
    trigger: Trigger | None = None
    value = ""
    if len(triggers) != 1:
        errors.append(f"{where}: needs exactly one of on_enter, on_exit, on_pr, on_session")
    else:
        trigger = triggers[0]
        raw_value = entry[str(trigger)]
        value = raw_value.strip() if isinstance(raw_value, str) else ""
        if not value:
            errors.append(f"{where}: {trigger} must be a non-empty string")
        elif trigger is Trigger.ON_PR and value.lower() not in PR_EVENTS:
            errors.append(f"{where}: on_pr must be one of {', '.join(sorted(PR_EVENTS))}")
        elif trigger is Trigger.ON_SESSION and value.lower() not in SESSION_EVENTS:
            errors.append(f"{where}: on_session must be one of {', '.join(sorted(SESSION_EVENTS))}")
        if trigger in (Trigger.ON_PR, Trigger.ON_SESSION):
            value = value.lower()

    start = entry.get("start", "")
    command = entry.get("command", "")
    if not isinstance(start, str) or not isinstance(command, str):
        errors.append(f"{where}: start and command must be strings")
        start, command = "", ""
    start, command = start.strip(), command.strip()
    if bool(start) == bool(command):
        errors.append(f"{where}: needs exactly one of start or command")
    start_problem = _template_problem(start)
    command_problem = _template_problem(command)
    for problem in (start_problem, command_problem):
        if problem:
            errors.append(f"{where}: {problem}")
    if start and not start_problem and _starts_with_placeholder_or_dash(start):
        errors.append(
            f"{where}: start= must begin with literal text "
            "(e.g. /review-pr {ticket}), not a placeholder or '-'"
        )
    if command and not command_problem:
        errors.extend(f"{where}: {p}" for p in _command_placeholder_problems(command))

    assignee = _enum_field(entry, "assignee", Assignee, Assignee.ME, where, errors)
    mode = _enum_field(entry, "mode", Mode, Mode.CONFIRM, where, errors)

    provider = entry.get("provider", "claude")
    worktree = entry.get("worktree", False)
    if command and any(k in entry for k in ("provider", "worktree", "mcp_config", "settings")):
        errors.append(
            f"{where}: provider, worktree, mcp_config and settings apply only to start= flows"
        )
    mcp_config = ""
    if start and "mcp_config" in entry:
        mcp_config = _mcp_config_value(entry["mcp_config"], f"{where}:", errors) or ""
    settings: tuple[str, ...] = ()
    if start and "settings" in entry:
        settings = _settings_value(entry["settings"], f"{where}:", errors) or ()
    if not isinstance(provider, str) or provider not in PROVIDERS:
        errors.append(f"{where}: unknown provider {provider!r}")
        provider = "claude"
    if not isinstance(worktree, bool):
        errors.append(f"{where}: worktree must be true or false")
        worktree = False
    if start and mode is Mode.AUTO:
        errors.append(
            f'{where}: mode = "auto" is not allowed on a start= flow — '
            "agent-launching flows are confirm-only"
        )
    from_statuses = _parse_from(entry, trigger, where, errors)
    jql = entry.get("jql", "")
    if not isinstance(jql, str):
        errors.append(f"{where}: jql must be a string")
        jql = ""
    jql = jql.strip()
    if jql and split_order_by(jql)[1] is not None:
        errors.append(f"{where}: jql is a condition, and cannot have an ORDER BY")
    repo = entry.get("repo", "")
    if not isinstance(repo, str):
        errors.append(f"{where}: repo must be a path")
        repo = ""
    repo = repo.strip()
    if repo and not Path(repo).expanduser().is_absolute():
        errors.append(f"{where}: repo must be an absolute path (or start with ~)")

    if start and trigger is Trigger.ON_SESSION and value == "idle":
        errors.append(
            f'{where}: on_session = "idle" cannot use start= — the idle session is itself '
            "live on the ticket, so the launch guard would hold the run until it ends; "
            'use command= (e.g. to message the session) or on_session = "died"'
        )

    if len(errors) != count or trigger is None or not isinstance(name, str):
        return None
    return FlowRule(
        name=name,
        trigger=trigger,
        value=value,
        start=start,
        command=command,
        assignee=assignee,
        provider=provider,
        worktree=worktree,
        mode=mode,
        from_statuses=from_statuses,
        jql=jql,
        repo=repo,
        mcp_config=mcp_config,
        settings=settings,
    )


def _parse_from(
    entry: Mapping[str, Any], trigger: Trigger | None, where: str, errors: list[str]
) -> tuple[str, ...]:
    """``from =``: one status name or a list of them, on an on_enter rule only."""
    if "from" not in entry:
        return ()
    raw = entry["from"]
    if trigger is not Trigger.ON_ENTER:
        errors.append(f"{where}: from applies only to on_enter flows")
        return ()
    names = [raw] if isinstance(raw, str) else raw
    if (
        not isinstance(names, list)
        or not names
        or not all(isinstance(n, str) and n.strip() for n in names)
    ):
        errors.append(f"{where}: from must be a status name or a non-empty list of them")
        return ()
    return tuple(dict.fromkeys(n.strip().lower() for n in names))


def _enum_field(
    entry: dict[str, Any],
    key: str,
    kind: type[_E],
    default: _E,
    where: str,
    errors: list[str],
) -> _E:
    raw = entry.get(key, str(default))
    try:
        return kind(str(raw).strip().lower()) if isinstance(raw, str) else kind(raw)
    except ValueError:
        allowed = ", ".join(str(member) for member in kind)
        errors.append(f"{where}: {key} must be one of {allowed}")
        return default


def _template_problem(template: str, fields: frozenset[str] = TEMPLATE_FIELDS) -> str:
    """Why ``template`` cannot be rendered, or "" when it can.

    Only bare :data:`TEMPLATE_FIELDS` placeholders are allowed. Format
    specs, attribute access and indexing are rejected: they are never what a
    flow author meant, and ``{ticket.__class__}`` is not something a config
    file should be able to evaluate.
    """
    if not template:
        return ""
    try:
        parts = list(string.Formatter().parse(template))
    except ValueError as exc:
        return f"bad template {template!r} ({exc}; write {{{{ and }}}} for literal braces)"
    for _, field_name, spec, conversion in parts:
        if field_name is None:
            continue
        if field_name not in fields or spec or conversion:
            names = ", ".join(f"{{{name}}}" for name in sorted(fields))
            return (
                f"template placeholder {{{field_name}}} is not one of "
                f"{names} (write {{{{ and }}}} for literal braces)"
            )
    return ""


def _command_placeholder_problems(template: str) -> list[str]:
    """Placeholders in a ``command =`` template that are not whole shell words.

    :meth:`FlowRule.render` shell-quotes each value, which is only safe when
    the placeholder *is* a word. Inside double quotes the added single quotes
    are literal characters and ``$(...)`` still expands; inside single quotes
    they cancel out and the value is bare shell; glued to other characters
    (``--x={title}``, ``{title};ls``, ``$(cat {title})``) the shell decides
    where the word ends. Each placeholder is swapped for a unique sentinel and
    the result tokenised with quotes kept (``posix=False``): a placeholder is
    acceptable only when its sentinel comes back as a token on its own.
    """
    if not template:
        return []
    try:
        parts = list(string.Formatter().parse(template))
    except ValueError:
        return []  # _template_problem already reported it
    rendered: list[str] = []
    slots: list[tuple[str, str]] = []
    for literal, field_name, _, _ in parts:
        rendered.append(literal)
        if field_name is not None:
            sentinel = f"EPHORSLOT{len(slots)}"
            slots.append((sentinel, field_name))
            rendered.append(sentinel)
    if not slots:
        return []
    try:
        tokens = set(shlex.split("".join(rendered), posix=False))
    except ValueError as exc:
        return [f"command= is not valid shell quoting ({exc})"]
    problems: list[str] = []
    for sentinel, name in slots:
        if sentinel not in tokens:
            problem = (
                f"placeholder {{{name}}} must be a separate, unquoted word in command= "
                "(ephor quotes it for you; inside a quoted string use "
                '"$EPHOR_FLOW_TITLE", "$EPHOR_FLOW_STATUS" or "$EPHOR_TICKET")'
            )
            if problem not in problems:
                problems.append(problem)
    return problems


def _starts_with_placeholder_or_dash(template: str) -> bool:
    """True when a ``start =`` prompt could begin with text from the ticket, or a dash.

    The prompt is the agent CLI's first positional argument and no ``--``
    precedes it (not every provider's CLI is known to honour one). A prompt
    that begins with ticket text lets a title such as
    ``--dangerously-skip-permissions`` arrive as an option.
    """
    try:
        parts = list(string.Formatter().parse(template))
    except ValueError:
        return False  # _template_problem already reported it
    for literal, field_name, _, _ in parts:
        head = literal.lstrip()
        if head:
            return head.startswith("-")
        if field_name is not None:
            return True
    return False
