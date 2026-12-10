"""Starting work, so ephor stops having to guess what the work is.

:mod:`ephor.jira` runs a nine-step inference chain to answer "which ticket is
this session working on", grades each answer's trustworthiness, and draws the
shaky ones in amber. It is good, and it exists because ephor historically had
no way to *know* — it only ever observed sessions other tools had launched.

This module is that other tool. ``ephor start DR-8222`` creates the worktree,
opens a tmux window named for the ticket, exports ``EPHOR_TICKET`` into the
agent's environment so the hook records it as fact, and writes the
:class:`~ephor.work_items.WorkItem` before the agent has run a single turn.
The inference chain does not go away — it still serves every session ephor did
not launch — but it stops being the primary path.

**The single-writer invariant is preserved.** ``docs/architecture.md`` promises
that the hook is the only writer of session state files, and that promise is
what makes the concurrency story simple enough to reason about. Nothing here
writes a session file. The launcher writes *work* records, whose only writer is
ephor itself, and hands the ticket to the agent through the environment —
where the hook picks it up on the first event and records it the way it records
everything else.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import subprocess
import urllib.parse
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from ephor import eventlog, gitinfo, setup_hook, work_items
from ephor.providers import get_provider

_TIMEOUT_SEC = 20.0
_TICKET_RE = re.compile(r"^[A-Z][A-Z0-9]{1,9}-\d{1,7}$")
# tmux reads ``:`` and ``.`` inside a target as window/pane separators, so a
# session name carrying either would silently address something else.
_TMUX_SESSION_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_@+=-]{0,63}")
# The hook admits only these characters to a session id; the first may not
# be "-", which the agent CLI would read as an option.
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*")


@dataclass(frozen=True)
class StartResult:
    """What ``ephor start`` did, or why it did not."""

    ok: bool
    message: str
    worktree: str = ""
    branch: str = ""
    window: str = ""
    # tmux pane id (``%12``) of the window's only pane. The flows tick keeps
    # it on the run record so a later tick can tell "launched and running"
    # from "claimed and never got a pane".
    pane: str = ""


def _run(args: list[str], cwd: str | None = None) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            args,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def normalize_ticket(raw: str) -> str | None:
    """Uppercased ticket key, or None when ``raw`` is not shaped like one."""
    key = (raw or "").strip().upper()
    return key if _TICKET_RE.match(key) else None


def slugify(text: str, limit: int = 40) -> str:
    """Branch-safe slug of ``text`` — lowercase, hyphens, no leading dash."""
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", text or "").strip("-").lower()
    return slug[:limit].strip("-")


def branch_name(ticket: str, title: str = "") -> str:
    """Conventional branch for a ticket: ``DR-8222`` or ``DR-8222-add-retry``."""
    slug = slugify(title)
    return f"{ticket}-{slug}" if slug else ticket


def worktree_path(repo_root: Path, ticket: str) -> Path:
    """Where a ticket's worktree goes: a sibling of the repo, named for the key.

    Sibling rather than nested, because a worktree inside the repo it came
    from is a directory git has to be told to ignore in every tool that walks
    the tree — and one of those tools is always the coding agent.

    ``$EPHOR_WORKTREE_ROOT`` overrides the parent directory for anyone whose
    checkouts are not organised this way.
    """
    override = os.environ.get("EPHOR_WORKTREE_ROOT")
    parent = Path(override).expanduser() if override else repo_root.parent
    return parent / f"{repo_root.name}-{ticket}"


def repo_root(cwd: str | Path | None = None) -> Path | None:
    """The git repo containing ``cwd`` (default: the process's own cwd)."""
    root = gitinfo.worktree_of(str(cwd) if cwd else os.getcwd())
    return Path(root) if root else None


def fetch_base(root: Path, base: str) -> bool:
    """Fetch the remote tip ``base`` names, so branching off it is not stale.

    This is the difference between a PR whose diff is the ticket and a PR
    whose diff is the ticket plus three weeks of other people's commits.
    ``origin/main`` in a checkout that has not fetched today points at
    whatever main was the last time it did, and ``git worktree add`` will
    branch off that quite happily.

    A local ref (``HEAD``, a branch name, a sha) has nothing to fetch and is
    not an error. Neither is an offline fetch — the caller verifies where the
    branch actually landed, which is the check that matters.
    """
    remote, _, ref = base.partition("/")
    if not ref or remote not in _remotes(root):
        return False
    _run(["/usr/bin/env", "git", "-C", str(root), "fetch", remote, ref])
    return True


# What a flow branches off when the repo will not say. The same default
# ``ephor start`` has always used.
FALLBACK_BASE = "origin/main"


def default_base(root: Path) -> str:
    """The remote default branch of the repo at ``root``, as ``origin/<name>``.

    A flow that creates a worktree has nobody at the keyboard to pass
    ``--base``, and a repo whose trunk is ``master`` or ``develop`` has an
    ``origin/main`` that is stale or missing — the worktree would be rooted
    on the wrong history, or refused. ``origin/HEAD`` is what the clone
    recorded as the default branch; when it was never set (a repo created
    with ``git init`` and a remote added later), an ``origin/main`` or
    ``origin/master`` that exists is next, and :data:`FALLBACK_BASE` last.
    Local git only: nothing is fetched here.
    """
    git = ["/usr/bin/env", "git", "-C", str(root)]
    code, out, _ = _run([*git, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"])
    name = out.strip()
    if code == 0 and name.startswith("origin/") and name != "origin/HEAD":
        return name
    for candidate in ("origin/main", "origin/master"):
        code, _, _ = _run([*git, "rev-parse", "--verify", "--quiet", f"refs/remotes/{candidate}"])
        if code == 0:
            return candidate
    return FALLBACK_BASE


def _remotes(root: Path) -> set[str]:
    code, out, _ = _run(["/usr/bin/env", "git", "-C", str(root), "remote"])
    if code != 0:
        return set()
    return {line.strip() for line in out.splitlines() if line.strip()}


def _rev(root: Path, ref: str) -> str:
    code, out, _ = _run(["/usr/bin/env", "git", "-C", str(root), "rev-parse", ref])
    return out.strip() if code == 0 else ""


def branch_exists(root: Path, branch: str) -> bool:
    code, _, _ = _run(
        ["/usr/bin/env", "git", "-C", str(root), "rev-parse", "--verify", f"refs/heads/{branch}"]
    )
    return code == 0


def valid_branch(name: str) -> bool:
    """Whether ``name`` is a legal local branch name (``git check-ref-format --branch``).

    Used for an explicit ``--branch``, which comes from a caller's own naming
    rule (``<user-id>/<ticket>``) rather than from :func:`branch_name`, so git
    gets to say whether it is usable before a worktree is made around it.
    """
    if not name or name.startswith("-"):
        return False
    code, _, _ = _run(["/usr/bin/env", "git", "check-ref-format", "--branch", name])
    return code == 0


def ensure_worktree(
    root: Path,
    ticket: str,
    *,
    title: str = "",
    base: str = "origin/main",
    branch: str = "",
) -> tuple[Path | None, str]:
    """Create (or reuse) the worktree for ``ticket``. Returns (path, message).

    ``branch`` overrides the generated name (for a team whose branches must look
    like ``<user-id>/<ticket>``); ``title`` is then not used for the branch.

    Reuse is the common case on a second ``ephor start`` for the same ticket —
    a resumed chunk of work belongs in the tree that already holds its commits,
    not in a fresh one branched off today's trunk.

    Three things happen in a deliberate order, and each one exists because
    skipping it produces a PR nobody wants to review:

    1. **Fetch the base** before branching, so ``origin/main`` means today's
       main rather than the last time this checkout synced.
    2. **Never reset an existing branch.** An abandoned branch from a previous
       attempt may hold commits that were never pushed; adopting it is
       recoverable, resetting it onto the base is not.
    3. **Verify where the branch landed.** If HEAD is not the base, say so and
       refuse, rather than handing back a worktree rooted somewhere else.
    """
    target = worktree_path(root, ticket)
    if target.is_dir():
        note = ""
        if branch:
            code, current, _ = _run(
                ["/usr/bin/env", "git", "-C", str(target), "rev-parse", "--abbrev-ref", "HEAD"]
            )
            if code == 0 and current != branch:
                note = f" (on {current!r}, not the requested {branch!r})"
        return target, f"reusing existing worktree {target}{note}"

    # An explicit branch is the caller's naming rule and wins over the ticket
    # key and title; without one, the conventional ``DR-8222[-slug]``.
    if branch:
        if not valid_branch(branch):
            return None, f"{branch!r} is not a valid branch name"
    else:
        branch = branch_name(ticket, title)
    fetched = fetch_base(root, base)
    base_sha = _rev(root, base)
    if not base_sha:
        return None, f"base ref {base!r} does not resolve — is it fetched, and spelled right?"

    if branch_exists(root, branch):
        # Adopt it. The branch may carry unpushed commits from an earlier
        # attempt, and `-B` would silently throw them away.
        code, _, err = _run(
            ["/usr/bin/env", "git", "-C", str(root), "worktree", "add", str(target), branch]
        )
        if code != 0:
            return None, f"git worktree add failed: {err or 'unknown error'}"
        return target, f"created worktree {target} on the existing branch {branch}"

    code, _, err = _run(
        [
            "/usr/bin/env",
            "git",
            "-C",
            str(root),
            "worktree",
            "add",
            "-b",
            branch,
            str(target),
            base,
        ]
    )
    if code != 0:
        return None, f"git worktree add failed: {err or 'unknown error'}"

    head = _rev(target, "HEAD")
    if head and head != base_sha:
        return None, (
            f"worktree {target} is on {head[:8]}, not {base} ({base_sha[:8]}) — "
            "refusing a branch rooted on the wrong base"
        )
    note = "" if fetched else " (local base, nothing to fetch)"
    return target, f"created worktree {target} on {branch} @ {base_sha[:8]}{note}"


def env_link_paths() -> tuple[str, ...]:
    """Extra repo-relative paths to symlink into a new worktree.

    The top-level ``.env*`` glob covers a single-package repo and nothing
    else. A monorepo keeps its environment files next to the applications
    that read them — ``applications/api/.env``, ``applications/ui/.env`` —
    and a worktree missing those fails on the agent's first test run, which
    is a slow and confusing way to find out.

    ``$EPHOR_ENV_LINKS`` is a comma-separated list of those paths.
    """
    raw = os.environ.get("EPHOR_ENV_LINKS") or ""
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def link_env_files(root: Path, target: Path) -> int:
    """Symlink the repo's environment files into a new worktree.

    A fresh worktree has no untracked files, which means no ``.env`` — and an
    agent whose first action is to run the test suite discovers that the slow
    way. Symlinks rather than copies so a later edit to the real file is
    picked up by every worktree at once.

    Covers the top-level ``.env*`` glob plus whatever :func:`env_link_paths`
    names. Returns how many links were made; already-present destinations are
    left alone, so a second call adds nothing.
    """
    sources: list[tuple[Path, Path]] = []
    with contextlib.suppress(OSError):
        sources.extend((p, target / p.name) for p in root.glob(".env*") if p.is_file())
    for relative in env_link_paths():
        # A path that climbs out of the repo is a configuration mistake, not
        # an instruction to link something outside it.
        if relative.startswith("/") or ".." in Path(relative).parts:
            continue
        source = root / relative
        if source.is_file():
            sources.append((source, target / relative))

    linked = 0
    for source, destination in sources:
        if destination.exists() or destination.is_symlink():
            continue
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.symlink_to(source)
        except OSError:
            continue
        linked += 1
    return linked


def tmux_literal(value: str) -> str:
    """``value`` escaped so tmux reads it literally where it expands formats.

    ``new-window`` runs its ``-n`` name and ``-c`` directory through the
    format expander, and in a format ``#(cmd)`` *runs* ``cmd`` — so a
    repository directory named ``#(curl … | sh)`` would execute on ``ephor
    start`` or ``ephor resume``, before any agent (or sandbox) exists. ``##``
    is tmux's escape for a literal ``#``.
    """
    return value.replace("#", "##")


def valid_tmux_session(name: str) -> bool:
    """True when ``name`` is usable as ``-t <name>:`` without tmux misreading it."""
    return bool(_TMUX_SESSION_RE.fullmatch(name or ""))


def open_window(
    name: str,
    cwd: Path,
    command: str,
    env: dict[str, str],
    *,
    detached: bool = False,
    target_session: str = "",
) -> tuple[str | None, str, str]:
    """Open a tmux window running ``command`` in ``cwd``.

    Returns ``(window id, pane id, message)``; the ids are None/"" on failure.

    The environment is applied with ``env`` inside the window's own shell
    rather than inherited from ephor's process, because the point is to set
    ``EPHOR_TICKET`` for the *agent*, and ephor may itself have been started
    from a session that has one.

    ``detached`` (``-d``) opens the window without switching to it. An
    operator who typed ``ephor start`` wants to land in the new window; a
    flow launching in the background must not yank them out of whatever pane
    they are typing in. ``target_session`` (``-t <name>:``) puts the window in
    a named session instead of the current one, which is also the only way a
    launch from outside tmux (a systemd timer) has anywhere to go. It is
    passed as ``=<name>:`` because tmux otherwise falls back to a prefix or
    pattern match: with ``flows`` gone but ``flows-old`` open, the window
    would land in ``flows-old`` instead of failing. :func:`valid_tmux_session`
    forbids a leading ``=``, so the prefix never doubles up.
    """
    if target_session and not valid_tmux_session(target_session):
        return None, "", f"invalid tmux session name {target_session!r}"
    prefix = " ".join(f"{k}={shlex.quote(v)}" for k, v in sorted(env.items()))
    full = f"exec env {prefix} {command}" if prefix else f"exec {command}"
    args = [
        "/usr/bin/env",
        "tmux",
        "new-window",
        "-P",
        "-F",
        "#{window_id} #{pane_id} #{session_name}:#{window_index}",
    ]
    if detached:
        args.append("-d")
    if target_session:
        args.extend(["-t", f"={target_session}:"])
    # Both are format-expanded by tmux (see tmux_literal); the command is not.
    args.extend(["-n", tmux_literal(name), "-c", tmux_literal(str(cwd)), full])
    code, out, err = _run(args)
    if code != 0:
        return None, "", f"tmux new-window failed: {err or 'unknown error'}"
    window, _, rest = out.strip().partition(" ")
    if not window:
        return None, "", "tmux new-window printed no window id"
    pane, _, where = rest.partition(" ")
    # Name the session: a dashboard running outside tmux opens the window in
    # whichever session tmux picks, and "@34" alone does not say where to look.
    return window, pane.strip(), f"opened tmux window {where.strip() or window}"


# --- OpenTelemetry attribution ------------------------------------------------
#
# Claude Code (and anything else built on an OTel SDK) reads extra resource
# attributes from OTEL_RESOURCE_ATTRIBUTES and stamps them on every metric and
# event it exports. ephor never turns telemetry on — that is the user's
# CLAUDE_CODE_ENABLE_TELEMETRY plus their exporter settings — but when it is
# on, an agent ephor launched carries the ticket (and the flow run) it was
# launched for, which is what turns the collector's token counts into cost
# per ticket without any join on ephor's side.

OTEL_ATTRS_ENV = "OTEL_RESOURCE_ATTRIBUTES"
# Our keys live under one prefix, so an inherited value can be cleaned of a
# parent launch's attributes (an `ephor start` run from inside an agent that
# ephor itself started) without touching anybody else's.
_OTEL_PREFIX = "ephor."
# W3C baggage-octet: printable ASCII except space, '"', ',', ';' and '\'.
# '%' and '=' are encoded too, so a value always decodes back unambiguously.
_OTEL_SAFE = "".join(
    chr(c) for c in range(0x21, 0x7F) if chr(c) not in {'"', ",", ";", "\\", "%", "="}
)


def otel_escape(value: str) -> str:
    """``value`` percent-encoded the way the OTel spec asks of a resource attribute value."""
    return urllib.parse.quote(value, safe=_OTEL_SAFE)


def otel_resource_attributes(
    *, ticket: str, run_id: str = "", flow: str = "", existing: str | None = None
) -> str:
    """``OTEL_RESOURCE_ATTRIBUTES`` for an agent ephor launches: what it had, plus ours.

    ``existing`` defaults to ephor's own environment — the closest thing
    to what the new window would otherwise inherit. Its entries are kept in
    order, except ``ephor.*`` ones, which describe some *other* launch (an
    ``ephor start`` run from inside an ephor-launched agent inherits that
    agent's) and would make two ``ephor.ticket`` keys. "" when there is
    nothing to say.
    """
    raw = os.environ.get(OTEL_ATTRS_ENV, "") if existing is None else existing
    kept = [
        entry.strip()
        for entry in raw.split(",")
        if entry.strip() and not entry.split("=", 1)[0].strip().startswith(_OTEL_PREFIX)
    ]
    ours = [
        f"{_OTEL_PREFIX}{key}={otel_escape(value)}"
        for key, value in (("ticket", ticket), ("run_id", run_id), ("flow", flow))
        if value
    ]
    if not ours:
        return raw
    return ",".join([*kept, *ours])


def _otel_env(ticket: str, run_id: str = "", flow: str = "") -> dict[str, str]:
    value = otel_resource_attributes(ticket=ticket, run_id=run_id, flow=flow)
    return {OTEL_ATTRS_ENV: value} if value and (ticket or run_id or flow) else {}


# --- MCP profiles -------------------------------------------------------------
#
# An autonomous agent does not need every MCP server the interactive one has.
# A profile is a Claude Code --mcp-config file; --strict-mcp-config makes it
# the *only* source of servers, and ENABLE_CLAUDEAI_MCP_SERVERS=false keeps
# the claude.ai connectors out too. Claude only: other agents have no such
# flags, and callers warn rather than pass them something they would reject.

MCP_PROVIDERS = frozenset({"claude"})
# Where a launch tells the hook which settings files it merged (a JSON list),
# so the session's state file carries them for resume.
SETTINGS_ENV = "EPHOR_SETTINGS_PROFILES"


def supports_mcp_config(provider: str) -> bool:
    """True when ``provider`` takes ``--strict-mcp-config --mcp-config``."""
    return provider in MCP_PROVIDERS


# Settings profiles (--settings): Claude Code only, like MCP profiles. See
# ephor.profiles for how several files become the one value claude takes.
SETTINGS_PROVIDERS = frozenset({"claude"})


def supports_settings(provider: str) -> bool:
    """True when ``provider`` takes ``--settings``."""
    return provider in SETTINGS_PROVIDERS


def agent_invocation(
    provider: str,
    *,
    ticket: str,
    prompt: str = "",
    run_id: str = "",
    flow: str = "",
    mcp_config: str = "",
    settings: Sequence[str] = (),
) -> tuple[str, dict[str, str]]:
    """The command line and environment that launch ``provider`` on ``ticket``.

    Shared by :func:`start` and by callers that open an agent window without
    a worktree (a flow running in a repo root), so there is one place that
    decides how a prompt is quoted and which variables the hook will read.
    Raises KeyError for an unknown provider, like :func:`get_provider`.

    The environment also carries ``OTEL_RESOURCE_ATTRIBUTES`` with the
    ticket (and the flow run, for a flow), appended to whatever ephor's own
    environment had. ``mcp_config`` (a path) narrows a claude agent to that
    MCP profile and is ignored for every other provider — callers that let
    a user ask for it say so. The prompt goes *before* the MCP flags:
    ``--mcp-config`` takes any number of values and would swallow it.

    ``settings`` (paths) are merged into one ``--settings '<json>'`` for
    claude, also after the prompt, and ignored for every other provider.
    Raises ValueError when one of them is missing, unsafe or not JSON — a
    profile is never silently dropped.
    """
    agent = get_provider(provider)
    command = f"{agent.binary} {shlex.quote(prompt)}" if prompt else agent.binary
    return _with_launch_env(agent.name, command, ticket, run_id, flow, mcp_config, settings)


def _with_launch_env(
    provider: str,
    command: str,
    ticket: str,
    run_id: str,
    flow: str,
    mcp_config: str,
    settings: Sequence[str] = (),
) -> tuple[str, dict[str, str]]:
    """``command`` with the MCP flags appended, and the environment of a launch.

    The run, flow and MCP profile also go into the environment as
    ``EPHOR_FLOW_RUN`` / ``EPHOR_FLOW`` / ``EPHOR_MCP_CONFIG``: the hook writes
    them into the session's state file, which is how :func:`resume` later
    starts the session the way it was launched. The command starts with
    :func:`env_drop_prefix`, so the agent never inherits ephor's tokens.
    """
    env = {"EPHOR_PROVIDER": provider}
    if ticket:
        env["EPHOR_TICKET"] = ticket
    if run_id:
        env["EPHOR_FLOW_RUN"] = run_id
    if flow:
        env["EPHOR_FLOW"] = flow
    env.update(_otel_env(ticket, run_id, flow))
    if settings and supports_settings(provider):
        from ephor import profiles

        merged, problem = profiles.settings_json(settings)
        if problem:
            raise ValueError(problem)
        # Before the MCP flags, which take any number of values.
        command = f"{command} --settings {shlex.quote(merged)}"
        paths = [str(Path(p).expanduser()) for p in settings]
        env[SETTINGS_ENV] = json.dumps(paths, separators=(",", ":"))
    if mcp_config and supports_mcp_config(provider):
        path = str(Path(mcp_config).expanduser())
        command = f"{command} --strict-mcp-config --mcp-config {shlex.quote(path)}"
        env["ENABLE_CLAUDEAI_MCP_SERVERS"] = "false"
        env["EPHOR_MCP_CONFIG"] = path
    return f"{env_drop_prefix()}{command}", env


# --- secrets the agent does not get --------------------------------------------
#
# An agent window inherits the tmux server's global environment, which holds
# whatever the shell that started tmux exported — typically the Jira token
# ephor's own Jira reads use. The agent has no business with it (and anything
# that prompt-injects the agent would have it too), so every agent launch
# unsets these. `command =` flows and `ephor start --no-agent` shells are
# yours, not an agent's, and keep them.

DEFAULT_ENV_DROP: tuple[str, ...] = (
    "EPHOR_JIRA_TOKEN",
    "JIRA_API_TOKEN",
    "ATLASSIAN_API_TOKEN",
    "CONFLUENCE_API_TOKEN",
    "EPHOR_NOTIFY_TOKEN",
    "EPHOR_NOTIFY_URL",
)


def agent_env_drop() -> tuple[str, ...]:
    """The variables an agent launch unsets: the defaults plus ``[flows] env_drop``."""
    from ephor import board  # board imports this module

    extra: tuple[str, ...] = ()
    config = board.load()
    if config is not None:
        extra = config.flows.env_drop
    return tuple(dict.fromkeys((*DEFAULT_ENV_DROP, *extra)))


def env_drop_prefix() -> str:
    """``env -u NAME …`` (with a trailing space) for the front of an agent command.

    Inside the window's ``exec env K=V …``, so the agent process starts
    without them whatever tmux's global environment holds.
    """
    names = agent_env_drop()
    if not names:
        return ""
    return "env " + " ".join(f"-u {shlex.quote(n)}" for n in names) + " "


def start(
    ticket_raw: str,
    *,
    title: str = "",
    provider: str = "claude",
    base: str = "origin/main",
    cwd: str | Path | None = None,
    prompt: str = "",
    window_name: str = "",
    launch_agent: bool = True,
    dry_run: bool = False,
    detached: bool = False,
    target_session: str = "",
    extra_env: dict[str, str] | None = None,
    mcp_config: str = "",
    flow: str = "",
    settings: Sequence[str] = (),
    branch: str = "",
    run_setup: bool = True,
) -> StartResult:
    """Create the worktree, open the window, launch the agent, record the work.

    ``launch_agent=False`` opens the window on a plain shell instead. That is
    what an operator wants when they are going to drive the work themselves
    in this pane and just need somewhere to run a dev server and tail logs.

    ``detached`` and ``target_session`` pass through to :func:`open_window`;
    both default to the interactive behaviour ``ephor start`` has always had.
    ``extra_env`` is added to the window's environment — the flows tick uses
    it to hand an agent its run id and payload file, and the run id (with
    ``flow``, the flow that made it) also goes into the agent's OTel
    resource attributes. ``mcp_config`` and ``settings`` are
    :func:`agent_invocation`'s; a settings file that cannot be used fails the
    start before any worktree is made. ``branch`` names the new branch
    explicitly instead of ``<TICKET>[-slug]``; an invalid name fails the start
    before any worktree is made. ``run_setup=False`` skips the repo's
    :mod:`ephor.setup_hook` command (``setup.toml``); a failing setup command
    fails the start with the worktree left in place, and runs again next time.
    """
    ticket = normalize_ticket(ticket_raw)
    if ticket is None:
        return StartResult(False, f"{ticket_raw!r} is not a ticket key (expected e.g. DR-8222)")

    root = repo_root(cwd)
    if root is None:
        return StartResult(
            False, "not inside a git repository — run from a checkout, or cd into one"
        )

    try:
        agent = get_provider(provider)
    except (KeyError, ValueError):
        return StartResult(False, f"unknown provider {provider!r}")

    if launch_agent and settings and supports_settings(agent.name):
        from ephor import profiles

        _, problem = profiles.settings_json(settings)
        if problem:
            return StartResult(False, problem)

    if branch and not valid_branch(branch):
        return StartResult(False, f"{branch!r} is not a valid branch name")
    planned_branch = branch or branch_name(ticket, title)

    if dry_run:
        planned = worktree_path(root, ticket)
        what = agent.binary if launch_agent else "a shell"
        setup_cmd, _ = setup_hook.command_for(root) if run_setup else ("", "")
        setup_note = f", run `{setup_cmd}`" if setup_cmd else ""
        return StartResult(
            True,
            f"would create {planned} on {planned_branch}{setup_note} and run {what}",
            worktree=str(planned),
            branch=planned_branch,
        )

    target, message = ensure_worktree(root, ticket, title=title, base=base, branch=branch)
    if target is None:
        return StartResult(False, message)
    # Setup first: a repo's own provisioning may copy env files itself, and
    # link_env_files leaves any destination that already exists alone.
    if run_setup:
        setup = setup_hook.run(root, target, ticket=ticket, branch=branch or planned_branch)
        if not setup.ok:
            return StartResult(False, setup.message, worktree=str(target))
        if setup.ran:
            message = f"{message}; {setup.message}"
    link_env_files(root, target)

    flow_run = (extra_env or {}).get("EPHOR_FLOW_RUN", "")
    if launch_agent:
        try:
            command, env = agent_invocation(
                agent.name,
                ticket=ticket,
                prompt=prompt,
                run_id=flow_run,
                flow=flow,
                mcp_config=mcp_config,
                settings=settings,
            )
        except ValueError as exc:  # a settings file changed under us
            return StartResult(False, str(exc), worktree=str(target))
    else:
        # A login shell, so the operator lands in their normal environment
        # with EPHOR_TICKET (and the OTel attribution) already exported for
        # whatever they start by hand.
        command = os.environ.get("SHELL") or "/bin/sh"
        env = {"EPHOR_TICKET": ticket, **_otel_env(ticket)}
    if extra_env:
        env = {**extra_env, **env}
    window, pane, window_message = open_window(
        window_name or ticket,
        target,
        command,
        env,
        detached=detached,
        target_session=target_session,
    )
    if window is None:
        return StartResult(False, window_message, worktree=str(target))

    context = gitinfo.context(target, use_cache=False)
    work_items.record(
        ticket,
        repo=root.name,
        branch=context.branch or planned_branch,
        worktree=str(target),
        confirmed=True,
    )
    # A flow's launch carries its run id, so a later tick that lost the
    # launched write can still find the agent this attempt started.
    eventlog.append(
        eventlog.EventKind.SESSION_STARTED,
        ticket=ticket,
        detail=f"{agent.display_name} in {target.name}",
        provider=agent.name,
        worktree=str(target),
        **({"run_id": flow_run} if flow_run else {}),
    )
    return StartResult(
        True,
        f"{message}; {window_message}",
        worktree=str(target),
        branch=context.branch or planned_branch,
        window=window,
        pane=pane,
    )


def open_agent(
    ticket_raw: str,
    cwd: str | Path,
    *,
    provider: str = "claude",
    prompt: str = "",
) -> StartResult:
    """Open an agent on ``ticket`` in ``cwd`` as it is — no worktree is created.

    For a session that starts by looking at a ticket (``N`` on a ticket row
    with a start_prompt): it runs in the ticket's existing worktree, or the
    repo root when it has none, and makes the worktree itself (``ephor
    start``) only if the work turns out to need one. A peek at somebody
    else's PR leaves no branch behind.
    """
    ticket = normalize_ticket(ticket_raw)
    if ticket is None:
        return StartResult(False, f"{ticket_raw!r} is not a ticket key (expected e.g. DR-8222)")
    target = Path(cwd).expanduser()
    if not target.is_dir():
        return StartResult(False, f"{target} does not exist")
    try:
        command, env = agent_invocation(provider, ticket=ticket, prompt=prompt)
    except (KeyError, ValueError):
        return StartResult(False, f"unknown provider {provider!r}")
    window, pane, message = open_window(ticket, target, command, env)
    if window is None:
        return StartResult(False, message, worktree=str(target))
    eventlog.append(
        eventlog.EventKind.SESSION_STARTED,
        ticket=ticket,
        detail=f"{get_provider(provider).display_name} in {target.name}",
        provider=get_provider(provider).name,
        worktree=str(target),
    )
    return StartResult(True, message, worktree=str(target), window=window, pane=pane)


def resume(
    session_id: str,
    *,
    provider: str,
    cwd: str,
    ticket: str = "",
    name: str = "",
    mcp_config: str = "",
    run_id: str = "",
    flow: str = "",
    trusted_profiles: Iterable[str] = (),
    settings: Sequence[str] = (),
) -> StartResult:
    """Reopen a finished session in a new tmux window, in its original cwd.

    Every provider that can resume takes the session id behind a flag it
    already declares in :mod:`ephor.providers`; the ones that cannot are told
    so plainly rather than launched into a fresh, confusingly-empty session.

    ``mcp_config``, ``run_id`` and ``flow`` are what the session was launched
    with (its state file keeps them): a session launched on an MCP profile
    resumes on it — never widened to every server — and keeps its OTel tags.
    A profile that is gone refuses the resume rather than drop it.

    The state file is writable by the agent it describes, so the profile is
    replayed only when it is one ``board.toml`` names now or one the caller
    passes in ``trusted_profiles`` (``ephor resume --mcp-config``), and only
    when it passes :func:`ephor.profiles.file_problem`. The session and run
    ids must have their usual shapes; a session id starting with ``-`` would
    reach the agent CLI as an option.
    """
    try:
        agent = get_provider(provider)
    except (KeyError, ValueError):
        return StartResult(False, f"unknown provider {provider!r}")
    if not agent.resume_flags:
        return StartResult(False, f"{agent.display_name} has no resume flag — start a new session")
    target = Path(cwd).expanduser()
    if not target.is_dir():
        return StartResult(False, f"{cwd} no longer exists")

    # Everything below comes from the session's state file, which the agent
    # itself can write: each value is a claim to check, not a fact.
    if not _SESSION_ID_RE.fullmatch(session_id or ""):
        return StartResult(False, f"refusing to resume: {session_id!r} is not a session id")
    if run_id:
        from ephor.flows.runs import valid_run_id

        if not valid_run_id(run_id):
            return StartResult(False, f"refusing to resume: {run_id!r} is not a flow run id")
    from ephor import profiles

    allowed = profiles.configured() | set(trusted_profiles)
    if mcp_config and supports_mcp_config(agent.name):
        problem = profiles.resume_problem(mcp_config, allowed)
        if problem:
            return StartResult(
                False,
                f"refusing to resume: the session was launched on MCP profile {mcp_config}, "
                f"but {problem}",
            )
    if settings and supports_settings(agent.name):
        for path in settings:
            problem = profiles.resume_problem(path, allowed | {profiles.SANDBOX_PROFILE})
            if problem:
                return StartResult(
                    False,
                    f"refusing to resume: the session was launched with settings {path}, "
                    f"but {problem}",
                )

    try:
        command, env = _with_launch_env(
            agent.name,
            f"{agent.binary} {agent.resume_flags[0]} {shlex.quote(session_id)}",
            ticket,
            run_id,
            flow,
            mcp_config,
            settings,
        )
    except ValueError as exc:
        return StartResult(False, f"refusing to resume: {exc}")
    window, pane, message = open_window(name or ticket or agent.name, target, command, env)
    if window is None:
        return StartResult(False, message, worktree=str(target))
    eventlog.append(
        eventlog.EventKind.SESSION_STARTED,
        session_id=session_id,
        ticket=ticket,
        detail=f"resumed {agent.display_name}",
        provider=agent.name,
    )
    return StartResult(
        True,
        f"resumed {session_id[:8]} — {message}",
        worktree=str(target),
        window=window,
        pane=pane,
    )
