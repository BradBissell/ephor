"""CLI entrypoint for `ephor`.

Subcommands: list / status / tmux-widget / work / log (read-only views),
start / resume (launch work), flows (status lanes and ticket flows), init / uninstall / doctor (hook management,
`--provider` aware), kill / refresh-tmux, tui, and the speech-playback
controls, plus `title`, which names the calling session's row.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from ephor import __version__
from ephor.constants import STATUS_DISPLAY, AgentStatus
from ephor.providers import PROVIDER_ORDER
from ephor.state.manager import StateManager

if TYPE_CHECKING:  # pragma: no cover - typing only
    from rich.console import Console
    from rich.table import Table

    from ephor.audit import SessionAudit, Summary
    from ephor.review_findings import FindingStats
    from ephor.state.models import AgentState
    from ephor.weekly import Report as WeeklyReport

# `ephor work close-reason` choices; ephor.weekly.CLOSE_REASONS, spelled out
# here so building the parser does not import the metrics module.
_CLOSE_REASONS = (
    "wrong-approach",
    "superseded",
    "abandoned",
    "design-rejected",
    "exploration",
    "agent-output",
)

# --provider choices: each supported agent, plus "all" for bulk operations.
_PROVIDER_CHOICES = (*PROVIDER_ORDER, "all")


def _add_provider_arg(
    parser: argparse.ArgumentParser,
    *,
    help_suffix: str,
    allow_all: bool = True,
    default: str = "claude",
) -> None:
    """Attach a `--provider` option limited to the known coding agents."""
    choices = _PROVIDER_CHOICES if allow_all else PROVIDER_ORDER
    parser.add_argument(
        "--provider",
        choices=choices,
        default=default,
        metavar="{" + ",".join(choices) + "}",
        help=f"Which coding agent to {help_suffix}.",
    )


# tmux-widget tags for nord-ish palette so it pops in tmux status-right.
TMUX_COLOR = {
    AgentStatus.WORKING: "#A3BE8C",
    AgentStatus.IDLE: "#616E88",
    AgentStatus.WAITING_PERMISSION: "#BF616A",
    AgentStatus.WAITING_ANSWER: "#EBCB8B",
    AgentStatus.ERROR: "#B48EAD",
    AgentStatus.DEAD: "#3B4252",
}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ephor",
        description=(
            "ephor — Linux-native dashboard for coding-agent CLI sessions "
            "(Claude Code, Gemini CLI, Antigravity CLI, Codex CLI, Grok CLI, OpenCode)."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"ephor {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command", metavar="<command>")

    subparsers.add_parser("list", help="List all known coding-agent sessions")
    subparsers.add_parser("status", help="One-line summary for scripts")
    subparsers.add_parser("tmux-widget", help="Output for tmux status-right")

    start_p = subparsers.add_parser(
        "start",
        help="Start work on a ticket: worktree + tmux window + agent, with the key declared",
    )
    start_p.add_argument("ticket", help="Jira key, e.g. DR-8222")
    start_p.add_argument("--title", default="", help="Short summary; becomes the branch slug")
    start_p.add_argument(
        "--branch",
        default="",
        metavar="NAME",
        help="Exact name for the new branch (e.g. bbissell/MC-123) instead of <TICKET>[-slug]; "
        "for teams whose branch-naming rule needs a prefix. Overrides --title for the branch",
    )
    start_p.add_argument(
        "--provider", default="claude", help="Coding agent to launch (default: claude)"
    )
    start_p.add_argument(
        "--base", default="origin/main", help="Base ref for the new branch (default: origin/main)"
    )
    start_p.add_argument("--prompt", default="", help="Opening prompt to hand the agent")
    start_p.add_argument("--name", default="", help="tmux window name (default: the ticket key)")
    start_p.add_argument(
        "--no-agent",
        action="store_true",
        help="Open the window on a plain shell instead of launching the agent",
    )
    start_p.add_argument(
        "--mcp-config",
        default="",
        metavar="PATH",
        help="claude only: launch with this MCP profile and no other MCP servers "
        "(--strict-mcp-config, claude.ai connectors off)",
    )
    start_p.add_argument(
        "--settings",
        action="append",
        default=[],
        metavar="PATH",
        help="claude only, repeatable: merge these Claude Code settings files (later wins) "
        "and launch with the result as --settings",
    )
    start_p.add_argument(
        "--sandbox",
        action="store_true",
        help="claude only: add ~/.claude/settings-profiles/sandbox.json to --settings "
        "(first, so later --settings win)",
    )
    start_p.add_argument(
        "--dry-run", action="store_true", help="Show what would happen; touch nothing"
    )

    resume_p = subparsers.add_parser(
        "resume", help="Reopen a finished session in a new tmux window, in its original cwd"
    )
    resume_p.add_argument("sid", help="Session id (a unique prefix is enough)")
    resume_p.add_argument(
        "--mcp-config",
        default="",
        metavar="PATH",
        help="Trust this MCP profile when the session recorded it "
        "(board.toml's profiles are always trusted)",
    )
    resume_p.add_argument(
        "--settings",
        action="append",
        default=[],
        metavar="PATH",
        help="Repeatable: trust this settings file when the session recorded it "
        "(board.toml's and the sandbox profile are always trusted)",
    )

    log_p = subparsers.add_parser("log", help="Replay logged session and work events")
    log_p.add_argument("ticket", nargs="?", default=None, help="Only this ticket's events")
    log_p.add_argument("--session", default=None, help="Only this session's events")
    log_p.add_argument("--since", default=None, help="Only events newer than e.g. 2h, 45m, 7d")
    log_p.add_argument("--limit", type=int, default=50, help="Keep the newest N (default: 50)")

    audit_p = subparsers.add_parser(
        "audit", help="Audit sessions — speed, cost, tokens, and whether work shipped"
    )
    audit_p.add_argument("ticket", nargs="?", default=None, help="Only this ticket's sessions")
    audit_p.add_argument("--since", default="30d", help="Only sessions newer than e.g. 7d, 24h")
    audit_p.add_argument(
        "--sessions", action="store_true", help="Per-session detail instead of the summary"
    )
    audit_p.add_argument("--csv", action="store_true", help="Emit CSV for spreadsheets")
    audit_p.add_argument(
        "--save", action="store_true", help="Snapshot these audits so they outlive the transcripts"
    )
    audit_p.add_argument(
        "--compact", action="store_true", help="Collapse the snapshot store to one line per session"
    )
    audit_p.add_argument(
        "--judge",
        action="store_true",
        help="Ask a model whether merged work met its ticket (spends money; merged PRs only)",
    )
    audit_p.add_argument(
        "--weekly",
        action="store_true",
        help="Factory metrics per ISO week: Done tickets, lead/cycle time, human wait, "
        "agent success, rework, $ per Done ticket, review findings",
    )
    audit_p.add_argument(
        "--weeks", type=int, default=None, help="With --weekly: how many weeks (default: 4)"
    )
    audit_p.add_argument("--json", action="store_true", help="With --weekly: emit JSON")
    audit_p.add_argument(
        "--wait-cap",
        default=None,
        help="With --weekly: count one session wait as at most this long, e.g. 4h, 1d; "
        "'off' for no cap (default: 8h)",
    )

    attention_p = subparsers.add_parser(
        "attention", help="Everything waiting on you, best first, with where to go for each"
    )
    attention_p.add_argument("--json", action="store_true", help="Emit JSON")

    work_p = subparsers.add_parser("work", help="List work items — ticket, PR, CI, Jira status")
    work_p.add_argument(
        "--prune", action="store_true", help="Drop records untouched for 30 days and exit"
    )
    work_sub = work_p.add_subparsers(dest="work_command", metavar="<command>")
    reason_p = work_sub.add_parser(
        "close-reason",
        help="Record why a ticket's PR was closed without merging (for `ephor audit --weekly`)",
    )
    reason_p.add_argument("ticket", help="Jira key, e.g. DR-123")
    reason_p.add_argument("reason", choices=_CLOSE_REASONS, help="Why it closed")
    reason_p.add_argument(
        "--pr", type=int, default=0, help="The PR it applies to (default: the ticket's PRs)"
    )

    mcp_p = subparsers.add_parser(
        "mcp",
        help="Sign in to the MCP server a non-Jira tracker is read through ([mcp] in board.toml)",
    )
    mcp_sub = mcp_p.add_subparsers(dest="mcp_command", required=True)
    mcp_sub.add_parser(
        "login", help="Sign in (opens a browser; registers ephor as a client if needed)"
    )
    mcp_sub.add_parser(
        "status", help="Show whether ephor is signed in, and whether the server answers"
    )
    mcp_sub.add_parser("logout", help="Forget the stored tokens")

    title_p = subparsers.add_parser(
        "title",
        help="Set the dashboard title of the session this runs in (for agent slash commands)",
    )
    title_p.add_argument("title", nargs="*", help="The title; words are joined with spaces")
    title_p.add_argument(
        "--clear",
        action="store_true",
        help="Drop the title so the dashboard summarizes the session again",
    )
    title_p.add_argument(
        "--session",
        default=None,
        help="Session id or unique prefix (default: the session this runs in)",
    )

    kill_p = subparsers.add_parser(
        "kill", help="Kill a session (signals agent_pid, kills tmux window, removes state)"
    )
    kill_p.add_argument(
        "sid",
        help="Session id or unique prefix (8+ chars usually enough)",
    )

    doctor_p = subparsers.add_parser(
        "doctor", help="Check that hooks, paths, and dependencies are configured correctly"
    )
    _add_provider_arg(doctor_p, help_suffix="check (default: all)", allow_all=True, default="all")

    init_p = subparsers.add_parser(
        "init", help="Install hooks into a coding agent's settings (default: Claude Code)"
    )
    init_p.add_argument("--dry-run", action="store_true", help="Print plan without writing")
    _add_provider_arg(init_p, help_suffix="install hooks for")

    uninstall_p = subparsers.add_parser(
        "uninstall", help="Remove ephor hooks from a coding agent's settings"
    )
    uninstall_p.add_argument("--dry-run", action="store_true", help="Print plan without writing")
    uninstall_p.add_argument(
        "--restore-backup",
        action="store_true",
        help="Rescue mode: replace the settings file with the most recent backup",
    )
    _add_provider_arg(uninstall_p, help_suffix="remove hooks for")

    subparsers.add_parser(
        "refresh-tmux",
        help="Scan running coding-agent processes and update each session's tmux pane mapping",
    )
    subparsers.add_parser("tui", help="Launch the Textual TUI dashboard")

    from ephor.flows import cli as flows_cli

    flows_cli.add_parser(subparsers)

    speech_p = subparsers.add_parser(
        "speech",
        help="Manage TTS playback ownership (ephor vs. ~/.claude/hooks/tts-speak-response)",
    )
    speech_sub = speech_p.add_subparsers(dest="speech_command", metavar="<command>")
    speech_install_p = speech_sub.add_parser(
        "install",
        help=(
            "Hand TTS playback to ephor: removes the tts-speak-response Stop hook "
            "from settings.json so ephor's queue is the single source of audio."
        ),
    )
    speech_install_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print which hook entries would be removed without writing.",
    )
    speech_sub.add_parser(
        "enable",
        help="Persistently enable TTS playback in ephor (overrides default).",
    )
    speech_sub.add_parser(
        "disable",
        help="Persistently disable TTS playback in ephor. The bar still shows speech, but no audio.",
    )
    speech_sub.add_parser(
        "status",
        help="Show whether TTS is currently enabled and which layer (env/file/default) decided.",
    )
    speech_sub.add_parser(
        "reset-calibration",
        help=(
            "Forget the learned chars/sec rate. Next message starts fresh; "
            "useful after changing KOKORO_VOICE / KOKORO_SPEED."
        ),
    )
    speech_mode_p = speech_sub.add_parser(
        "mode",
        help=(
            "Switch between speaking the full reply ('full') or a one-sentence "
            "summary ('summary'). Summary mode uses the same Claude Code login "
            "as the dashboard summarizer — no API key required."
        ),
    )
    speech_mode_p.add_argument(
        "mode",
        choices=["full", "summary"],
        help="full = read the whole reply; summary = one-sentence brief.",
    )

    return parser


def _cmd_mcp(action: str) -> int:
    """``ephor mcp login | status | logout`` for the board's ``[mcp]`` server."""
    from ephor import board, mcp_oauth, tracker

    config = board.load()
    if config is None or not config.mcp.configured:
        print("mcp: no [mcp] url in board.toml — nothing to sign in to", file=sys.stderr)
        return 1
    settings = config.mcp
    if action == "logout":
        print("mcp: signed out" if mcp_oauth.logout(settings) else "mcp: was not signed in")
        return 0
    if action == "login":
        try:
            mcp_oauth.login(settings)
        except mcp_oauth.OAuthError as exc:
            print(f"mcp: login failed — {exc}", file=sys.stderr)
            return 1
        print("mcp: signed in")
        action = "status"
    # status
    if not mcp_oauth.logged_in(settings):
        print("mcp: not signed in — run `ephor mcp login`")
        return 1
    active = tracker.active()
    account = active.myself()
    if account is None:
        failure = active.last_error()
        print(
            f"mcp: signed in, but the server did not answer ({failure.summary if failure else 'unknown'})"
        )
        return 1
    print(f"mcp: ok — {active.name}, account {account}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        # Bare `ephor` launches the dashboard — the common case. Explicit
        # subcommands (list/status/speech/…) and `ephor --help` still work.
        return _cmd_tui()

    if args.command == "list":
        return _cmd_list()
    if args.command == "status":
        return _cmd_status()
    if args.command == "tmux-widget":
        return _cmd_tmux_widget()
    if args.command == "init":
        return _cmd_init(dry_run=bool(args.dry_run), provider=args.provider)
    if args.command == "uninstall":
        return _cmd_uninstall(
            dry_run=bool(args.dry_run),
            restore_backup=bool(getattr(args, "restore_backup", False)),
            provider=args.provider,
        )
    if args.command == "refresh-tmux":
        return _cmd_refresh_tmux()
    if args.command == "kill":
        return _cmd_kill(args.sid)
    if args.command == "title":
        return _cmd_title(" ".join(args.title), clear=bool(args.clear), session=args.session)
    if args.command == "start":
        return _cmd_start(
            args.ticket,
            title=args.title,
            branch=args.branch,
            provider=args.provider,
            base=args.base,
            prompt=args.prompt,
            window_name=args.name,
            launch_agent=not args.no_agent,
            dry_run=bool(args.dry_run),
            mcp_config=args.mcp_config,
            settings=args.settings,
            sandbox=bool(args.sandbox),
        )
    if args.command == "resume":
        return _cmd_resume(args.sid, mcp_config=args.mcp_config, settings=args.settings)
    if args.command == "log":
        return _cmd_log(
            ticket=args.ticket,
            session=args.session,
            since=args.since,
            limit=args.limit,
        )
    if args.command == "work":
        if getattr(args, "work_command", None) == "close-reason":
            return _cmd_close_reason(args.ticket, args.reason, pr=args.pr)
        return _cmd_work(prune=bool(args.prune))
    if args.command == "attention":
        return _cmd_attention(as_json=bool(args.json))
    if args.command == "audit" and args.weekly:
        return _cmd_audit_weekly(
            weeks=4 if args.weeks is None else args.weeks,
            as_json=bool(args.json),
            wait_cap=args.wait_cap or "8h",
        )
    if args.command == "audit":
        stray = [
            flag
            for flag, given in (
                ("--json", args.json),
                ("--weeks", args.weeks is not None),
                ("--wait-cap", args.wait_cap is not None),
            )
            if given
        ]
        if stray:
            print(f"ephor: {', '.join(stray)} only apply with --weekly", file=sys.stderr)
            return 2
        return _cmd_audit(
            ticket=args.ticket,
            since=args.since,
            per_session=bool(args.sessions),
            as_csv=bool(args.csv),
            save=bool(args.save),
            do_compact=bool(args.compact),
            do_judge=bool(args.judge),
        )
    if args.command == "doctor":
        return _cmd_doctor(provider=args.provider)
    if args.command == "tui":
        return _cmd_tui()
    if args.command == "flows":
        from ephor.flows import cli as flows_cli

        return flows_cli.run(args, parser)
    if args.command == "mcp":
        return _cmd_mcp(args.mcp_command)
    if args.command == "speech":
        sub = getattr(args, "speech_command", None)
        if sub == "install":
            return _cmd_speech_install(dry_run=bool(args.dry_run))
        if sub == "enable":
            return _cmd_speech_set(enabled=True)
        if sub == "disable":
            return _cmd_speech_set(enabled=False)
        if sub == "status":
            return _cmd_speech_status()
        if sub == "reset-calibration":
            return _cmd_speech_reset_calibration()
        if sub == "mode":
            return _cmd_speech_mode(args.mode)
        # No subcommand → show help.
        parser.parse_args(["speech", "--help"])
        return 0

    print(
        f"ephor: subcommand '{args.command}' is not implemented yet "
        f"(see docs/project-brief.md for phasing)",
        file=sys.stderr,
    )
    return 2


# --- list ------------------------------------------------------------------


def _inert(value: object, width: int = 0) -> str:
    """Untrusted text for a Rich console: control characters out, markup escaped.

    State files, the event log and the findings log are written by agents
    (or by anything that can write as you). A value printed as-is can carry
    a terminal escape sequence (ESC, C0/C1, OSC 8 links, title changes) or
    Rich markup — ``[/bold]`` crashes the render, ``[link=…]`` makes a
    clickable link. ``width`` left-justifies before escaping, so the padding
    counts what is shown.
    """
    from rich.markup import escape

    from ephor.flows import printable

    text = printable(str(value))
    return escape(text.ljust(width) if width else text)


def _cmd_list() -> int:
    """Print a rich table of all known sessions."""
    from rich.console import Console
    from rich.table import Table

    console = Console(highlight=False)
    agents = StateManager().scan()

    if not agents:
        console.print("[dim]No active sessions.[/dim]")
        return 0

    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    table.add_column("STATUS", justify="left", no_wrap=True)
    table.add_column("AGENT", no_wrap=True)
    table.add_column("PROJECT", overflow="ellipsis", max_width=22)
    table.add_column("AGE", justify="right", no_wrap=True)
    table.add_column("LAST EVENT", overflow="ellipsis", max_width=20)
    table.add_column("TOOLS", justify="right", no_wrap=True)
    table.add_column("ERR", justify="right", no_wrap=True)
    table.add_column("CWD", overflow="ellipsis")
    table.add_column("SID", no_wrap=True)

    for a in agents:
        symbol, label, color = STATUS_DISPLAY[a.status]
        status_cell = f"[{color}]{symbol} {label}[/]"
        age = _human_age(a.last_event_time)
        err_cell = f"[red]{a.error_count}[/]" if a.error_count else "0"
        table.add_row(
            status_cell,
            _inert(a.provider or "-"),
            _inert(a.project_name or "-"),
            age,
            _inert(a.last_event),
            str(a.tool_count),
            err_cell,
            _inert(a.cwd),
            _inert(a.session_id[:8]),
        )

    console.print(table)
    return 0


# --- status ---------------------------------------------------------------


def _cmd_status() -> int:
    """One-line summary suitable for shell-script consumption."""
    summary = StateManager().get_summary()
    line = summary.status_line()
    print(f"{line}  | total:{summary.total}")
    return 0


# --- tmux-widget ---------------------------------------------------------


def _cmd_tmux_widget() -> int:
    """Compact, colorised summary for `tmux status-right`.

    Output uses tmux format-string color escapes so it integrates cleanly
    with `set -g status-right '#(ephor tmux-widget)'`.
    """
    summary = StateManager().get_summary()
    parts: list[str] = ["#[fg=#88C0D0]ephor#[default]"]
    if summary.attention:
        if summary.waiting_permission:
            parts.append(
                _tmux_tag("PERM", summary.waiting_permission, AgentStatus.WAITING_PERMISSION)
            )
        if summary.waiting_answer:
            parts.append(_tmux_tag("WAIT", summary.waiting_answer, AgentStatus.WAITING_ANSWER))
        if summary.error:
            parts.append(_tmux_tag("ERR", summary.error, AgentStatus.ERROR))
    if summary.working:
        parts.append(_tmux_tag("W", summary.working, AgentStatus.WORKING))
    if summary.idle:
        parts.append(_tmux_tag("I", summary.idle, AgentStatus.IDLE))
    if summary.total == 0:
        parts.append("#[fg=#3B4252]·#[default]")
    print(" ".join(parts))
    return 0


def _tmux_tag(label: str, count: int, status: AgentStatus) -> str:
    color = TMUX_COLOR[status]
    return f"#[fg={color}]{label}:{count}#[default]"


# --- init / uninstall -----------------------------------------------------


def _cmd_init(*, dry_run: bool, provider: str) -> int:
    """Install ephor hooks into one (or every) coding agent's settings file."""
    if os.geteuid() == 0:
        print("ephor: refusing to run as root.", file=sys.stderr)
        return 3
    from ephor.hooks import installer
    from ephor.providers import resolve_providers

    providers = resolve_providers(provider)
    changed = False
    for prov in providers:
        print(f"[{prov.display_name}]")
        plan = installer.install(prov, dry_run=dry_run)
        print(plan.summary())
        if plan.events_to_add and not dry_run:
            changed = True
        print()
    if dry_run:
        print("[dry-run] no changes written.")
    elif changed:
        print("Done. Restart any active sessions to pick up the new hooks.")
    return 0


def _cmd_speech_set(*, enabled: bool) -> int:
    """Persist the TTS-enabled choice to ~/.config/ephor/speech.json.

    Note: an env-var override (EPHOR_TTS_ENABLED) wins over the persisted
    file. We surface that fact when relevant so the user isn't surprised
    that their `ephor speech disable` "didn't take."
    """
    from ephor import speech_settings

    try:
        path = speech_settings.save(enabled=enabled)
    except OSError as exc:
        print(f"ephor: failed to save settings: {exc}", file=sys.stderr)
        return 1
    state = "enabled" if enabled else "disabled"
    print(f"TTS playback in ephor: {state}")
    print(f"Saved to: {path}")
    if os.environ.get(speech_settings.ENV_VAR) is not None:
        print(
            f"\nNote: {speech_settings.ENV_VAR} is set in your shell — "
            f"that env override will win until you `unset {speech_settings.ENV_VAR}`."
        )
    return 0


def _cmd_speech_status() -> int:
    """Print the resolved TTS state and which layer set it."""
    from ephor import speech, speech_player, speech_settings

    s = speech_settings.load()
    state = "ENABLED" if s.enabled else "DISABLED"
    print(f"TTS playback: {state}  (decided by: {s.source.value})")
    print(f"Settings file: {speech_settings.settings_path()}")
    env_raw = os.environ.get(speech_settings.ENV_VAR)
    if env_raw is not None:
        print(f"Env override: {speech_settings.ENV_VAR}={env_raw!r}")
    cmd = speech_player.default_tts_command()
    if cmd is None:
        print("Kokoro pipeline: NOT FOUND (ephor can't actually play audio yet)")
    else:
        print(f"Kokoro pipeline: {cmd[0]}")

    # Speak mode: which slice of the reply gets read aloud. Summary mode
    # reuses the dashboard summarizer (claude -p, no API key).
    print(f"Speak mode: {s.speak_mode}  (decided by: {s.mode_source.value})")
    mode_env_raw = os.environ.get(speech_settings.MODE_ENV_VAR)
    if mode_env_raw is not None:
        print(f"Mode env override: {speech_settings.MODE_ENV_VAR}={mode_env_raw!r}")

    # Calibration line: surface what rate the bar will use AND why.
    if s.calibrated_chars_per_sec:
        print(
            f"Calibrated rate: {s.calibrated_chars_per_sec:.1f} chars/sec "
            f"at speed=1  (learned from observed playback)"
        )
    else:
        print(
            f"Calibrated rate: not yet learned  (using default "
            f"{speech.CHARS_PER_SEC_AT_SPEED_1:.1f} chars/sec at speed=1)"
        )
    rate_env = os.environ.get("EPHOR_SPEECH_CHARS_PER_SEC")
    if rate_env is not None:
        print(f"Rate override: EPHOR_SPEECH_CHARS_PER_SEC={rate_env!r} (wins over calibration)")
    return 0


def _cmd_speech_reset_calibration() -> int:
    """Forget the learned chars/sec rate so next playback starts fresh."""
    from ephor import speech_settings

    try:
        speech_settings.save(clear_calibration=True)
    except OSError as exc:
        print(f"ephor: failed to save settings: {exc}", file=sys.stderr)
        return 1
    print("Calibration cleared. Next playback will recalibrate from scratch.")
    return 0


def _cmd_speech_mode(mode: str) -> int:
    """Persist the speak-mode (full vs. summary) for future Stop events."""
    from ephor import speech_settings

    try:
        path = speech_settings.save(speak_mode=mode)
    except (OSError, ValueError) as exc:
        print(f"ephor: failed to save settings: {exc}", file=sys.stderr)
        return 1
    if mode == speech_settings.SPEAK_MODE_SUMMARY:
        blurb = "one-sentence summary (uses your Claude Code login — no API key)"
    else:
        blurb = "full assistant reply"
    print(f"TTS speak mode: {mode}  — {blurb}")
    print(f"Saved to: {path}")
    if os.environ.get(speech_settings.MODE_ENV_VAR) is not None:
        print(
            f"\nNote: {speech_settings.MODE_ENV_VAR} is set in your shell — "
            f"that env override will win until you `unset {speech_settings.MODE_ENV_VAR}`."
        )
    return 0


def _cmd_speech_install(*, dry_run: bool) -> int:
    """Hand TTS playback to ephor by removing the user's tts-speak-response
    Stop hook from settings.json. ephor's SpeechPlayer becomes the sole TTS
    path while the dashboard is running."""
    if os.geteuid() == 0:
        print("ephor: refusing to run as root.", file=sys.stderr)
        return 3
    from ephor.hooks import installer

    plan = installer.install_speech(dry_run=dry_run)
    print(plan.summary())
    if dry_run:
        print("\n[dry-run] no changes written.")
        return 0
    if plan.affected_events:
        print(
            "\nDone. ephor now owns TTS playback. While the ephor TUI is open, "
            "the speech queue plays one session at a time (same-session "
            "follow-ups preempt the in-flight reply)."
        )
        print(
            "Heads-up: closing the ephor TUI also stops audio. Re-add "
            "tts-speak-response to your Stop hooks (e.g. via the backup "
            "above) if you want playback when ephor isn't running."
        )
    return 0


def _cmd_uninstall(*, dry_run: bool, restore_backup: bool, provider: str) -> int:
    """Remove ephor hooks (or restore from latest backup) for one/all providers."""
    if os.geteuid() == 0:
        print("ephor: refusing to run as root.", file=sys.stderr)
        return 3
    from ephor.hooks import installer
    from ephor.providers import resolve_providers

    providers = resolve_providers(provider)

    if restore_backup:
        rc = 4
        for prov in providers:
            if dry_run:
                backup = installer.latest_backup_path(prov)
                print(f"[{prov.display_name}] would restore: {backup or '(no backup found)'}")
                if backup is not None:
                    rc = 0
                continue
            backup = installer.restore_backup(prov)
            if backup is None:
                print(f"[{prov.display_name}] no backup found to restore.", file=sys.stderr)
            else:
                print(f"[{prov.display_name}] restored: {backup}")
                rc = 0
        return 0 if dry_run else rc

    for prov in providers:
        print(f"[{prov.display_name}]")
        plan = installer.uninstall(prov, dry_run=dry_run)
        print(plan.summary())
        print()
    if dry_run:
        print("[dry-run] no changes written.")
    return 0


def _cmd_refresh_tmux() -> int:
    """Scan tmux + the process tree to backfill tmux mappings on existing state files."""
    from ephor.config import state_dir
    from ephor.tmux.discover import discover_panes, enrich_state_files

    panes = discover_panes()
    if not panes:
        print("ephor: no claude processes found inside tmux panes.", file=sys.stderr)
        return 0
    updated = enrich_state_files(state_dir())
    print(f"discovered {len(panes)} pane(s); updated {updated} state file(s).")
    return 0


# --- kill -----------------------------------------------------------------


def _cmd_kill(sid_or_prefix: str) -> int:
    """Kill a session by id (or unique prefix). Mirrors the TUI 'x' action."""
    from ephor.config import state_dir
    from ephor.tmux.navigator import kill_session

    manager = StateManager()
    matches = [a for a in manager.scan() if a.session_id.startswith(sid_or_prefix)]

    if not matches:
        print(f"ephor: no session matches '{sid_or_prefix}'", file=sys.stderr)
        return 1
    if len(matches) > 1:
        print(
            f"ephor: '{sid_or_prefix}' is ambiguous "
            f"({len(matches)} matches: "
            f"{', '.join(a.session_id[:8] for a in matches)}). "
            "Use a longer prefix.",
            file=sys.stderr,
        )
        return 1

    agent = matches[0]
    label = agent.project_name or agent.session_id[:8]
    outcome = kill_session(agent, state_dir())
    if outcome.ok:
        suffix = f" ({outcome.detail})" if outcome.detail else ""
        print(f"killed {label}{suffix}")
        return 0
    print(f"ephor: kill failed: {outcome.detail}", file=sys.stderr)
    return 1


# --- title ----------------------------------------------------------------


def _cmd_title(raw_title: str, *, clear: bool, session: str | None) -> int:
    """Write (or clear) the summary-column title for one session."""
    from ephor.session_title import ancestor_pids, normalize_title, resolve_current_session
    from ephor.summary_store import SummaryStore

    agents = StateManager().scan()
    if session:
        matches = [a for a in agents if a.session_id.startswith(session)]
        if len(matches) != 1:
            problem = "no session matches" if not matches else "ambiguous session prefix"
            print(f"ephor: {problem} '{session}'", file=sys.stderr)
            return 1
        agent: AgentState | None = matches[0]
    else:
        agent = resolve_current_session(agents, ancestors=ancestor_pids(), env=os.environ)
    if agent is None:
        print(
            "ephor: can't tell which session this is — no state file matches an "
            "ancestor process, CLAUDE_CODE_SESSION_ID or TMUX_PANE. Pass --session.",
            file=sys.stderr,
        )
        return 1

    store = SummaryStore()
    sid = agent.session_id
    if clear:
        store.delete(sid)
        print(f"cleared title for {sid[:8]}; the dashboard will summarize it again")
        return 0

    title = normalize_title(raw_title)
    if not title:
        print('ephor: give a title, e.g. ephor title "DR-1234: fix cart rounding"', file=sys.stderr)
        return 2
    store.set(sid, title)
    print(f'{sid[:8]} → "{title}"')
    return 0


# --- doctor ---------------------------------------------------------------


def _hook_handler_path_dirs(handler: Path) -> list[str]:
    """The PATH the hook handler resets itself to, read from the script."""
    import re

    try:
        text = handler.read_text()
    except OSError:
        return []
    m = re.search(r'^PATH="([^"]*)"$', text, re.MULTILINE)
    return [d for d in m.group(1).split(":") if d] if m else []


def _doctor_tool_checks(
    *,
    macos: bool,
    which: Callable[..., str | None],
    hook_path: list[str],
) -> list[tuple[str, str, str]]:
    """(level, label, detail) rows for the tools the hook handler and the
    process lookups need. ``which`` is ``shutil.which``; ``hook_path`` is the
    PATH the handler runs with (it resets its own, so a tool found only on
    yours would still be missing there)."""
    rows: list[tuple[str, str, str]] = []
    hook_search = ":".join(hook_path) if hook_path else None

    for tool in ("bash", "jq"):
        if not which(tool):
            rows.append(("fail", f"{tool} not on PATH", "hook handler will fail-open silently"))
        elif hook_search is not None and not which(tool, path=hook_search):
            rows.append(
                (
                    "fail",
                    f"{tool} not on the hook handler's PATH",
                    f"it searches {hook_search}; install {tool} there "
                    "(e.g. Homebrew) or symlink it into /usr/local/bin",
                )
            )
        else:
            rows.append(("ok", f"{tool} on PATH", ""))

    # The per-session lock: flock(1) where util-linux has it, else perl's
    # flock(2) (macOS ships perl), else a best-effort pid file.
    if which("flock"):
        rows.append(("ok", "flock on PATH", ""))
    elif which("perl"):
        if macos:
            rows.append(("ok", "session lock: perl flock(2)", "macOS has no flock(1)"))
        else:
            rows.append(
                (
                    "warn",
                    "flock not on PATH",
                    "hook handler locks through perl instead (util-linux)",
                )
            )
    else:
        rows.append(
            (
                "warn",
                "neither flock nor perl on PATH",
                "hook handler falls back to a pid-file lock; concurrent events may race",
            )
        )

    if macos:
        # No /proc: process facts come from ps and lsof.
        if which("ps") or os.access("/bin/ps", os.X_OK):
            rows.append(("ok", "ps available", ""))
        else:
            rows.append(("fail", "ps not found", "agent pid and pane lookups will be empty"))
        if which("lsof") or os.access("/usr/sbin/lsof", os.X_OK):
            rows.append(("ok", "lsof available", ""))
        else:
            rows.append(("warn", "lsof not found", "pane rediscovery can't read agent cwds"))
        if which("alerter") or os.access("/opt/homebrew/bin/alerter", os.X_OK):
            rows.append(("ok", "desktop notifications: alerter", ""))
        elif which("osascript") or which("terminal-notifier"):
            rows.append(
                (
                    "warn",
                    "desktop notifications: no alerter",
                    "clicks won't jump to the pane — brew install vjeantet/tap/alerter",
                )
            )
        else:
            rows.append(("warn", "no osascript or terminal-notifier", "no desktop notifications"))
    elif not os.path.exists("/proc/self/status"):
        rows.append(("warn", "/proc not mounted", "agent pid and pane lookups will use ps"))
    return rows


def _cmd_doctor(*, provider: str = "all") -> int:
    """Diagnose hook installation, paths, and dependencies. Returns 0 if all
    checks pass, 1 on warnings, 2 on hard failures."""
    import shutil

    from ephor.config import (
        hook_handler_path,
        pending_dir,
        state_dir,
    )
    from ephor.hooks import installer
    from ephor.providers import resolve_providers

    checks: list[tuple[str, str, str]] = []  # (level, label, detail)

    def ok(label: str, detail: str = "") -> None:
        checks.append(("ok", label, detail))

    def warn(label: str, detail: str = "") -> None:
        checks.append(("warn", label, detail))

    def fail(label: str, detail: str = "") -> None:
        checks.append(("fail", label, detail))

    # 1. Required CLI tools — per platform (macOS has no flock or /proc).
    from ephor import osproc

    hook_path = _hook_handler_path_dirs(hook_handler_path())
    checks.extend(
        _doctor_tool_checks(macos=osproc.is_macos(), which=shutil.which, hook_path=hook_path)
    )

    # 2. tmux (warn-only — tmux isn't strictly required, just for jump-to-pane).
    if shutil.which("tmux"):
        ok("tmux on PATH")
    else:
        warn("tmux not on PATH", "Enter-to-jump will be disabled")

    # 3. State / pending / lock dirs are writable with 0700.
    sd = state_dir()
    pd = pending_dir()
    for d in (sd, pd):
        if not d.exists():
            warn(f"{d} not created yet", "will be created on first hook fire")
            continue
        try:
            mode = d.stat().st_mode & 0o777
        except OSError as exc:
            fail(f"{d} unreadable", str(exc))
            continue
        if mode == 0o700:
            ok(f"{d} mode 0700")
        else:
            warn(f"{d} mode {oct(mode)}", "expected 0700; rerun `ephor init`")

    # 4. Hook handler exists at the path config will hand to each settings file.
    handler = hook_handler_path()
    if handler.is_file():
        ok(f"hook handler at {handler}")
    else:
        fail(
            f"hook handler missing at {handler}",
            "package install is broken; reinstall ephor",
        )

    # 5. Per-provider: is the agent installed, and are ephor's hooks registered?
    #    A provider whose CLI isn't installed is skipped (not a failure); one
    #    that's installed but unhooked is a warning with the fix command.
    for prov in resolve_providers(provider):
        agent_present = shutil.which(prov.binary) is not None
        try:
            plan = installer.plan_install(prov)
        except (OSError, ValueError) as exc:
            fail(f"{prov.display_name}: can't read {prov.settings_path()}", str(exc))
            continue
        n_installed = len(plan.events_already_installed)
        if n_installed and not plan.events_to_add:
            ok(f"{prov.display_name}: hooks installed", f"{n_installed} event(s)")
        elif n_installed:
            warn(
                f"{prov.display_name}: hooks partially installed",
                f"{n_installed} present, {len(plan.events_to_add)} missing — "
                f"run `ephor init --provider {prov.name}`",
            )
        elif agent_present:
            warn(
                f"{prov.display_name}: installed but no ephor hooks",
                f"run `ephor init --provider {prov.name}`",
            )
        else:
            ok(f"{prov.display_name}: CLI not installed", "skipped")

    # 6. Summary backend (drives summary-mode TTS + the dashboard summary column).
    #    Reads the same EPHOR_SUMMARY_* env this shell exports, so it doubles as
    #    a check that your config is actually visible to ephor.
    from ephor import summarizer

    if summarizer._resolve_backend() == "openai":
        reachable, detail = summarizer.probe_openai()
        label = "summary backend: OpenAI-compatible endpoint"
        if reachable:
            ok(label, detail)
        else:
            warn(label, detail)
    elif shutil.which("claude"):
        ok("summary backend: claude -p")
    else:
        warn(
            "summary backend: claude -p",
            "`claude` not on PATH — log in to Claude Code, or set "
            "EPHOR_SUMMARY_API_BASE/MODEL to use a local model",
        )

    # 7. Opt-in integrations. Each of these is off until configured, so "not
    #    configured" is a normal, healthy state and is reported as such —
    #    the check exists to show *which* of them this shell can actually
    #    see, which is the usual reason one of them appears not to work.
    from ephor import jira_api, notify, permissions, work_items

    if jira_api.is_configured():
        creds = jira_api.credentials()
        ok("jira: configured", creds.base_url if creds else "")
    else:
        ok(
            "jira: not configured",
            "set EPHOR_JIRA_URL / _EMAIL / _TOKEN for ticket status and drift detection",
        )

    if notify.is_configured():
        ok("notifications: configured", notify.notify_url())
        # The destination is the easy half. The reason a notifier gets muted
        # or ignored is always the policy, so print the policy.
        for name, value in notify.describe_config():
            ok(f"  {name}", value)
        if notify.notify_level() == "off":
            ok("  (muted)", "EPHOR_NOTIFY_LEVEL=off — nothing will be sent")
    else:
        ok("notifications: not configured", "set EPHOR_NOTIFY_URL (e.g. an ntfy topic)")

    wait = permissions.hook_wait_sec()
    if wait:
        ok(f"permission inbox: live ({wait}s wait)", "a/d answer the prompt on screen")
    else:
        ok(
            "permission inbox: queued only",
            "set EPHOR_PERMISSION_WAIT_SEC=10 to answer the prompt on screen",
        )

    recorded = len(work_items.load_all())
    ok(f"work items: {recorded} recorded", str(work_items.work_dir()))

    # The board (board.toml) is opt-in too. Its errors stop every flow, so
    # they are warnings here (the dashboard still runs); its warnings are
    # things `ephor flows check` would also call out, and disable nothing.
    from ephor import board
    from ephor.flows import cli as flows_cli

    config = board.load()
    if config is None:
        ok("board: not configured", f"create {board.board_path()} to turn the board on")
    else:
        if config.errors:
            warn(
                f"board: {len(config.errors)} error(s) in board.toml",
                "no flow dispatches until they are fixed — `ephor flows check`",
            )
        else:
            ok(f"board: {len(config.rules)} flow(s)", str(config.path))
        for warning in flows_cli.check_warnings(config):
            warn("board", warning)
        for problem in flows_cli.mcp_config_problems(config):
            warn("board", problem)

    # Informational: where the review skills append their findings, so a
    # writer pointed somewhere else is visible here rather than as an empty
    # `ephor audit --weekly` section.
    from ephor import review_findings

    ok("review findings", review_findings.describe())

    # Render results.
    icons = {"ok": "[ ok ]", "warn": "[warn]", "fail": "[FAIL]"}
    fails = sum(1 for level, _, _ in checks if level == "fail")
    warns = sum(1 for level, _, _ in checks if level == "warn")
    for level, label, detail in checks:
        line = f"{icons[level]} {label}"
        if detail:
            line += f"  — {detail}"
        print(line)
    print()
    print(f"summary: {fails} fail / {warns} warn / {len(checks) - fails - warns} ok")

    if fails:
        return 2
    if warns:
        return 1
    return 0


# --- tui ------------------------------------------------------------------


def _cmd_tui() -> int:
    """Launch the Textual dashboard."""
    try:
        from ephor.tui.app import run as run_tui
    except ImportError as exc:
        print(
            "ephor: TUI extras not installed. Reinstall with "
            "`pipx install 'ephor-orchestrator[tui] @ git+https://github.com/BradBissell/ephor'` "
            f"or `pip install textual`. ({exc})",
            file=sys.stderr,
        )
        return 5
    return run_tui()


# --- helpers --------------------------------------------------------------


def _human_age(iso_ts: str) -> str:
    """Render an ISO-8601 timestamp as a compact age string ('3m', '2h', '1d')."""
    if not iso_ts:
        return "-"
    try:
        ts = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
    except ValueError:
        return "?"
    now = datetime.now(UTC)
    delta = max(0, int((now - ts).total_seconds()))
    if delta < 60:
        return f"{delta}s"
    if delta < 3600:
        return f"{delta // 60}m"
    if delta < 86400:
        return f"{delta // 3600}h"
    return f"{delta // 86400}d"


if __name__ == "__main__":
    raise SystemExit(main())


# --- start / resume --------------------------------------------------------


def _cmd_start(
    ticket: str,
    *,
    title: str,
    provider: str,
    base: str,
    prompt: str,
    branch: str = "",
    window_name: str = "",
    launch_agent: bool = True,
    dry_run: bool,
    mcp_config: str = "",
    settings: list[str] | None = None,
    sandbox: bool = False,
) -> int:
    """Create the worktree, open the window, launch the agent.

    The fields are printed one per line and machine-readably (``key: value``)
    because the callers that matter are scripts and skills, which need the
    window id to rename it and the worktree path to cd into.

    ``--mcp-config`` must name a file that exists: an agent meant to run
    with a narrow MCP profile must not quietly start with every server
    instead. For a provider other than claude it is ignored, with a warning.
    It must also be yours and writable by nobody else (see :mod:`ephor.profiles`).
    ``--settings`` files (and ``--sandbox``'s profile) follow the same rules
    and are merged into one ``--settings`` JSON value.
    """
    from ephor import launcher, profiles

    if mcp_config and not launch_agent:
        print(
            "ephor: --mcp-config is an agent's MCP profile; --no-agent launches no agent",
            file=sys.stderr,
        )
        return 2
    if mcp_config:
        if not launcher.supports_mcp_config(provider):
            print(
                f"ephor: warning: --mcp-config is ignored for provider {provider!r} "
                "(only claude takes an MCP profile)",
                file=sys.stderr,
            )
            mcp_config = ""
        elif problem := profiles.file_problem(mcp_config):
            print(f"ephor: --mcp-config {problem}", file=sys.stderr)
            return 1
        else:
            mcp_config = str(Path(mcp_config).expanduser().resolve())
    # The sandbox first, so a later --settings can refine it.
    sandbox_profile = [profiles.SANDBOX_PROFILE] if sandbox else []
    settings = list(dict.fromkeys([*sandbox_profile, *(settings or [])]))
    if settings and not launch_agent:
        print(
            "ephor: --settings/--sandbox configure an agent; --no-agent launches no agent",
            file=sys.stderr,
        )
        return 2
    if settings and not launcher.supports_settings(provider):
        print(
            f"ephor: warning: --settings/--sandbox are ignored for provider {provider!r} "
            "(only claude takes --settings)",
            file=sys.stderr,
        )
        settings = []
    if settings:
        # Missing, foreign-owned, writable by others or not JSON: refuse,
        # rather than launch without the profile that was asked for.
        _, problem = profiles.settings_json(settings)
        if problem:
            print(f"ephor: {problem}", file=sys.stderr)
            return 1
        settings = [str(Path(p).expanduser().resolve()) for p in settings]

    result = launcher.start(
        ticket,
        title=title,
        branch=branch,
        provider=provider,
        base=base,
        prompt=prompt,
        window_name=window_name,
        launch_agent=launch_agent,
        dry_run=dry_run,
        mcp_config=mcp_config,
        settings=settings,
    )
    stream = sys.stdout if result.ok else sys.stderr
    print(f"ephor: {result.message}", file=stream)
    if result.ok and not dry_run:
        print(f"  ticket:   {ticket.upper()}", file=stream)
        print(f"  branch:   {result.branch}", file=stream)
        print(f"  worktree: {result.worktree}", file=stream)
        print(f"  window:   {result.window}", file=stream)
    return 0 if result.ok else 1


def _resolve_sid(prefix: str) -> AgentState | None:
    """The one session whose id starts with ``prefix``, or None if ambiguous."""
    matches = [a for a in StateManager().scan() if a.session_id.startswith(prefix)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        print(f"ephor: no session matching {prefix!r}", file=sys.stderr)
    else:
        print(
            f"ephor: {prefix!r} matches {len(matches)} sessions — use a longer prefix",
            file=sys.stderr,
        )
    return None


def _cmd_resume(prefix: str, *, mcp_config: str = "", settings: list[str] | None = None) -> int:
    """Reopen a session in a fresh tmux window.

    ``mcp_config`` trusts one more MCP profile than board.toml names, for a
    session launched with ``ephor start --mcp-config``: the profile recorded
    in a state file is replayed only when it is one of those. ``settings``
    does the same for ``ephor start --settings`` files.
    """
    from ephor import jira, launcher

    agent = _resolve_sid(prefix)
    if agent is None:
        return 1
    match = jira.match_for_agent(agent)
    result = launcher.resume(
        agent.session_id,
        provider=agent.provider or "claude",
        cwd=agent.cwd,
        ticket=match.key if match else "",
        mcp_config=agent.mcp_config,
        run_id=agent.flow_run,
        flow=agent.flow,
        trusted_profiles=(*([mcp_config] if mcp_config else []), *(settings or [])),
        settings=agent.settings_profiles,
    )
    print(f"ephor: {result.message}", file=sys.stdout if result.ok else sys.stderr)
    return 0 if result.ok else 1


# --- log -------------------------------------------------------------------


_DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def _parse_duration(raw: str | None) -> float | None:
    """Seconds in a ``45m`` / ``2h`` / ``7d`` string, or None when unparseable."""
    if not raw:
        return None
    text = raw.strip().lower()
    unit = _DURATION_UNITS.get(text[-1:])
    if unit is None:
        return None
    try:
        return float(text[:-1]) * unit
    except ValueError:
        return None


def _cmd_log(*, ticket: str | None, session: str | None, since: str | None, limit: int) -> int:
    """Replay the event log — what happened, rather than what is true now."""
    from rich.console import Console
    from rich.table import Table

    from ephor import eventlog

    if since and _parse_duration(since) is None:
        print(f"ephor: cannot read {since!r} as a duration (try 2h, 45m, 7d)", file=sys.stderr)
        return 2

    events = eventlog.read(
        ticket=ticket,
        session_id=session,
        since_sec=_parse_duration(since),
        limit=max(0, limit),
    )
    if not events:
        print("ephor: no matching events", file=sys.stderr)
        return 0

    console = Console(highlight=False)
    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    table.add_column("when", style="dim", no_wrap=True)
    table.add_column("ticket", no_wrap=True)
    table.add_column("session", style="dim", no_wrap=True)
    table.add_column("event", no_wrap=True)
    table.add_column("detail", overflow="fold")
    for event in events:
        table.add_row(
            _inert(event.at.replace("T", " ").removesuffix("+00:00")),
            _inert(event.ticket or "—"),
            _inert(event.session_id[:8] if event.session_id else "—"),
            _inert(event.kind),
            _inert(event.detail),
        )
    console.print(table)
    return 0


# --- work ------------------------------------------------------------------


def _fmt_dur(seconds: float | None) -> str:
    """Compact human duration. Em dash for "we do not know", never "0s"."""
    if seconds is None:
        return "—"
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 5400:
        return f"{seconds / 60:.0f}m"
    return f"{seconds / 3600:.1f}h"


def _fmt_tokens(count: int) -> str:
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count / 1_000:.0f}k"
    return str(count)


def _audit_csv(audits: list[SessionAudit]) -> int:
    """Emit one row per session, for a spreadsheet or a diff between weeks."""
    import csv

    writer = csv.writer(sys.stdout)
    writer.writerow(
        [
            "session_id",
            "ticket",
            "outcome",
            "pr_number",
            "pr_state",
            "equiv_cost_usd",
            "turns",
            "output_tokens",
            "cache_read_tokens",
            "input_tokens",
            "cache_write_tokens",
            "cache_hit_ratio",
            "active_sec",
            "wall_clock_sec",
            "review_rounds",
            "ci_failures",
            "time_to_pr_sec",
            "time_to_merge_sec",
            "models",
            "first_at",
            "last_at",
        ]
    )
    for a in audits:
        writer.writerow(
            [
                a.session_id,
                a.ticket,
                a.outcome,
                a.pr_number or "",
                a.pr_state,
                f"{a.equiv_cost_usd:.4f}",
                a.turns,
                a.output_tokens,
                a.cache_read_tokens,
                a.input_tokens,
                a.cache_write_tokens,
                f"{a.cache_hit_ratio:.4f}",
                f"{a.active_sec:.0f}",
                f"{a.wall_clock_sec:.0f}",
                a.review_rounds,
                a.ci_failures,
                a.time_to_pr_sec or "",
                a.time_to_merge_sec or "",
                " ".join(a.models),
                a.first_at,
                a.last_at,
            ]
        )
    return 0


_OUTCOME_STYLE = {
    "shipped_clean": "green",
    "shipped_rework": "yellow",
    "open": "cyan",
    "stalled": "magenta",
    "closed": "red",
    "abandoned": "red",
    "unknown": "dim",
}


def _cmd_audit(
    *,
    ticket: str | None,
    since: str | None,
    per_session: bool,
    as_csv: bool,
    save: bool,
    do_compact: bool,
    do_judge: bool,
) -> int:
    """Audit session performance — speed, cost, tokens, and what shipped."""
    from rich.console import Console
    from rich.table import Table

    from ephor import audit as auditing

    if do_compact:
        kept = auditing.compact()
        print(f"ephor: audit store compacted to {kept} record(s)")
        return 0

    since_sec = _parse_duration(since) if since else None
    if since and since_sec is None:
        print(f"ephor: cannot read {since!r} as a duration (try 24h, 7d)", file=sys.stderr)
        return 2

    audits = auditing.collect(since_sec=since_sec, ticket=ticket)
    if not audits:
        print("ephor: no auditable sessions found", file=sys.stderr)
        return 0

    if do_judge:
        audits = _run_judge(audits)

    if save:
        written = auditing.record_all(audits)
        print(f"ephor: snapshotted {written} audit record(s)", file=sys.stderr)

    if as_csv:
        return _audit_csv(audits)

    console = Console(highlight=False)
    if per_session or ticket:
        _print_session_table(console, Table, audits)
    _print_audit_summary(console, Table, auditing.summarize(audits), scope=ticket)
    return 0


def _run_judge(audits: list[SessionAudit]) -> list[SessionAudit]:
    """Judge the merged work only, and say plainly that it costs money."""
    from dataclasses import replace as _replace

    from ephor import audit as auditing

    targets = [a for a in audits if a.shipped]
    if not targets:
        print("ephor: nothing merged in range — skipping judge", file=sys.stderr)
        return audits
    print(f"ephor: judging {len(targets)} merged PR(s) — this spends money", file=sys.stderr)
    judged: dict[str, SessionAudit] = {}
    for item in targets:
        verdict = auditing.judge(item)
        judged[item.session_id] = _replace(
            item,
            judged_met=verdict.met if verdict.ok else None,
            judged_note=verdict.note,
        )
    return [judged.get(a.session_id, a) for a in audits]


def _print_session_table(
    console: Console, table_cls: type[Table], audits: list[SessionAudit]
) -> None:
    table = table_cls(show_header=True, header_style="bold", box=None, pad_edge=False)
    # Short headers on purpose: eleven columns have to survive an 80-column
    # terminal, and a truncated header ("acti…") is worse than a terse one.
    for column in ("session", "ticket", "outcome", "PR", "cost", "turns", "out", "hit", "act"):
        table.add_column(column, no_wrap=True)
    table.add_column("→PR", no_wrap=True)
    table.add_column("→merge", no_wrap=True)
    for a in audits:
        style = _OUTCOME_STYLE.get(a.outcome, "")
        verdict = ""
        if a.judged_met is True:
            verdict = " ✓"
        elif a.judged_met is False:
            verdict = " ✗"
        table.add_row(
            _inert(a.session_id[:8]),
            _inert(a.ticket or "—"),
            f"[{style}]{a.outcome}[/{style}]{verdict}" if style else a.outcome + verdict,
            f"#{a.pr_number}" if a.pr_number else "—",
            f"${a.equiv_cost_usd:,.2f}",
            str(a.turns),
            _fmt_tokens(a.output_tokens),
            f"{a.cache_hit_ratio * 100:.0f}%",
            _fmt_dur(a.active_sec),
            _fmt_dur(a.time_to_pr_sec),
            _fmt_dur(a.time_to_merge_sec),
        )
    console.print(table)
    notes = [a for a in audits if a.judged_note]
    if notes:
        console.print()
        for a in notes:
            console.print(f"  [dim]{_inert(a.session_id[:8])}[/dim] {_inert(a.judged_note)}")
    console.print()


def _print_audit_summary(
    console: Console, table_cls: type[Table], summary: Summary, *, scope: str | None
) -> None:
    label = scope.upper() if scope else "fleet"
    table = table_cls(show_header=False, box=None, pad_edge=False)
    table.add_column("k", style="dim", no_wrap=True)
    table.add_column("v", overflow="fold")

    per_pr = summary.cost_per_merged_pr
    fleet_per_pr = summary.fleet_cost_per_merged_pr
    attributed = summary.sessions - summary.unknown
    table.add_row(
        "sessions",
        f"{summary.sessions} · {attributed} on {summary.tickets} ticket(s), "
        f"{summary.unknown} unattributed",
    )
    table.add_row("equiv API cost", f"${summary.equiv_cost_usd:,.2f}  [dim](not a bill)[/dim]")
    table.add_row(
        "cost per merged PR",
        f"[bold]${per_pr:,.2f}[/bold] [dim]of work that shipped[/dim]"
        if per_pr is not None
        else "— [dim]nothing merged in range[/dim]",
    )
    table.add_row(
        "fleet burn per PR",
        f"${fleet_per_pr:,.2f} [dim]all spend ÷ merged; includes work still in flight[/dim]"
        if fleet_per_pr is not None
        else "—",
    )
    table.add_row(
        "rework rate",
        f"{summary.rework_rate * 100:.0f}%" if summary.rework_rate is not None else "—",
    )
    table.add_row(
        "active / wall", f"{_fmt_dur(summary.active_sec)} of {_fmt_dur(summary.wall_clock_sec)}"
    )
    table.add_row(
        "tokens",
        f"out {_fmt_tokens(summary.output_tokens)} · "
        f"cache-read {_fmt_tokens(summary.cache_read_tokens)} · "
        f"in {_fmt_tokens(summary.input_tokens)} · "
        f"cache-write {_fmt_tokens(summary.cache_write_tokens)}",
    )
    table.add_row("cache hit", f"{summary.cache_hit_ratio * 100:.1f}%")
    table.add_row(
        "outcomes",
        f"[green]{summary.shipped_clean} clean[/green] · "
        f"[yellow]{summary.shipped_rework} rework[/yellow] · "
        f"[cyan]{summary.open_} open[/cyan] · "
        f"[magenta]{summary.stalled} stalled[/magenta] · "
        f"[red]{summary.closed} closed · {summary.abandoned} abandoned[/red] · "
        f"[dim]{summary.unknown} unattributed[/dim]",
    )
    console.print(f"[bold]{label}[/bold]")
    console.print(table)
    if summary.unpriced_models:
        console.print(
            f"[yellow]note[/yellow] tokens counted but not priced for: "
            f"{', '.join(summary.unpriced_models)}"
        )


def _cmd_attention(*, as_json: bool) -> int:
    """Everything waiting on you, ranked (:mod:`ephor.attention`). Reads local state only.

    Run on a cadence — every half hour, say — it is a review window: one
    batch of answers instead of a reaction to each interruption.
    """
    import json as _json

    from ephor import attention, board, tracker, work_items
    from ephor.flows import runs
    from ephor.flows import snapshot as board_snapshot

    config = board.load()
    settings = config.board if config is not None and config.lanes_ok else None
    session_ticket = {
        sid: key for key, item in work_items.load_all().items() for sid in item.session_ids
    }
    items = attention.collect(
        sessions=StateManager().scan(),
        all_runs=runs.list_runs(),
        snapshot=board_snapshot.load(),
        board=settings,
        now=datetime.now(UTC),
        session_ticket=session_ticket,
        browse_url=tracker.active().browse_url,
    )
    if as_json:
        print(_json.dumps([item.to_dict() for item in items], indent=1))
        return 0
    if not items:
        print("ephor: nothing is waiting on you")
        return 0
    from rich.console import Console
    from rich.table import Table

    console = Console(highlight=False)
    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    for column in ("#", "why", "ticket", "age"):
        table.add_column(column, no_wrap=True)
    table.add_column("what", overflow="fold")
    table.add_column("go", overflow="fold")
    for place, item in enumerate(items, 1):
        age = _fmt_span(item.age_sec)
        table.add_row(
            str(place),
            _inert(item.kind.lower().replace("_", " ")),
            _inert(item.ticket or "—"),
            age,
            # The reason quotes session state: a project name is a directory
            # name, which anyone who can make a directory chose.
            _inert(item.reason),
            _inert(item.jump) or "[dim]—[/dim]",
        )
    console.print(table)
    return 0


def _cmd_close_reason(ticket: str, reason: str, *, pr: int = 0) -> int:
    """Record why a ticket's PR closed unmerged: one ``close_reason`` line in the event log.

    The log rather than the work record, because the weekly report reads
    months of history and work records are pruned after thirty days. The
    latest line for a (ticket, PR) wins, so a wrong answer is corrected by
    recording the right one.
    """
    from ephor import eventlog, launcher

    key = launcher.normalize_ticket(ticket)
    if key is None:
        print(f"ephor: {ticket!r} is not a ticket key (expected e.g. DR-123)", file=sys.stderr)
        return 2
    if pr < 0:
        print("ephor: --pr must be a PR number", file=sys.stderr)
        return 2
    target = f"PR #{pr}" if pr else "its PRs"
    if not eventlog.append(
        eventlog.EventKind.CLOSE_REASON,
        ticket=key,
        detail=f"{target} closed: {reason}",
        reason=reason,
        pr=pr,
    ):
        print(f"ephor: could not write {eventlog.log_path()}", file=sys.stderr)
        return 1
    print(f"ephor: recorded close reason for {key} {target}: {reason}")
    return 0


def _cmd_audit_weekly(*, weeks: int, as_json: bool, wait_cap: str = "8h") -> int:
    """Factory metrics per ISO week, from the event log, the audit's cost and review findings."""
    import json as _json
    from collections import defaultdict

    from ephor import audit as auditing
    from ephor import board, eventlog, review_findings, weekly, work_items
    from ephor.flows import snapshot as board_snapshot

    if weeks < 1:
        print("ephor: --weeks must be at least 1", file=sys.stderr)
        return 2
    cap: float | None = None
    if wait_cap.strip().lower() not in ("off", "none", "0"):
        cap = _parse_duration(wait_cap)
        if cap is None or cap <= 0:
            print(f"ephor: --wait-cap {wait_cap!r} is not a duration (e.g. 8h)", file=sys.stderr)
            return 2
    now = datetime.now(UTC)
    config = board.load()
    settings = config.board if config is not None and config.lanes_ok else None
    work = {key: item.session_ids for key, item in work_items.load_all().items()}
    # A ticket finished this week may have been started weeks before it:
    # look back a month past the window for the sessions that did the work.
    costs: dict[str, list[weekly.SessionCost]] = defaultdict(list)
    unpriced: set[str] = set()
    for item in auditing.collect(since_sec=(weeks * 7 + 30) * 86400.0):
        if item.ticket:
            began = weekly.parse_time(item.first_at)
            costs[item.ticket.upper()].append((began, item.equiv_cost_usd))
            unpriced.update(item.unpriced_models)
    findings_log = review_findings.read()
    snapshot = board_snapshot.load()
    on_board = set(snapshot.tickets) if snapshot is not None else None
    report = weekly.compute(
        eventlog.read(),
        now=now,
        weeks=weeks,
        board=settings,
        work_sessions=work,
        session_costs=dict(costs),
        findings=findings_log.findings,
        wait_cap_sec=cap,
        unmatched=findings_log.unmatched,
        on_board=on_board,
    )
    if unpriced:
        report.notes.append(f"tokens counted but not priced for: {', '.join(sorted(unpriced))}")
    if as_json:
        print(_json.dumps(report.to_dict(), indent=1, sort_keys=True, default=str))
        return 0
    _print_weekly(report)
    return 0


def _fmt_span(seconds: float | None) -> str:
    """Like :func:`_fmt_dur`, but in days once a span passes two of them."""
    if seconds is not None and seconds >= 2 * 86400:
        return f"{seconds / 86400:.1f}d"
    return _fmt_dur(seconds)


def _fmt_spread(values: list[float], fmt: Callable[[float | None], str]) -> str:
    """``p50 / p85 (n=N)``, or ``— (n=0)``: the n goes with every figure."""
    from ephor.weekly import percentile

    if not values:
        return "[dim]— (n=0)[/dim]"
    return (
        f"{fmt(percentile(values, 0.5))} / {fmt(percentile(values, 0.85))} "
        f"[dim](n={len(values)})[/dim]"
    )


def _fmt_rate(rate: float | None, numerator: int, n: int) -> str:
    if rate is None:
        return "[dim]— (n=0)[/dim]"
    return f"{rate * 100:.0f}% [dim]({numerator}/{n})[/dim]"


def _fmt_findings(item: FindingStats) -> str:
    if not item.findings:
        return "[dim]—[/dim]"
    fixed = f"{item.fixed_rate * 100:.0f}%" if item.fixed_rate is not None else "—"
    wrong = f"{item.wrong_rate * 100:.0f}%" if item.wrong_rate is not None else "—"
    return f"{item.findings} · fixed {fixed} · wrong {wrong} [dim](n={item.resolved})[/dim]"


def _print_weekly(report: WeeklyReport) -> None:
    from rich.console import Console
    from rich.table import Table

    console = Console(highlight=False)
    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    table.add_column("per ISO week", style="dim", no_wrap=True)
    columns = [*report.weeks, report.total]
    for week in columns:
        title = _inert(week.label + ("*" if week.partial else ""))
        # Folded, not ellipsized: four weeks and a total outgrow 80 columns,
        # and a figure cut to "3.0d / 4…" is worse than one on two lines.
        table.add_column(title, overflow="fold")

    def money(value: float | None) -> str:
        return "—" if value is None else f"${value:,.2f}"

    rows: list[tuple[str, list[str]]] = [
        ("Done tickets", [str(len(w.done)) for w in columns]),
        ("lead time p50/p85", [_fmt_spread(w.lead_sec, _fmt_span) for w in columns]),
        (
            "human wait / Done",
            [_fmt_spread([m * 60 for m in w.human_wait_min], _fmt_span) for w in columns],
        ),
        ("confirm latency", [_fmt_spread(w.confirm_sec, _fmt_span) for w in columns]),
        (
            "agent success",
            [_fmt_rate(w.success_rate, w.merged, w.merged + w.closed) for w in columns],
        ),
        (
            "  vs agent-output",
            [_fmt_rate(w.agent_success_rate, w.merged, w.merged + w.closed_agent) for w in columns],
        ),
        (
            "rework",
            [
                f"{w.backward_moves} back · {w.done_with_rework}/{len(w.done)} Done"
                if w.backward_moves or w.done
                else "[dim]—[/dim]"
                for w in columns
            ],
        ),
        ("equiv $ / Done (its cycle)", [_fmt_spread(w.cost_per_done, money) for w in columns]),
        ("review findings", [_fmt_findings(w.findings) for w in columns]),
    ]
    for label, cells in rows:
        table.add_row(label, *cells)
    console.print("[bold]factory[/bold] [dim](* = week in progress)[/dim]")
    console.print(table)

    if report.lanes:
        console.print()
        console.print(
            "[bold]cycle time by lane[/bold] [dim]p50 / p85, visits that left a lane[/dim]"
        )
        for lane, values in report.lanes.items():
            console.print(f"  {_inert(lane, 16)} {_fmt_spread(values, _fmt_span)}")
    if report.close_reasons:
        console.print()
        console.print("[bold]closed without merging[/bold] [dim]`ephor work close-reason`[/dim]")
        for reason, count in report.close_reasons.items():
            console.print(f"  {_inert(reason, 16)} {count}")
    for title, groups in (("by reviewer", report.reviewers), ("by label", report.labels)):
        if not groups:
            continue
        console.print()
        console.print(f"[bold]review findings {title}[/bold]")
        grid = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
        headers = ("", "findings", "fixed", "dismissed", "wrong (precision)", "submitted as-is")
        for header in headers:
            grid.add_column(header, no_wrap=True)
        for name, item in groups.items():
            grid.add_row(
                f"  {_inert(name)}",
                f"{item.findings} [dim]({item.blocking} blocking)[/dim]",
                _fmt_rate(item.fixed_rate, item.fixed, item.resolved),
                _fmt_rate(item.dismissed_rate, item.dismissed, item.resolved),
                _fmt_rate(item.wrong_rate, item.wrong, item.resolved),
                _fmt_rate(item.submitted_unchanged_rate, item.submitted, item.gated),
            )
        console.print(grid)
    if report.unmatched:
        console.print()
        console.print(
            "[bold]unmatched review dispositions[/bold] [dim]no finding line to join "
            "(human / bot comments)[/dim]"
        )
        for name, count in report.unmatched.items():
            console.print(f"  {_inert(name, 32)} {count}")
    console.print()
    console.print("[dim]$ is equivalent API cost at list price — not a bill.[/dim]")
    for note in report.notes:
        console.print(f"[yellow]note[/yellow] {_inert(note)}")


def _cmd_work(*, prune: bool) -> int:
    """List work items — the ticket-shaped view of what the fleet is doing."""
    from rich.console import Console
    from rich.table import Table

    from ephor import work_items

    if prune:
        removed = work_items.prune()
        print(f"ephor: pruned {removed} work record(s)")
        return 0

    items = sorted(work_items.load_all().values(), key=lambda w: w.last_seen, reverse=True)
    if not items:
        print("ephor: no work items recorded yet (try `ephor start DR-1234`)", file=sys.stderr)
        return 0

    live = {a.session_id for a in StateManager().scan() if a.status is not AgentStatus.DEAD}
    console = Console(highlight=False)
    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    table.add_column("ticket", no_wrap=True)
    table.add_column("branch", overflow="ellipsis", max_width=32)
    table.add_column("PR", no_wrap=True)
    table.add_column("jira", no_wrap=True)
    table.add_column("sessions", no_wrap=True)
    table.add_column("last seen", style="dim", no_wrap=True)
    for item in items:
        active = sum(1 for sid in item.session_ids if sid in live)
        pr = f"#{item.pr_number} {item.pr_state.lower()}" if item.pr_number else "—"
        table.add_row(
            _inert(item.key),
            _inert(item.branch or "—"),
            pr,
            _inert(item.jira_status or "—"),
            f"{active} live / {len(item.session_ids)}",
            item.last_seen.replace("T", " ").removesuffix("+00:00"),
        )
    console.print(table)
    return 0
