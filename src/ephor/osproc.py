"""Process introspection and desktop notifications, on Linux and macOS.

ephor reads a handful of facts about other processes — a parent pid, a
command name, a working directory, an argv, CPU time — and pops a desktop
notification now and then. Linux answers the process questions from
``/proc``; macOS has no ``/proc``, so the same questions go to ``ps`` and
``lsof``, which ship with the base system there.

Every function is best-effort and never raises: an answer that can't be had
(the process is gone, the tool is missing, the output is unparseable) is
``None`` (or ``False`` for :func:`notify`), and callers already treat that as
"don't know".

The module is named ``osproc`` rather than ``platform`` so it can't shadow the
standard library module of that name.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys

# Every external call here is a local, bounded read; anything slower than
# this means the tool is wedged and "don't know" is the better answer.
_TIMEOUT_SEC = 2.0

# Linux clock ticks per second, for /proc/<pid>/stat utime/stime.
_CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


def has_procfs() -> bool:
    """Whether per-process facts can be read from ``/proc`` (Linux)."""
    return os.path.exists("/proc/self/status")


def is_macos() -> bool:
    return sys.platform == "darwin"


# --- subprocess helpers ---------------------------------------------------


def _run(argv: list[str]) -> str | None:
    """stdout of ``argv``, or None when it could not run or exited non-zero."""
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            argv,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _tool(name: str, *fallbacks: str) -> str | None:
    """Absolute path of ``name``: PATH first, then well-known locations.

    ``lsof`` lives in /usr/sbin on macOS, which a minimal PATH can miss.
    """
    found = shutil.which(name)
    if found:
        return found
    for candidate in fallbacks:
        if os.access(candidate, os.X_OK):
            return candidate
    return None


def _ps(pid: int, field: str) -> str | None:
    """One ``ps -o <field>=`` value for ``pid``, stripped; None if unknown.

    ``-ww`` keeps ``args`` from being cut at the terminal width. These flags
    mean the same on BSD (macOS) and procps (Linux) ``ps``.
    """
    if pid <= 0:
        return None
    ps = _tool("ps", "/bin/ps", "/usr/bin/ps")
    if ps is None:
        return None
    out = _run([ps, "-ww", "-o", f"{field}=", "-p", str(pid)])
    if out is None:
        return None
    value = out.strip()
    return value or None


# --- process facts --------------------------------------------------------


def parent_pid(pid: int) -> int | None:
    """Parent pid of ``pid``, or None if it can't be read."""
    if has_procfs():
        try:
            with open(f"/proc/{pid}/status", encoding="ascii", errors="ignore") as f:
                for line in f:
                    if line.startswith("PPid:"):
                        parts = line.split()
                        if len(parts) >= 2 and parts[1].isdigit():
                            return int(parts[1])
                        return None
        except OSError:
            return None
        return None
    raw = _ps(pid, "ppid")
    if raw is None or not raw.isdigit():
        return None
    return int(raw)


def process_name(pid: int) -> str | None:
    """Short command name of ``pid`` (``/proc/<pid>/comm``), or None."""
    if has_procfs():
        try:
            with open(f"/proc/{pid}/comm", encoding="utf-8", errors="replace") as f:
                name = f.read().strip()
        except OSError:
            return None
        return name or None
    raw = _ps(pid, "comm")
    if raw is None:
        return None
    # BSD ps prints the executable's full path for comm; keep the basename so
    # callers compare the same thing on both platforms.
    name = os.path.basename(raw.splitlines()[0].strip())
    return name or None


def process_cwd(pid: int) -> str | None:
    """Current working directory of ``pid``, or None."""
    if has_procfs():
        try:
            return os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            return None
    lsof = _tool("lsof", "/usr/sbin/lsof", "/usr/bin/lsof")
    if lsof is None:
        return None
    # -a ANDs the selectors, -d cwd picks the cwd descriptor, -Fn prints it as
    # an "n<path>" field line (after the "p<pid>" and "f<fd>" lines).
    out = _run([lsof, "-a", "-p", str(pid), "-d", "cwd", "-Fn"])
    if out is None:
        return None
    for line in out.splitlines():
        if line.startswith("n") and len(line) > 1:
            return line[1:]
    return None


def process_cmdline(pid: int) -> list[str] | None:
    """argv of ``pid``, or None.

    From ``/proc`` this is exact. ``ps`` joins argv with spaces, so on macOS an
    argument that itself contains a space comes back split; callers look for
    flags and id-shaped values, which never do.
    """
    if has_procfs():
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                raw = f.read()
        except OSError:
            return None
        if not raw:
            return None
        return [a.decode(errors="ignore") for a in raw.rstrip(b"\0").split(b"\0")]
    out = _ps(pid, "args")
    if out is None:
        return None
    return out.split()


_CPU_TIME = re.compile(r"^(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+(?:[.,]\d+)?)$")


def parse_cpu_time(text: str) -> float | None:
    """Seconds in a ``ps`` time field: ``[[dd-]hh:]mm:ss[.cc]``.

    procps prints ``00:01:02``; BSD prints ``1:02.34`` (minutes can exceed 59).
    """
    m = _CPU_TIME.match(text.strip())
    if m is None:
        return None
    days, hours, minutes, seconds = m.groups()
    try:
        total = float(seconds.replace(",", "."))
    except ValueError:
        return None
    total += int(minutes) * 60
    total += int(hours or 0) * 3600
    total += int(days or 0) * 86400
    return total


def cpu_seconds(pid: int) -> float | None:
    """User + system CPU time ``pid`` has used, in seconds, or None."""
    if has_procfs():
        try:
            with open(f"/proc/{pid}/stat", encoding="ascii", errors="ignore") as f:
                raw = f.read()
        except OSError:
            return None
        # comm (field 2) is in parens and may hold spaces: split after the
        # rightmost ')'. Then state + 12 numeric fields → utime at 11, stime 12.
        rparen = raw.rfind(")")
        if rparen < 0:
            return None
        fields = raw[rparen + 2 :].split()
        if len(fields) < 13:
            return None
        try:
            return (int(fields[11]) + int(fields[12])) / _CLK_TCK
        except ValueError:
            return None
    field = _ps(pid, "time")
    if field is None:
        return None
    return parse_cpu_time(field)


# --- desktop notifications ------------------------------------------------


def applescript_string(text: str) -> str:
    """``text`` as an AppleScript string literal, quotes included.

    Backslash and double quote are the only characters that need escaping
    inside one; control characters are flattened to spaces so a title can't
    break the one-line script.
    """
    flat = "".join(" " if (ord(c) < 32 or ord(c) == 127) else c for c in text)
    escaped = flat.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


# How long an alerter notification waits for a click before it closes itself.
_ALERTER_TIMEOUT_SEC = 600
# alerter exits at once when it is not allowed to post; one that is still
# running after this long has been delivered.
_ALERTER_SETTLE_SEC = 1.5


def _watch_alerter(proc: subprocess.Popen[str], click_command: str) -> None:
    """Wait for the notification to be answered; run ``click_command`` on a click."""
    import json

    try:
        out, _ = proc.communicate()
        result = json.loads(out or "{}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return
    if click_command and result.get("activationType") == "contentsClicked":
        _run(["/bin/sh", "-c", click_command])


def _notify_alerter(title: str, body: str, click_command: str = "") -> bool:
    """Notify through alerter, which reports clicks instead of running commands.

    Returns False when alerter is missing or refuses to post (not allowed
    notifications), so the caller can fall back.
    """
    import threading

    alerter = _tool("alerter", "/opt/homebrew/bin/alerter", "/usr/local/bin/alerter")
    if alerter is None:
        return False
    try:
        proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            [
                alerter,
                "--title",
                title,
                "--message",
                body,
                "--timeout",
                str(_ALERTER_TIMEOUT_SEC),
                "--json",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except (OSError, ValueError):
        return False
    try:
        proc.wait(timeout=_ALERTER_SETTLE_SEC)
    except subprocess.TimeoutExpired:
        threading.Thread(
            target=_watch_alerter, args=(proc, click_command), name="ephor-alerter", daemon=True
        ).start()
        return True
    # Exited already: a click is impossible this fast, so it did not post.
    return False


def _notify_macos(title: str, body: str, click_command: str = "") -> bool:
    if _notify_alerter(title, body, click_command):
        return True
    # A click on an osascript notification is attributed to Script Editor and
    # opens it, so when there is somewhere to go (a tmux pane) terminal-notifier
    # is preferred: its -execute runs the command on click.
    notifier = _tool(
        "terminal-notifier",
        "/opt/homebrew/bin/terminal-notifier",
        "/usr/local/bin/terminal-notifier",
    )
    if notifier is not None and click_command:
        argv = [notifier, "-title", title, "-message", body, "-execute", click_command]
        if _run(argv) is not None:
            return True
    osascript = _tool("osascript", "/usr/bin/osascript")
    if osascript is not None:
        script = (
            f"display notification {applescript_string(body)} "
            f"with title {applescript_string(title)}"
        )
        if _run([osascript, "-e", script]) is not None:
            return True
    if notifier is not None:
        return _run([notifier, "-title", title, "-message", body]) is not None
    return False


def _notify_linux(title: str, body: str) -> bool:
    # Counted as sent once notify-send could be started: a desktop without a
    # notification daemon is not something retrying will fix.
    try:
        subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["/usr/bin/env", "notify-send", "-a", "ephor", title, body],
            capture_output=True,
            timeout=_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def notify(title: str, body: str, click_command: str = "") -> bool:
    """Pop a local desktop notification. Best-effort, never raises.

    ``click_command`` is a shell command to run when the notification is
    clicked; only macOS (via terminal-notifier) supports it.
    """
    if is_macos():
        return _notify_macos(title, body, click_command)
    return _notify_linux(title, body)


def notifier_available() -> bool:
    """Whether :func:`notify` has a backend to call on this platform."""
    if is_macos():
        return bool(
            _tool("alerter", "/opt/homebrew/bin/alerter", "/usr/local/bin/alerter")
            or _tool("osascript", "/usr/bin/osascript")
            or _tool("terminal-notifier", "/opt/homebrew/bin/terminal-notifier")
        )
    return shutil.which("notify-send") is not None
