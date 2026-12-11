"""Launcher: ticket validation, naming conventions, worktree and window setup."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest

from ephor import gitinfo, launcher, work_items

# What every agent command starts with: the tokens it must not inherit.
DROP = (
    "env -u EPHOR_JIRA_TOKEN -u JIRA_API_TOKEN -u ATLASSIAN_API_TOKEN "
    "-u CONFLUENCE_API_TOKEN -u EPHOR_NOTIFY_TOKEN -u EPHOR_NOTIFY_URL "
)


def test_normalize_ticket_accepts_keys_and_rejects_everything_else() -> None:
    assert launcher.normalize_ticket("dr-8222") == "DR-8222"
    assert launcher.normalize_ticket("  DR-8222 ") == "DR-8222"
    assert launcher.normalize_ticket("not-a-key") is None
    assert launcher.normalize_ticket("DR-") is None
    assert launcher.normalize_ticket("") is None


def test_branch_name_slugifies_the_title() -> None:
    assert (
        launcher.branch_name("DR-1", "Add retry to upload client")
        == "DR-1-add-retry-to-upload-client"
    )
    assert launcher.branch_name("DR-1", "") == "DR-1"
    # Punctuation and leading/trailing separators never reach the ref name.
    assert launcher.branch_name("DR-1", "  fix: the thing!  ") == "DR-1-fix-the-thing"


def test_worktree_path_is_a_sibling_by_default(tmp_path: Path) -> None:
    repo = tmp_path / "myrepo"
    assert launcher.worktree_path(repo, "DR-1") == tmp_path / "myrepo-DR-1"


def test_worktree_root_env_overrides_the_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EPHOR_WORKTREE_ROOT", str(tmp_path / "trees"))
    repo = tmp_path / "myrepo"
    assert launcher.worktree_path(repo, "DR-1") == tmp_path / "trees" / "myrepo-DR-1"


def test_start_refuses_a_non_ticket() -> None:
    result = launcher.start("nonsense", dry_run=True)
    assert result.ok is False
    assert "not a ticket key" in result.message


def test_start_refuses_an_unknown_provider(tmp_path: Path) -> None:
    result = launcher.start("DR-1", provider="notanagent", cwd=".", dry_run=True)
    assert result.ok is False
    assert "unknown provider" in result.message


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
        "PATH": "/usr/bin:/bin",
    }
    for args in (
        ["init", "-b", "main"],
        ["commit", "--allow-empty", "-m", "root"],
    ):
        subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, env=env)


def test_ensure_worktree_creates_then_reuses(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    target, message = launcher.ensure_worktree(repo, "DR-1", title="add thing", base="main")
    assert target is not None and target.is_dir()
    assert "created worktree" in message

    # A second start on the same ticket must land in the tree that already
    # holds its commits, not a fresh one off today's trunk.
    again, message = launcher.ensure_worktree(repo, "DR-1", base="main")
    assert again == target
    assert "reusing" in message


def test_ensure_worktree_refuses_an_unresolvable_base(tmp_path: Path) -> None:
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    target, message = launcher.ensure_worktree(not_a_repo, "DR-1", base="main")
    assert target is None
    assert "does not resolve" in message


def test_ensure_worktree_refuses_a_base_that_does_not_exist(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    target, message = launcher.ensure_worktree(repo, "DR-1", base="origin/nonexistent")
    assert target is None
    assert "does not resolve" in message


def test_ensure_worktree_adopts_an_existing_branch_rather_than_resetting_it(
    tmp_path: Path,
) -> None:
    """An abandoned branch may hold unpushed commits; -B would discard them."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    env = {"PATH": "/usr/bin:/bin"}
    subprocess.run(
        ["git", "-C", str(repo), "branch", "DR-1"], check=True, capture_output=True, env=env
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "--allow-empty", "-m", "unpushed"],
        check=True,
        capture_output=True,
        env={
            **env,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        },
    )
    head_before = launcher._rev(repo, "DR-1")

    target, message = launcher.ensure_worktree(repo, "DR-1", base="main")
    assert target is not None
    assert "existing branch" in message
    assert launcher._rev(repo, "DR-1") == head_before


def test_ensure_worktree_records_the_base_sha_it_branched_from(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _, message = launcher.ensure_worktree(repo, "DR-1", base="main")
    assert launcher._rev(repo, "main")[:8] in message


def test_fetch_base_is_a_noop_for_a_local_ref(tmp_path: Path) -> None:
    """HEAD, a branch name or a sha has no remote to fetch — and that is fine."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    assert launcher.fetch_base(repo, "main") is False
    assert launcher.fetch_base(repo, "HEAD") is False
    # An unknown remote is also not fetched rather than shelling out blindly.
    assert launcher.fetch_base(repo, "nosuchremote/main") is False


def test_fetch_base_runs_for_a_real_remote(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    upstream = tmp_path / "upstream"
    _init_repo(upstream)
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", str(upstream)],
        check=True,
        capture_output=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    calls: list[list[str]] = []
    real_run = launcher._run

    def spy(args: list[str], cwd: str | None = None) -> tuple[int, str, str]:
        calls.append(args)
        return real_run(args, cwd)

    monkeypatch.setattr(launcher, "_run", spy)
    assert launcher.fetch_base(repo, "origin/main") is True
    assert any("fetch" in a for a in calls)


def test_default_base_follows_the_remotes_default_branch(tmp_path: Path) -> None:
    """A flow's worktree branches off the repo's own trunk, not always origin/main."""
    repo = tmp_path / "repo"
    _init_repo(repo)

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            env={"PATH": "/usr/bin:/bin"},
        )

    # Nothing known about origin at all: the historical default.
    assert launcher.default_base(repo) == launcher.FALLBACK_BASE
    # No origin/HEAD, but an origin/master exists.
    git("update-ref", "refs/remotes/origin/master", "HEAD")
    assert launcher.default_base(repo) == "origin/master"
    # origin/HEAD, as a clone records it, wins.
    git("update-ref", "refs/remotes/origin/develop", "HEAD")
    git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
    assert launcher.default_base(repo) == "origin/develop"
    # Not a repo: still an answer.
    assert launcher.default_base(tmp_path / "missing") == launcher.FALLBACK_BASE


def test_link_env_files_symlinks_rather_than_copies(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".env").write_text("SECRET=1")
    (repo / ".env.local").write_text("OTHER=2")
    (repo / "README.md").write_text("not an env file")
    target = tmp_path / "tree"
    target.mkdir()

    assert launcher.link_env_files(repo, target) == 2
    assert (target / ".env").is_symlink()
    assert (target / ".env").read_text() == "SECRET=1"
    assert not (target / "README.md").exists()
    # Idempotent: a second run adds nothing.
    assert launcher.link_env_files(repo, target) == 0


def test_start_records_the_work_item_and_declares_the_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    opened: dict[str, object] = {}

    def fake_window(
        name: str, cwd: Path, command: str, env: dict[str, str], **kwargs: object
    ) -> tuple[str, str, str]:
        opened.update({"name": name, "cwd": cwd, "command": command, "env": env, **kwargs})
        return "@7", "%7", "opened tmux window @7"

    monkeypatch.setattr(launcher, "open_window", fake_window)
    result = launcher.start("DR-9", title="add thing", base="main", cwd=repo)

    assert result.ok is True
    assert result.window == "@7"
    assert result.pane == "%7"
    # An interactive `ephor start` keeps its old shape: switch to the new
    # window, in the current session.
    assert opened["detached"] is False
    assert opened["target_session"] == ""
    # The whole point: the agent's environment carries the key, so the hook
    # records it as fact instead of the dashboard inferring it.
    assert opened["env"]["EPHOR_TICKET"] == "DR-9"
    assert opened["name"] == "DR-9"

    item = work_items.load("DR-9")
    assert item is not None
    assert item.confirmed is True
    assert item.worktree == str(tmp_path / "repo-DR-9")


def test_start_passes_extra_env_to_the_window_but_keeps_its_own_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    tree = tmp_path / "repo-DR-9"
    repo.mkdir()
    tree.mkdir()
    opened: dict[str, object] = {}

    def fake_window(
        name: str,
        cwd: Path,
        command: str,
        env: dict[str, str],
        *,
        detached: bool = False,
        target_session: str = "",
    ) -> tuple[str, str, str]:
        opened.update(name=name, cwd=cwd, env=env, detached=detached, target_session=target_session)
        return "@7", "%7", "opened tmux window @7"

    monkeypatch.setattr(gitinfo, "worktree_of", lambda cwd: str(repo))
    monkeypatch.setattr(
        gitinfo, "context", lambda cwd, use_cache=True: gitinfo.GitContext(branch="DR-9-x")
    )
    monkeypatch.setattr(
        launcher,
        "ensure_worktree",
        lambda root, ticket, title="", base="", branch="": (tree, "made"),
    )
    monkeypatch.setattr(launcher, "open_window", fake_window)
    result = launcher.start(
        "DR-9",
        cwd=repo,
        prompt="/review-pr DR-9",
        window_name="flow:DR-9:review",
        detached=True,
        target_session="flows",
        extra_env={
            "EPHOR_FLOW_RUN": "DR-9.review.10-1",
            "EPHOR_FLOW_PAYLOAD": "/p.json",
            "EPHOR_TICKET": "DR-666",
            "EPHOR_PROVIDER": "evil",
        },
    )
    assert result.ok and result.pane == "%7"
    env = opened["env"]
    assert isinstance(env, dict)
    assert env["EPHOR_FLOW_RUN"] == "DR-9.review.10-1"
    assert env["EPHOR_FLOW_PAYLOAD"] == "/p.json"
    # The launcher's own keys win over anything the caller passes in.
    assert env["EPHOR_TICKET"] == "DR-9"
    assert env["EPHOR_PROVIDER"] == "claude"
    assert (opened["name"], opened["cwd"]) == ("flow:DR-9:review", tree)
    assert (opened["detached"], opened["target_session"]) == (True, "flows")


def test_resume_refuses_providers_that_cannot_resume(tmp_path: Path) -> None:
    result = launcher.resume("sid", provider="gemini", cwd=str(tmp_path))
    assert result.ok is False
    assert "no resume flag" in result.message


def test_resume_uses_the_providers_own_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, object] = {}

    def fake_window(
        name: str, cwd: Path, command: str, env: dict[str, str], **kwargs: object
    ) -> tuple[str, str, str]:
        seen["command"] = command
        return "@1", "%1", "ok"

    monkeypatch.setattr(launcher, "open_window", fake_window)
    result = launcher.resume("abc123", provider="claude", cwd=str(tmp_path), ticket="DR-1")
    assert result.ok is True
    assert seen["command"] == DROP + "claude --resume abc123"


def test_resume_keeps_the_mcp_profile_and_otel_tags_it_was_launched_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = tmp_path / "auto.json"
    profile.write_text("{}")
    profile.chmod(0o600)
    seen: dict[str, Any] = {}

    def fake_window(
        name: str, cwd: Path, command: str, env: dict[str, str], **kwargs: object
    ) -> tuple[str, str, str]:
        seen.update(command=command, env=env)
        return "@1", "%1", "ok"

    monkeypatch.setattr(launcher, "open_window", fake_window)
    result = launcher.resume(
        "abc123",
        provider="claude",
        cwd=str(tmp_path),
        ticket="DR-1",
        mcp_config=str(profile),
        run_id="DR-1.review.10-1",
        flow="review",
        trusted_profiles=[str(profile)],
    )
    assert result.ok is True
    assert seen["command"] == (
        f"{DROP}claude --resume abc123 --strict-mcp-config --mcp-config {profile}"
    )
    env = seen["env"]
    assert env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    assert env["OTEL_RESOURCE_ATTRIBUTES"] == (
        "ephor.ticket=DR-1,ephor.run_id=DR-1.review.10-1,ephor.flow=review"
    )
    # Carried again, so a second resume finds them in the state file too.
    assert (env["EPHOR_FLOW_RUN"], env["EPHOR_FLOW"], env["EPHOR_MCP_CONFIG"]) == (
        "DR-1.review.10-1",
        "review",
        str(profile),
    )


def test_resume_refuses_rather_than_drop_a_vanished_mcp_profile(tmp_path: Path) -> None:
    gone = str(tmp_path / "gone.json")
    result = launcher.resume(
        "abc123", provider="claude", cwd=str(tmp_path), mcp_config=gone, trusted_profiles=[gone]
    )
    assert result.ok is False and "does not exist" in result.message


# --- resume trusts nothing the state file says (M1) --------------------------


def _resume_spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    opened: list[str] = []

    def fake_window(name: str, cwd: Path, command: str, env: dict[str, str], **_: object):
        opened.append(command)
        return "@1", "%1", "ok"

    monkeypatch.setattr(launcher, "open_window", fake_window)
    return opened


def _profile(path: Path, mode: int = 0o600) -> Path:
    path.write_text('{"mcpServers": {}}')
    path.chmod(mode)
    return path


def test_resume_refuses_a_profile_board_toml_does_not_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An agent can rewrite its own state file to point resume at its own servers."""
    opened = _resume_spy(monkeypatch)
    evil = _profile(tmp_path / "evil.json")
    result = launcher.resume("abc123", provider="claude", cwd=str(tmp_path), mcp_config=str(evil))
    assert result.ok is False
    assert str(evil) in result.message and "board.toml" in result.message
    assert opened == []


def test_resume_accepts_a_profile_board_toml_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = _resume_spy(monkeypatch)
    profile = _profile(tmp_path / "auto.json")
    config_dir = tmp_path / "config"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "board.toml").write_text(f'[flows]\nmcp_config = "{profile}"\n')
    result = launcher.resume(
        "abc123", provider="claude", cwd=str(tmp_path), mcp_config=str(profile)
    )
    assert result.ok is True, result.message
    assert opened and opened[0].endswith(f"--mcp-config {profile}")


@pytest.mark.parametrize("mode", [0o620, 0o602, 0o666])
def test_resume_refuses_a_profile_others_can_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: int
) -> None:
    opened = _resume_spy(monkeypatch)
    profile = _profile(tmp_path / "auto.json", mode)
    result = launcher.resume(
        "abc123",
        provider="claude",
        cwd=str(tmp_path),
        mcp_config=str(profile),
        trusted_profiles=[str(profile)],
    )
    assert result.ok is False and "writable by group or others" in result.message
    assert opened == []


def test_resume_refuses_a_profile_somebody_else_owns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    opened = _resume_spy(monkeypatch)
    profile = _profile(tmp_path / "auto.json")
    monkeypatch.setattr(os, "getuid", lambda: os.stat(profile).st_uid + 1)
    result = launcher.resume(
        "abc123",
        provider="claude",
        cwd=str(tmp_path),
        mcp_config=str(profile),
        trusted_profiles=[str(profile)],
    )
    assert result.ok is False and "not you" in result.message
    assert opened == []


@pytest.mark.parametrize("sid", ["-x", "--dangerously-skip-permissions", "a b", "abc\n"])
def test_resume_refuses_a_session_id_that_is_not_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sid: str
) -> None:
    opened = _resume_spy(monkeypatch)
    result = launcher.resume(sid, provider="claude", cwd=str(tmp_path))
    assert result.ok is False and "not a session id" in result.message
    assert opened == []


@pytest.mark.parametrize("run_id", ["DR-1.review.10-1\n", "nope", "DR-1.review.x;y"])
def test_resume_refuses_a_malformed_run_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_id: str
) -> None:
    opened = _resume_spy(monkeypatch)
    result = launcher.resume("abc123", provider="claude", cwd=str(tmp_path), run_id=run_id)
    assert result.ok is False and "not a flow run id" in result.message
    assert opened == []


def test_cli_resume_mcp_config_flag_trusts_that_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ephor import cli

    seen: dict[str, Any] = {}

    def fake_resume(session_id: str, **kwargs: Any) -> launcher.StartResult:
        seen.update(kwargs)
        return launcher.StartResult(True, "ok")

    from ephor.state.models import AgentState

    agent = AgentState(
        session_id="abc123", cwd=str(tmp_path), started_at="x", mcp_config="/p/a.json"
    )
    monkeypatch.setattr(cli, "_resolve_sid", lambda prefix: agent)
    monkeypatch.setattr(launcher, "resume", fake_resume)
    assert cli.main(["resume", "abc", "--mcp-config", "/p/a.json"]) == 0
    assert tuple(seen["trusted_profiles"]) == ("/p/a.json",)


def test_cli_resume_passes_the_sessions_launch_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ephor import cli
    from ephor.state.models import AgentState

    agent = AgentState(
        session_id="abc123",
        cwd=str(tmp_path),
        started_at="2026-11-20T00:00:00Z",
        provider="claude",
        flow_run="DR-1.review.10-1",
        flow="review",
        mcp_config="/p/auto.json",
    )
    seen: dict[str, Any] = {}

    def fake_resume(session_id: str, **kwargs: Any) -> launcher.StartResult:
        seen.update(kwargs)
        return launcher.StartResult(True, "ok")

    monkeypatch.setattr(cli, "_resolve_sid", lambda prefix: agent)
    monkeypatch.setattr(launcher, "resume", fake_resume)
    assert cli.main(["resume", "abc"]) == 0
    assert (seen["mcp_config"], seen["run_id"], seen["flow"]) == (
        "/p/auto.json",
        "DR-1.review.10-1",
        "review",
    )


def test_resume_reports_a_vanished_worktree(tmp_path: Path) -> None:
    result = launcher.resume("sid", provider="claude", cwd=str(tmp_path / "gone"))
    assert result.ok is False
    assert "no longer exists" in result.message


# --- environment files -----------------------------------------------------


def test_env_links_cover_nested_monorepo_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A monorepo keeps .env next to the app that reads it, not at the root."""
    monkeypatch.setenv("EPHOR_ENV_LINKS", "applications/api/.env, applications/ui/.env")
    repo = tmp_path / "repo"
    (repo / "applications" / "api").mkdir(parents=True)
    (repo / "applications" / "ui").mkdir(parents=True)
    (repo / "applications" / "api" / ".env").write_text("API=1")
    (repo / "applications" / "ui" / ".env").write_text("UI=1")
    target = tmp_path / "tree"
    target.mkdir()

    assert launcher.link_env_files(repo, target) == 2
    assert (target / "applications" / "api" / ".env").read_text() == "API=1"
    assert (target / "applications" / "ui" / ".env").is_symlink()


def test_env_links_skip_paths_that_climb_out_of_the_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EPHOR_ENV_LINKS", "../outside/.env, /etc/passwd")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / ".env").write_text("NOPE=1")
    repo = tmp_path / "repo"
    repo.mkdir()
    target = tmp_path / "tree"
    target.mkdir()

    assert launcher.link_env_files(repo, target) == 0
    assert not (target / ".env").exists()


def test_env_links_ignore_a_missing_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EPHOR_ENV_LINKS", "applications/api/.env")
    repo = tmp_path / "repo"
    repo.mkdir()
    target = tmp_path / "tree"
    target.mkdir()
    assert launcher.link_env_files(repo, target) == 0


# --- window shape ----------------------------------------------------------


def test_no_agent_opens_a_shell_and_still_declares_the_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    seen: dict[str, object] = {}

    def fake_window(
        name: str, cwd: Path, command: str, env: dict[str, str], **kwargs: object
    ) -> tuple[str, str, str]:
        seen.update({"name": name, "command": command, "env": env})
        return "@3", "%3", "ok"

    monkeypatch.setattr(launcher, "open_window", fake_window)
    monkeypatch.setenv("SHELL", "/bin/zsh")
    result = launcher.start("DR-1", base="main", cwd=repo, launch_agent=False)

    assert result.ok is True
    assert seen["command"] == "/bin/zsh"
    # The shell is where the operator starts an agent by hand: it carries the
    # ticket's OTel attribution as well as the ticket itself.
    assert seen["env"] == {"EPHOR_TICKET": "DR-1", "OTEL_RESOURCE_ATTRIBUTES": "ephor.ticket=DR-1"}


def test_window_name_can_be_overridden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    seen: dict[str, object] = {}
    monkeypatch.setattr(
        launcher,
        "open_window",
        lambda name, cwd, command, env, **kw: (seen.update({"name": name}), ("@1", "%1", "ok"))[1],
    )
    launcher.start("DR-1", base="main", cwd=repo, window_name="DR-1-add-retry")
    assert seen["name"] == "DR-1-add-retry"


# --- detached / targeted windows (flows) ----------------------------------


def _capture_run(monkeypatch: pytest.MonkeyPatch, stdout: str = "@4 %9", code: int = 0):
    calls: list[list[str]] = []

    def fake_run(args: list[str], cwd: str | None = None) -> tuple[int, str, str]:
        calls.append(args)
        return code, stdout, "boom" if code else ""

    monkeypatch.setattr(launcher, "_run", fake_run)
    return calls


def test_open_window_by_default_switches_to_the_window_in_the_current_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _capture_run(monkeypatch)
    window, pane, message = launcher.open_window("DR-1", tmp_path, "claude", {"A": "b c"})
    assert (window, pane) == ("@4", "%9")
    assert "@4" in message
    args = calls[0]
    assert "-d" not in args
    assert "-t" not in args
    assert args[args.index("-F") + 1] == "#{window_id} #{pane_id} #{session_name}:#{window_index}"
    assert args[-1] == "exec env A='b c' claude"


def test_open_window_names_the_session_it_opened_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dashboard outside tmux needs to be told where the window went."""
    _capture_run(monkeypatch, stdout="@34 %51 work:15\n")
    window, pane, message = launcher.open_window("DR-1", tmp_path, "claude", {})
    assert (window, pane, message) == ("@34", "%51", "opened tmux window work:15")


def test_open_window_detached_into_a_named_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A flow launch must not steal focus, and may target another session."""
    calls = _capture_run(monkeypatch)
    window, pane, _ = launcher.open_window(
        "flow:DR-1:review", tmp_path, "claude", {}, detached=True, target_session="work"
    )
    assert (window, pane) == ("@4", "%9")
    args = calls[0]
    assert "-d" in args
    # `=` forces an exact session match; tmux would otherwise fall back to a
    # prefix (`work-old`) and open the window somewhere nobody is looking.
    assert args[args.index("-t") + 1] == "=work:"
    assert args[args.index("-n") + 1] == "flow:DR-1:review"


def test_open_window_refuses_a_session_name_tmux_would_misread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _capture_run(monkeypatch)
    for bad in ("work:1", "a.b", "has space", "-x"):
        window, pane, message = launcher.open_window("w", tmp_path, "sh", {}, target_session=bad)
        assert window is None and pane == ""
        assert "invalid tmux session" in message
    assert calls == []


def test_open_window_reports_tmux_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _capture_run(monkeypatch, stdout="", code=1)
    window, pane, message = launcher.open_window("w", tmp_path, "sh", {})
    assert window is None and pane == ""
    assert "boom" in message


def test_open_window_tolerates_a_tmux_that_prints_no_pane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _capture_run(monkeypatch, stdout="@4")
    window, pane, _ = launcher.open_window("w", tmp_path, "sh", {})
    assert (window, pane) == ("@4", "")


def test_start_passes_detached_and_target_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    seen: dict[str, object] = {}

    def fake_window(
        name: str, cwd: Path, command: str, env: dict[str, str], **kwargs: object
    ) -> tuple[str, str, str]:
        seen.update(kwargs)
        seen["command"] = command
        return "@2", "%2", "ok"

    monkeypatch.setattr(launcher, "open_window", fake_window)
    result = launcher.start(
        "DR-1",
        base="main",
        cwd=repo,
        prompt="/review-pr DR-1",
        detached=True,
        target_session="work",
    )
    assert result.ok is True
    assert result.pane == "%2"
    assert seen["detached"] is True
    assert seen["target_session"] == "work"
    assert seen["command"] == DROP + "claude '/review-pr DR-1'"


def test_agent_invocation_quotes_the_prompt_and_declares_the_ticket() -> None:
    command, env = launcher.agent_invocation("claude", ticket="DR-1", prompt="it's $HOME")
    assert command == DROP + "claude 'it'\"'\"'s $HOME'"
    assert env == {
        "EPHOR_PROVIDER": "claude",
        "EPHOR_TICKET": "DR-1",
        "OTEL_RESOURCE_ATTRIBUTES": "ephor.ticket=DR-1",
    }
    command, env = launcher.agent_invocation("claude", ticket="")
    assert command == DROP + "claude"
    assert env == {"EPHOR_PROVIDER": "claude"}
    with pytest.raises(KeyError):
        launcher.agent_invocation("notanagent", ticket="DR-1")


# --- OTel attribution and MCP profiles ------------------------------------------------


def test_otel_attributes_append_to_an_existing_value_and_drop_stale_ephor_keys() -> None:
    value = launcher.otel_resource_attributes(
        ticket="DR-1",
        run_id="DR-1.review.10-1",
        flow="review",
        existing="service.name=api, ephor.ticket=DR-9,ephor.flow=old,team=core",
    )
    assert value == (
        "service.name=api,team=core,"
        "ephor.ticket=DR-1,ephor.run_id=DR-1.review.10-1,ephor.flow=review"
    )


def test_otel_attributes_read_the_environment_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "deployment.environment=dev")
    assert (
        launcher.otel_resource_attributes(ticket="DR-2")
        == "deployment.environment=dev,ephor.ticket=DR-2"
    )
    monkeypatch.delenv("OTEL_RESOURCE_ATTRIBUTES")
    assert launcher.otel_resource_attributes(ticket="DR-2") == "ephor.ticket=DR-2"
    # Nothing of ours to add: the inherited value is left exactly as it was.
    assert launcher.otel_resource_attributes(ticket="", existing="a=b") == "a=b"


def test_otel_values_are_percent_encoded_per_the_spec() -> None:
    # Space, quote, comma, semicolon, backslash, '%' and '=' all encode; so
    # does anything outside printable ASCII.
    assert launcher.otel_escape('a b,c=d;e%"\\é') == "a%20b%2Cc%3Dd%3Be%25%22%5C%C3%A9"
    assert launcher.otel_escape("DR-1.review.10-1") == "DR-1.review.10-1"


def test_agent_invocation_names_the_flow_run_for_otel() -> None:
    _, env = launcher.agent_invocation(
        "codex", ticket="DR-1", run_id="DR-1.review.10-1", flow="review"
    )
    assert env["OTEL_RESOURCE_ATTRIBUTES"] == (
        "ephor.ticket=DR-1,ephor.run_id=DR-1.review.10-1,ephor.flow=review"
    )
    # Telemetry itself is never switched on by ephor.
    assert "CLAUDE_CODE_ENABLE_TELEMETRY" not in env


def test_a_launch_tells_the_hook_its_run_flow_and_mcp_profile() -> None:
    _, env = launcher.agent_invocation(
        "claude",
        ticket="DR-1",
        run_id="DR-1.self.review.10-1",
        flow="self.review",
        mcp_config="/p/auto.json",
    )
    # The flow as given, even one whose name a run id cannot be split on.
    assert env["EPHOR_FLOW"] == "self.review"
    assert env["EPHOR_FLOW_RUN"] == "DR-1.self.review.10-1"
    assert env["EPHOR_MCP_CONFIG"] == "/p/auto.json"
    assert "ephor.flow=self.review" in env["OTEL_RESOURCE_ATTRIBUTES"]


def test_mcp_config_is_appended_after_the_prompt_for_claude_only() -> None:
    command, env = launcher.agent_invocation(
        "claude", ticket="DR-1", prompt="/review-pr DR-1", mcp_config="~/profiles/auto.json"
    )
    home = str(Path("~").expanduser())
    # After the prompt: --mcp-config takes any number of values.
    assert command == (
        f"{DROP}claude '/review-pr DR-1' --strict-mcp-config --mcp-config {home}/profiles/auto.json"
    )
    assert env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    command, env = launcher.agent_invocation("codex", ticket="DR-1", mcp_config="/x.json")
    assert command == DROP + "codex"
    assert "ENABLE_CLAUDEAI_MCP_SERVERS" not in env


def test_start_passes_the_flow_run_and_mcp_profile_to_the_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    seen: dict[str, Any] = {}

    def fake_window(
        name: str, cwd: Path, command: str, env: dict[str, str], **_: object
    ) -> tuple[str, str, str]:
        seen.update(command=command, env=env)
        return "@1", "%1", "opened"

    monkeypatch.setattr(launcher, "open_window", fake_window)
    result = launcher.start(
        "DR-1",
        base="main",
        cwd=repo,
        prompt="/implement DR-1",
        extra_env={"EPHOR_FLOW_RUN": "DR-1.impl.3-1"},
        flow="impl",
        mcp_config="/etc/auto.json",
    )
    assert result.ok is True
    assert seen["command"].endswith("--strict-mcp-config --mcp-config /etc/auto.json")
    assert seen["env"]["OTEL_RESOURCE_ATTRIBUTES"] == (
        "ephor.ticket=DR-1,ephor.run_id=DR-1.impl.3-1,ephor.flow=impl"
    )


# --- tmux format injection (H5) ---------------------------------------------


def test_open_window_escapes_formats_in_the_name_and_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tmux expands ``-n`` and ``-c`` as formats, where ``#(cmd)`` runs ``cmd``."""
    calls = _capture_run(monkeypatch)
    hostile = tmp_path / "#(touch pwned)"
    launcher.open_window("#(id)#{pane_id}", hostile, "sh", {})
    args = calls[0]
    assert args[args.index("-n") + 1] == "##(id)##{pane_id}"
    assert args[args.index("-c") + 1] == str(tmp_path / "##(touch pwned)")


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux not installed")
def test_open_window_does_not_run_a_command_hidden_in_the_directory_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end against a private tmux server: the directory is entered, not run."""
    # A unix socket path is limited to ~104 bytes; pytest's macOS tmp_path is
    # longer than that, so the private tmux server gets a short directory.
    sock_dir = Path(tempfile.mkdtemp(prefix="eph", dir="/tmp"))
    monkeypatch.setenv("TMUX_TMPDIR", str(sock_dir))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    marker = tmp_path / "PWNED"
    # No "/" in a directory name, so the payload finds its target through
    # the environment the tmux server inherits.
    monkeypatch.setenv("EPHOR_H5_MARKER", str(marker))
    payload = "#(touch $EPHOR_H5_MARKER)"
    hostile = tmp_path / payload
    hostile.mkdir()
    tmux = ["tmux", "-f", "/dev/null"]
    subprocess.run([*tmux, "new-session", "-d", "-s", "h5probe", "sleep 30"], check=True)
    try:
        window, pane, _ = launcher.open_window(
            payload, hostile, "sleep 30", {}, detached=True, target_session="h5probe"
        )
        assert window is not None
        time.sleep(1.0)  # #() jobs run asynchronously
        info = subprocess.run(
            [*tmux, "display-message", "-p", "-t", pane, "#{pane_current_path}\t#{window_name}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.rstrip("\n")
        # Newer tmux backslash-escapes "$" in format output; the point is that
        # the directory is entered and the payload never runs.
        assert info.replace("\\$", "$") == f"{hostile}\t{payload}"
        assert not marker.exists()
    finally:
        subprocess.run([*tmux, "kill-server"], check=False, capture_output=True)
        shutil.rmtree(sock_dir, ignore_errors=True)


# --- secrets stay out of agents ------------------------------------------------


def test_every_agent_launch_unsets_the_tokens_ephor_holds() -> None:
    command, env = launcher.agent_invocation("claude", ticket="DR-1", prompt="/x")
    assert command == DROP + "claude /x"
    assert not set(env) & set(launcher.DEFAULT_ENV_DROP)


@pytest.mark.skipif(not shutil.which("env"), reason="no env(1)")
def test_the_agent_process_really_starts_without_them(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the launch line through a shell, with a stand-in for the agent binary."""
    for name in launcher.DEFAULT_ENV_DROP:
        monkeypatch.setenv(name, "secret")
    monkeypatch.setenv("KEEP_ME", "yes")
    command, _ = launcher.agent_invocation("claude", ticket="DR-1")
    shown = subprocess.run(
        ["sh", "-c", command.replace("claude", "printenv", 1)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "secret" not in shown
    assert "KEEP_ME=yes" in shown


def test_flows_env_drop_extends_the_defaults(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "board.toml").write_text('[flows]\nenv_drop = ["GH_TOKEN", "JIRA_API_TOKEN"]\n')
    names = launcher.agent_env_drop()
    assert names == (*launcher.DEFAULT_ENV_DROP, "GH_TOKEN")
    command, _ = launcher.agent_invocation("codex", ticket="DR-1")
    assert command == DROP.rstrip() + " -u GH_TOKEN codex"


def test_env_drop_must_be_variable_names() -> None:
    from ephor import board

    config = board.parse({"flows": {"env_drop": ["OK", "not ok"]}})
    assert any("env_drop must be a list" in e for e in config.flow_errors)


def test_valid_branch_accepts_a_prefixed_name_and_rejects_junk() -> None:
    assert launcher.valid_branch("bbissell/MC-123")
    assert launcher.valid_branch("DR-1-add-thing")
    for bad in ("", "-rf", "has space", "a..b", "ends/", "trailing.lock", "bad~name"):
        assert not launcher.valid_branch(bad), bad


def test_ensure_worktree_uses_an_explicit_branch_over_ticket_and_title(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    target, message = launcher.ensure_worktree(
        repo, "MC-123", title="ignored title", base="main", branch="bbissell/MC-123"
    )
    assert target is not None
    assert "bbissell/MC-123" in message
    assert launcher.branch_exists(repo, "bbissell/MC-123")
    assert not launcher.branch_exists(repo, "MC-123")
    assert not launcher.branch_exists(repo, "MC-123-ignored-title")
    # The worktree directory stays keyed by the ticket, whatever the branch is.
    assert target == launcher.worktree_path(repo, "MC-123")


def test_ensure_worktree_refuses_an_invalid_explicit_branch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    target, message = launcher.ensure_worktree(repo, "MC-1", base="main", branch="bad name")
    assert target is None
    assert "not a valid branch name" in message
    assert not launcher.worktree_path(repo, "MC-1").exists()


def test_ensure_worktree_adopts_an_existing_explicit_branch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    subprocess.run(
        ["git", "-C", str(repo), "branch", "bbissell/MC-5"],
        check=True,
        capture_output=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    target, message = launcher.ensure_worktree(repo, "MC-5", base="main", branch="bbissell/MC-5")
    assert target is not None
    assert "existing branch bbissell/MC-5" in message


def test_ensure_worktree_reuse_notes_a_different_branch(tmp_path: Path) -> None:
    """Reusing a tree that is on another branch is allowed, but it must say so."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    first, _ = launcher.ensure_worktree(repo, "MC-7", base="main")  # bare-key branch
    assert first is not None
    again, message = launcher.ensure_worktree(repo, "MC-7", base="main", branch="bbissell/MC-7")
    assert again == first
    assert "reusing" in message
    assert "not the requested 'bbissell/MC-7'" in message


def test_start_dry_run_reports_the_explicit_branch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    result = launcher.start("MC-9", cwd=repo, dry_run=True, branch="bbissell/MC-9")
    assert result.ok
    assert result.branch == "bbissell/MC-9"
    assert "bbissell/MC-9" in result.message


def test_start_refuses_an_invalid_branch_before_touching_anything(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    result = launcher.start("MC-9", cwd=repo, dry_run=True, branch="-bad")
    assert result.ok is False
    assert "not a valid branch name" in result.message
