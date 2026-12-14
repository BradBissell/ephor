"""The hook handler on a system without util-linux (macOS).

macOS ships no `flock(1)`, no `/proc`, a BSD `date` that prints `%3N`
literally and a BSD `stat` without `-c`. These tests run the real handler
against a PATH built without the tools in question, so the fallbacks are
exercised on Linux too. The handler resets PATH itself (a hijack defence), so
each test runs a copy whose PATH line points at the constructed bin dir.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from ephor.config import hook_handler_path

HANDLER = hook_handler_path()
_PATH_LINE = re.compile(r'^PATH="[^"]*"$', re.MULTILINE)

pytestmark = pytest.mark.skipif(
    not (shutil.which("bash") and shutil.which("jq")), reason="requires bash + jq"
)


def _bin_without(dest: Path, missing: set[str]) -> Path:
    """A bin dir linking every executable on the usual PATH except `missing`."""
    dest.mkdir()
    for d in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"):
        if not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d)):
            if name in missing or (dest / name).exists():
                continue
            src = os.path.join(d, name)
            if os.path.isfile(src) and os.access(src, os.X_OK):
                (dest / name).symlink_to(src)
    for name in missing:
        assert not (dest / name).exists()
    return dest


def _handler_with_path(tmp_path: Path, bin_dir: Path) -> Path:
    text = HANDLER.read_text()
    assert len(_PATH_LINE.findall(text)) == 1, "handler must reset PATH on exactly one line"
    copy = tmp_path / "event_handler.sh"
    copy.write_text(_PATH_LINE.sub(f'PATH="{bin_dir}"', text))
    return copy


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "EPHOR_STATE_DIR": str(tmp_path / "sessions"),
        "EPHOR_PENDING_DIR": str(tmp_path / "pending"),
        "EPHOR_LOCK_DIR": str(tmp_path / "locks"),
        "EPHOR_SPEECH_LOG": str(tmp_path / "speech.jsonl"),
    }


def _fire(handler: Path, payload: dict[str, object], env: dict[str, str]) -> None:
    proc = subprocess.run(
        ["bash", str(handler)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def _state(env: dict[str, str], sid: str) -> dict[str, object]:
    path = Path(env["EPHOR_STATE_DIR"]) / f"{sid}.json"
    assert path.is_file(), f"no state file for {sid}"
    data: dict[str, object] = json.loads(path.read_text())
    return data


# Which lock each "missing" set leaves the handler: perl's flock(2), or the
# O_EXCL pid file.
_NO_FLOCK = {"flock"}
_NO_FLOCK_NO_PERL = {"flock", "perl"}


@pytest.mark.parametrize("missing", [_NO_FLOCK, _NO_FLOCK_NO_PERL], ids=["perl", "pidfile"])
def test_event_reaches_state_file_without_flock(
    tmp_path: Path, env: dict[str, str], missing: set[str]
) -> None:
    if "perl" not in missing and not shutil.which("perl"):
        pytest.skip("perl not installed")
    handler = _handler_with_path(tmp_path, _bin_without(tmp_path / "bin", missing))
    sid = "portable-1"
    _fire(handler, {"session_id": sid, "hook_event_name": "SessionStart", "cwd": "/w/p"}, env)
    _fire(handler, {"session_id": sid, "hook_event_name": "PreToolUse", "cwd": "/w/p"}, env)
    state = _state(env, sid)
    assert state["status"] == "WORKING"
    assert state["tool_count"] == 1
    assert state["last_event_seq"] == 2
    # A pid-file lock is released on exit, so the next event isn't kept waiting.
    assert not (Path(env["EPHOR_LOCK_DIR"]) / f"{sid}.lock.pid").exists()


@pytest.mark.parametrize("missing", [_NO_FLOCK, _NO_FLOCK_NO_PERL], ids=["perl", "pidfile"])
def test_fallback_locks_serialise_concurrent_events(
    tmp_path: Path, env: dict[str, str], missing: set[str]
) -> None:
    if "perl" not in missing and not shutil.which("perl"):
        pytest.skip("perl not installed")
    handler = _handler_with_path(tmp_path, _bin_without(tmp_path / "bin", missing))
    sid = "portable-concurrent"
    payload = json.dumps({"session_id": sid, "hook_event_name": "PreToolUse", "cwd": "/w/x"})
    procs = []
    for _ in range(10):
        p = subprocess.Popen(
            ["bash", str(handler)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert p.stdin is not None
        p.stdin.write(payload)
        p.stdin.close()
        procs.append(p)
    for p in procs:
        p.wait(timeout=15)
        assert p.returncode == 0
    state = _state(env, sid)
    assert state["tool_count"] == 10
    assert state["last_event_seq"] == 10


def test_stale_pid_lock_of_a_dead_holder_is_taken_over(tmp_path: Path, env: dict[str, str]) -> None:
    handler = _handler_with_path(tmp_path, _bin_without(tmp_path / "bin", _NO_FLOCK_NO_PERL))
    sid = "portable-stale"
    stale = Path(env["EPHOR_LOCK_DIR"]) / f"{sid}.lock.pid"
    stale.parent.mkdir(parents=True)
    # A pid that is not running: a holder killed before it could clean up.
    dead = subprocess.Popen(["true"])
    dead.wait()
    stale.write_text(str(dead.pid))
    started = time.monotonic()
    _fire(handler, {"session_id": sid, "hook_event_name": "SessionStart", "cwd": "/w/p"}, env)
    assert time.monotonic() - started < 2, "a dead holder's lock must not be waited out"
    assert _state(env, sid)["status"] == "IDLE"
    assert not stale.exists()


def test_live_pid_lock_holder_is_waited_for_then_fails_open(
    tmp_path: Path, env: dict[str, str]
) -> None:
    handler = _handler_with_path(tmp_path, _bin_without(tmp_path / "bin", _NO_FLOCK_NO_PERL))
    sid = "portable-busy"
    held = Path(env["EPHOR_LOCK_DIR"]) / f"{sid}.lock.pid"
    held.parent.mkdir(parents=True)
    held.write_text(str(os.getpid()))  # alive for the whole test
    _fire(handler, {"session_id": sid, "hook_event_name": "SessionStart", "cwd": "/w/p"}, env)
    assert not (Path(env["EPHOR_STATE_DIR"]) / f"{sid}.json").exists()
    assert held.exists(), "someone else's lock is never removed"


@pytest.mark.parametrize("missing", [_NO_FLOCK, _NO_FLOCK_NO_PERL], ids=["perl", "pidfile"])
def test_stop_reply_capture_without_flock_or_gnu_stat(
    tmp_path: Path, env: dict[str, str], missing: set[str]
) -> None:
    """The backgrounded reply capture polls the transcript size (no GNU
    `stat -c`) and merges the reply into the state file under the fallback
    lock."""
    if "perl" not in missing and not shutil.which("perl"):
        pytest.skip("perl not installed")
    handler = _handler_with_path(tmp_path, _bin_without(tmp_path / "bin", missing | {"stat"}))
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "Done. All green."}]},
            }
        )
        + "\n"
    )
    sid = "portable-stop"
    _fire(
        handler,
        {
            "session_id": sid,
            "hook_event_name": "Stop",
            "cwd": "/w/p",
            "transcript_path": str(transcript),
        },
        env,
    )
    reply = ""
    for _ in range(40):
        reply = str(_state(env, sid).get("last_reply", ""))
        if reply:
            break
        time.sleep(0.2)
    assert reply == "Done. All green."
    # The reply is stored before the start record is appended; wait for it.
    log = Path(env["EPHOR_SPEECH_LOG"])
    for _ in range(40):
        if log.exists() and log.read_text().strip():
            break
        time.sleep(0.2)
    starts = [json.loads(line) for line in log.read_text().splitlines()]
    assert any(r.get("event") == "start" for r in starts)


# ---- functions in isolation ----------------------------------------------


def _function(name: str) -> str:
    text = HANDLER.read_text()
    start = text.index(f"{name}() {{")
    end = text.index("\n}\n", start) + 3
    return text[start:end]


def _run_bash(script: str, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


_MS_TS = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")


def test_now_ms_on_gnu_date() -> None:
    assert _MS_TS.match(_run_bash(f"set -u\n{_function('now_ms')}\nnow_ms"))


def test_now_ms_falls_back_when_date_prints_3n_literally() -> None:
    # BSD date has no %N: it prints "3N" where GNU prints milliseconds.
    shim = 'date() { command date "${@/\\%3N/3N}"; }\n'
    out = _run_bash(f"set -u\n{shim}{_function('now_ms')}\nnow_ms")
    assert _MS_TS.match(out), out


def test_now_ms_without_perl_keeps_the_shape() -> None:
    shim = 'date() { command date "${@/\\%3N/3N}"; }\n'
    out = _run_bash(
        f'set -u\n{shim}{_function("now_ms")}\ncommand() {{ [ "$2" = perl ] && return 1; '
        f'builtin command "$@"; }}\nnow_ms'
    )
    assert _MS_TS.match(out), out
    assert out.endswith(".000Z")


def _ps_walk(table: dict[int, tuple[int, str]], start: int) -> str:
    """Run find_claude_pid_ps with a `ps` shim answering from `table`."""
    rows = "\n".join(
        f"    {pid}) printf '%s %s\\n' {pp} '{c}' ;;" for pid, (pp, c) in table.items()
    )
    shim = (
        'ps() {\n  local pid="${*: -1}"\n  case "$pid" in\n'
        f"{rows}\n    *) return 1 ;;\n  esac\n}}\n"
    )
    script = (
        f"set -u\nPPID_START={start}\n{shim}"
        + _function("find_claude_pid_ps").replace('local pid="$PPID"', 'local pid="$PPID_START"')
        + "\nfind_claude_pid_ps\n"
    )
    return _run_bash(script)


def test_ps_walk_skips_shells_and_trims_bsd_comm() -> None:
    table = {
        500: (400, "/bin/bash"),
        400: (300, "-zsh"),
        300: (1, "/Users/me/.local/bin/claude"),
    }
    assert _ps_walk(table, 500) == "300"


def test_ps_walk_returns_nothing_when_only_shells_reach_init() -> None:
    assert _ps_walk({500: (1, "sh")}, 500) == ""


def test_ps_walk_stops_on_an_unknown_pid() -> None:
    assert _ps_walk({}, 500) == ""
