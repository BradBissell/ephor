"""Per-repo worktree setup: the command that makes a fresh worktree runnable.

``git worktree add`` produces a checkout, not a working one. A repo that needs
dependencies installed or files generated before its first test run owns that
procedure; ``ephor start`` should call it rather than re-implement it.

``<config dir>/setup.toml`` maps a repo to a shell command::

    [setup]
    nexus = "npm run worktree:init"          # the checkout's directory name
    "/Users/me/work/api" = "make bootstrap"  # or its absolute path

The command runs in the new worktree after it is created and before the agent
launches, with ``EPHOR_WORKTREE``, ``EPHOR_REPO_ROOT``, ``EPHOR_TICKET`` and
``EPHOR_BRANCH`` exported. It must be safe to run twice. A command that fails
fails the start, and runs again on the next ``ephor start`` for that worktree.

The file is yours or it is ignored: it runs as you, so it must belong to you
and be writable by nobody else. A repo's own files never name a command here,
because a freshly cloned repo is the one input that is not trusted.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

from ephor import config, profiles

SETUP_FILE = "setup.toml"
TIMEOUT_SEC = 900.0
# Written inside the worktree's git dir (never in ``git status``) once setup
# succeeds, so an interrupted or failed setup is retried on the next start
# instead of being skipped because the directory already exists.
MARKER = "ephor-setup-done"
_TAIL_LINES = 15


@dataclass(frozen=True)
class SetupResult:
    ok: bool
    message: str = ""
    ran: bool = False


def setup_path() -> Path:
    return config.config_dir() / SETUP_FILE


def command_for(root: Path, path: Path | None = None) -> tuple[str, str]:
    """``(command, problem)`` for the checkout at ``root``.

    No file, or no entry for this repo, is ``("", "")``: setup is opt-in. A
    file that exists but cannot be trusted or parsed is a ``problem``, never a
    silent skip, because the alternative is a worktree nobody can run.
    """
    target = path or setup_path()
    if not target.exists():
        return "", ""
    if reason := profiles.file_problem(str(target)):
        return "", f"setup file {reason}"
    try:
        data = tomllib.loads(target.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        return "", f"{target}: not valid TOML ({exc})"
    table = data.get("setup", {})
    if not isinstance(table, dict):
        return "", f"{target}: [setup] must be a table of REPO = command"
    for key in (str(root), root.name):
        value = table.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip():
            return "", f"{target}: setup for {key!r} must be a non-empty command string"
        return value.strip(), ""
    return "", ""


def marker_path(worktree: Path) -> Path | None:
    proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["/usr/bin/env", "git", "-C", str(worktree), "rev-parse", "--absolute-git-dir"],
        capture_output=True,
        text=True,
        check=False,
    )
    out = proc.stdout.strip()
    return Path(out) / MARKER if proc.returncode == 0 and out else None


def run(
    root: Path,
    worktree: Path,
    *,
    ticket: str,
    branch: str,
    path: Path | None = None,
) -> SetupResult:
    """Run the repo's setup command in ``worktree`` unless it already succeeded there."""
    command, problem = command_for(root, path)
    if problem:
        return SetupResult(False, problem)
    if not command:
        return SetupResult(True)
    marker = marker_path(worktree)
    if marker is not None and marker.exists():
        return SetupResult(True)

    env = {
        **os.environ,
        "EPHOR_WORKTREE": str(worktree),
        "EPHOR_REPO_ROOT": str(root),
        "EPHOR_TICKET": ticket,
        "EPHOR_BRANCH": branch,
    }
    try:
        proc = subprocess.run(  # noqa: S602 - the command is the user's own, from their 0600 file
            command,
            shell=True,
            cwd=worktree,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SEC,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return SetupResult(False, f"setup `{command}` timed out after {int(TIMEOUT_SEC)}s", True)
    except OSError as exc:
        return SetupResult(False, f"setup `{command}` could not start: {exc}", True)

    if proc.returncode != 0:
        tail = "\n".join((proc.stderr or proc.stdout).strip().splitlines()[-_TAIL_LINES:])
        detail = f":\n{tail}" if tail else ""
        return SetupResult(
            False, f"setup `{command}` failed (exit {proc.returncode}){detail}", True
        )
    if marker is not None:
        # A lost marker only means the next start runs an idempotent setup again.
        with contextlib.suppress(OSError):
            marker.write_text(command + "\n")
    return SetupResult(True, f"ran setup `{command}`", True)
