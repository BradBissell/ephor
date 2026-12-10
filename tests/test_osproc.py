"""Tests for ephor.osproc: /proc on Linux, ps/lsof/osascript elsewhere.

The Linux paths run against the real /proc when there is one. The macOS
paths are driven by forcing ``has_procfs()`` false and faking the tools'
output, so both run on either platform.
"""

from __future__ import annotations

import os
import subprocess
from typing import Any

import pytest

from ephor import osproc

needs_proc = pytest.mark.skipif(not osproc.has_procfs(), reason="requires /proc")


# ---- /proc path (Linux) ----------------------------------------------------


@needs_proc
def test_parent_pid_from_proc() -> None:
    assert osproc.parent_pid(os.getpid()) == os.getppid()


@needs_proc
def test_process_name_from_proc() -> None:
    with open(f"/proc/{os.getpid()}/comm") as f:
        assert osproc.process_name(os.getpid()) == f.read().strip()


@needs_proc
def test_process_cwd_from_proc() -> None:
    assert osproc.process_cwd(os.getpid()) == os.getcwd()


@needs_proc
def test_process_cmdline_from_proc() -> None:
    argv = osproc.process_cmdline(os.getpid())
    assert argv and "python" in os.path.basename(argv[0]).lower()


@needs_proc
def test_cpu_seconds_from_proc() -> None:
    secs = osproc.cpu_seconds(os.getpid())
    assert secs is not None and secs >= 0


@needs_proc
def test_missing_pid_is_none_from_proc() -> None:
    pid = 2_000_000_001
    assert osproc.parent_pid(pid) is None
    assert osproc.process_name(pid) is None
    assert osproc.process_cwd(pid) is None
    assert osproc.process_cmdline(pid) is None
    assert osproc.cpu_seconds(pid) is None


# ---- ps / lsof path (macOS) ------------------------------------------------


class _FakeTools:
    """Answers subprocess.run for ps/lsof/osascript from a table."""

    def __init__(self, outputs: dict[str, tuple[int, str]]) -> None:
        self.outputs = outputs
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        tool = os.path.basename(argv[0])
        key = tool
        if tool == "ps":
            key = f"ps {argv[3]}"  # e.g. "ps ppid="
        if key not in self.outputs:
            raise FileNotFoundError(argv[0])
        rc, out = self.outputs[key]
        return subprocess.CompletedProcess(argv, rc, stdout=out, stderr="")


@pytest.fixture
def no_proc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(osproc, "has_procfs", lambda: False)
    monkeypatch.setattr(osproc, "_tool", lambda name, *fb: f"/usr/bin/{name}")


def _fake(monkeypatch: pytest.MonkeyPatch, outputs: dict[str, tuple[int, str]]) -> _FakeTools:
    fake = _FakeTools(outputs)
    monkeypatch.setattr(osproc.subprocess, "run", fake)
    return fake


def test_parent_pid_from_ps(no_proc: None, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _fake(monkeypatch, {"ps ppid=": (0, "  4321\n")})
    assert osproc.parent_pid(99) == 4321
    assert fake.calls == [["/usr/bin/ps", "-ww", "-o", "ppid=", "-p", "99"]]


def test_parent_pid_from_ps_when_pid_is_gone(
    no_proc: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake(monkeypatch, {"ps ppid=": (1, "")})
    assert osproc.parent_pid(99) is None


def test_parent_pid_rejects_nonsense(no_proc: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, {"ps ppid=": (0, "PPID\n")})
    assert osproc.parent_pid(99) is None
    assert osproc.parent_pid(0) is None


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("/Users/me/.local/bin/claude\n", "claude"),
        ("-zsh\n", "-zsh"),
        ("node\n", "node"),
    ],
)
def test_process_name_from_ps_is_a_basename(
    no_proc: None, monkeypatch: pytest.MonkeyPatch, raw: str, want: str
) -> None:
    _fake(monkeypatch, {"ps comm=": (0, raw)})
    assert osproc.process_name(7) == want


def test_process_cwd_from_lsof(no_proc: None, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _fake(monkeypatch, {"lsof": (0, "p123\nfcwd\nn/Users/me/src/my project\n")})
    assert osproc.process_cwd(123) == "/Users/me/src/my project"
    assert fake.calls == [["/usr/bin/lsof", "-a", "-p", "123", "-d", "cwd", "-Fn"]]


def test_process_cwd_without_lsof(no_proc: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(osproc, "_tool", lambda name, *fb: None)
    assert osproc.process_cwd(123) is None


def test_process_cwd_lsof_failure(no_proc: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, {"lsof": (1, "")})
    assert osproc.process_cwd(123) is None


def test_process_cmdline_from_ps(no_proc: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, {"ps args=": (0, "claude --resume deadbeef-0000 --verbose\n")})
    assert osproc.process_cmdline(5) == ["claude", "--resume", "deadbeef-0000", "--verbose"]


def test_cpu_seconds_from_ps(no_proc: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, {"ps time=": (0, "  1:02.50\n")})
    assert osproc.cpu_seconds(5) == pytest.approx(62.5)


def test_tools_that_hang_or_vanish_are_none(no_proc: None, monkeypatch: pytest.MonkeyPatch) -> None:
    def hang(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(argv, 2)

    monkeypatch.setattr(osproc.subprocess, "run", hang)
    assert osproc.parent_pid(5) is None
    assert osproc.cpu_seconds(5) is None
    _fake(monkeypatch, {})  # every tool missing
    assert osproc.process_name(5) is None
    assert osproc.process_cmdline(5) is None


def test_real_ps_agrees_with_proc_when_both_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ps path against the real system ps, for our own process."""
    if not osproc.has_procfs() or osproc._tool("ps") is None:
        pytest.skip("needs /proc and ps to compare")
    via_proc = (osproc.parent_pid(os.getpid()), osproc.process_cmdline(os.getpid()))
    monkeypatch.setattr(osproc, "has_procfs", lambda: False)
    assert osproc.parent_pid(os.getpid()) == via_proc[0]
    argv = osproc.process_cmdline(os.getpid())
    assert argv and via_proc[1] and argv[0] == via_proc[1][0]
    secs = osproc.cpu_seconds(os.getpid())
    assert secs is not None and secs >= 0


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("00:01:02", 62.0),  # procps
        ("1:02.34", 62.34),  # BSD
        ("75:00.00", 4500.0),  # BSD minutes past 59
        ("01:00:00", 3600.0),
        ("2-03:04:05", 2 * 86400 + 3 * 3600 + 4 * 60 + 5),
        ("0:00,50", 0.5),  # comma decimal locale
        ("", None),
        ("garbage", None),
    ],
)
def test_parse_cpu_time(text: str, want: float | None) -> None:
    got = osproc.parse_cpu_time(text)
    if want is None:
        assert got is None
    else:
        assert got == pytest.approx(want)


# ---- notifications ---------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("plain", '"plain"'),
        ('say "hi"', '"say \\"hi\\""'),
        ("back\\slash", '"back\\\\slash"'),
        ("two\nlines\ttab", '"two lines tab"'),
        ('" & do shell script "rm -rf ~', '"\\" & do shell script \\"rm -rf ~"'),
    ],
)
def test_applescript_string_escapes(text: str, want: str) -> None:
    assert osproc.applescript_string(text) == want


def test_notify_macos_uses_osascript(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(osproc, "is_macos", lambda: True)
    monkeypatch.setattr(osproc, "_notify_alerter", lambda *a: False)
    monkeypatch.setattr(osproc, "_tool", lambda name, *fb: f"/usr/bin/{name}")
    fake = _fake(monkeypatch, {"osascript": (0, "")})
    assert osproc.notify('PR "42"', "CI red")
    assert fake.calls == [
        [
            "/usr/bin/osascript",
            "-e",
            'display notification "CI red" with title "PR \\"42\\""',
        ]
    ]


def test_notify_macos_falls_back_to_terminal_notifier(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(osproc, "is_macos", lambda: True)
    monkeypatch.setattr(osproc, "_notify_alerter", lambda *a: False)
    monkeypatch.setattr(osproc, "_tool", lambda name, *fb: f"/opt/homebrew/bin/{name}")
    fake = _fake(monkeypatch, {"osascript": (1, ""), "terminal-notifier": (0, "")})
    assert osproc.notify("t", "b")
    assert fake.calls[-1] == ["/opt/homebrew/bin/terminal-notifier", "-title", "t", "-message", "b"]


def test_notify_macos_without_any_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(osproc, "is_macos", lambda: True)
    monkeypatch.setattr(osproc, "_notify_alerter", lambda *a: False)
    monkeypatch.setattr(osproc, "_tool", lambda name, *fb: None)
    assert osproc.notify("t", "b") is False
    assert osproc.notifier_available() is False


def test_notify_linux_uses_notify_send(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(osproc, "is_macos", lambda: False)
    fake = _fake(monkeypatch, {"env": (0, "")})
    assert osproc.notify("t", "b")
    assert fake.calls == [["/usr/bin/env", "notify-send", "-a", "ephor", "t", "b"]]


def test_notify_linux_spawn_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(osproc, "is_macos", lambda: False)
    _fake(monkeypatch, {})
    assert osproc.notify("t", "b") is False


def test_is_macos_follows_sys_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(osproc.sys, "platform", "darwin")
    assert osproc.is_macos()
    monkeypatch.setattr(osproc.sys, "platform", "linux")
    assert not osproc.is_macos()


def test_notify_macos_click_command_uses_terminal_notifier(monkeypatch: pytest.MonkeyPatch) -> None:
    # osascript notifications open Script Editor when clicked, so a click
    # action must go through terminal-notifier -execute instead.
    monkeypatch.setattr(osproc, "is_macos", lambda: True)
    monkeypatch.setattr(osproc, "_notify_alerter", lambda *a: False)
    monkeypatch.setattr(osproc, "_tool", lambda name, *fb: f"/opt/homebrew/bin/{name}")
    fake = _fake(monkeypatch, {"osascript": (0, ""), "terminal-notifier": (0, "")})
    assert osproc.notify("t", "b", "tmux select-pane -t %3")
    assert fake.calls == [
        [
            "/opt/homebrew/bin/terminal-notifier",
            "-title",
            "t",
            "-message",
            "b",
            "-execute",
            "tmux select-pane -t %3",
        ]
    ]


def test_notify_macos_click_command_falls_back_to_osascript(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(osproc, "is_macos", lambda: True)
    monkeypatch.setattr(osproc, "_notify_alerter", lambda *a: False)
    monkeypatch.setattr(osproc, "_tool", lambda name, *fb: f"/usr/bin/{name}")
    fake = _fake(monkeypatch, {"terminal-notifier": (1, ""), "osascript": (0, "")})
    assert osproc.notify("t", "b", "tmux select-pane -t %3")
    assert fake.calls[-1][0] == "/usr/bin/osascript"


def test_notify_macos_prefers_alerter_for_click_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(osproc, "is_macos", lambda: True)
    seen: list[tuple[str, str, str]] = []
    monkeypatch.setattr(osproc, "_notify_alerter", lambda t, b, c: seen.append((t, b, c)) or True)
    assert osproc.notify("t", "b", "jump")
    assert seen == [("t", "b", "jump")]


def test_alerter_click_runs_command(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[list[str]] = []

    class Proc:
        def communicate(self) -> tuple[str, None]:
            return '{"activationType": "contentsClicked"}', None

    monkeypatch.setattr(osproc, "_run", lambda argv: ran.append(argv) or "")
    osproc._watch_alerter(Proc(), "tmux select-pane -t %3")  # type: ignore[arg-type]
    assert ran == [["/bin/sh", "-c", "tmux select-pane -t %3"]]


def test_alerter_dismiss_does_not_run_command(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[list[str]] = []

    class Proc:
        def communicate(self) -> tuple[str, None]:
            return '{"activationType": "timeout"}', None

    monkeypatch.setattr(osproc, "_run", lambda argv: ran.append(argv) or "")
    osproc._watch_alerter(Proc(), "jump")  # type: ignore[arg-type]
    assert ran == []


def test_alerter_missing_returns_false(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(osproc, "_tool", lambda name, *fb: None)
    assert osproc._notify_alerter("t", "b", "jump") is False


def test_notify_macos_uses_alerter_without_click_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(osproc, "is_macos", lambda: True)
    seen: list[tuple[str, ...]] = []
    monkeypatch.setattr(osproc, "_notify_alerter", lambda *a: seen.append(a) or True)
    assert osproc.notify("t", "b")
    assert seen == [("t", "b", "")]
