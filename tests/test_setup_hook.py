"""Per-repo worktree setup: opt-in, trusted-file only, retried until it succeeds."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ephor import launcher, setup_hook
from tests.test_launcher import _init_repo


def _write(path: Path, text: str, mode: int = 0o600) -> Path:
    path.write_text(text)
    path.chmod(mode)
    return path


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "cfg"
    d.mkdir()
    monkeypatch.setenv("EPHOR_CONFIG_DIR", str(d))
    return d / "setup.toml"


def test_no_file_or_no_entry_means_no_setup(cfg: Path, tmp_path: Path) -> None:
    root = tmp_path / "nexus"
    assert setup_hook.command_for(root) == ("", "")
    _write(cfg, '[setup]\nother = "make"\n')
    assert setup_hook.command_for(root) == ("", "")


def test_entry_matches_directory_name_or_absolute_path(cfg: Path, tmp_path: Path) -> None:
    root = tmp_path / "nexus"
    _write(cfg, '[setup]\nnexus = "npm run init"\n')
    assert setup_hook.command_for(root) == ("npm run init", "")
    _write(cfg, f'[setup]\n"{root}" = "make boot"\nnexus = "npm run init"\n')
    assert setup_hook.command_for(root) == ("make boot", "")


def test_untrusted_or_malformed_file_is_a_problem_not_a_skip(cfg: Path, tmp_path: Path) -> None:
    root = tmp_path / "nexus"
    _write(cfg, '[setup]\nnexus = "x"\n', mode=0o666)
    assert "writable by group or others" in setup_hook.command_for(root)[1]
    _write(cfg, "[setup\n")
    assert "not valid TOML" in setup_hook.command_for(root)[1]
    _write(cfg, "[setup]\nnexus = 3\n")
    assert "non-empty command string" in setup_hook.command_for(root)[1]


def test_run_exports_context_and_marks_success_so_it_runs_once(cfg: Path, tmp_path: Path) -> None:
    root = tmp_path / "nexus"
    _init_repo(root)
    tree = tmp_path / "tree"
    os.system(f"git -C {root} worktree add -q {tree} -b b1")  # noqa: S605
    out = tmp_path / "out.txt"
    _write(
        cfg,
        f'[setup]\nnexus = "echo $EPHOR_TICKET $EPHOR_BRANCH $EPHOR_WORKTREE >> {out}"\n',
    )
    first = setup_hook.run(root, tree, ticket="MN-1", branch="b1")
    assert first.ok and first.ran
    assert out.read_text().split() == ["MN-1", "b1", str(tree)]
    second = setup_hook.run(root, tree, ticket="MN-1", branch="b1")
    assert second.ok and not second.ran
    assert len(out.read_text().splitlines()) == 1


def test_failed_setup_reports_the_tail_and_is_retried(cfg: Path, tmp_path: Path) -> None:
    root = tmp_path / "nexus"
    _init_repo(root)
    tree = tmp_path / "tree"
    os.system(f"git -C {root} worktree add -q {tree} -b b1")  # noqa: S605
    _write(cfg, '[setup]\nnexus = "echo boom >&2; exit 3"\n')
    res = setup_hook.run(root, tree, ticket="MN-1", branch="b1")
    assert not res.ok and "exit 3" in res.message and "boom" in res.message
    assert not setup_hook.marker_path(tree).exists()  # type: ignore[union-attr]


def test_start_fails_before_the_window_when_setup_fails_and_no_setup_skips_it(
    cfg: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "nexus"
    _init_repo(repo)
    _write(cfg, '[setup]\nnexus = "exit 1"\n')
    opened: list[str] = []
    monkeypatch.setattr(
        launcher, "open_window", lambda *a, **k: (opened.append("w"), ("@1", "%1", "ok"))[1]
    )
    bad = launcher.start("MN-5", base="main", cwd=repo)
    assert not bad.ok and "setup" in bad.message and bad.worktree
    assert opened == []
    ok = launcher.start("MN-5", base="main", cwd=repo, run_setup=False)
    assert ok.ok and opened == ["w"]


def test_dry_run_mentions_the_setup_command(cfg: Path, tmp_path: Path) -> None:
    repo = tmp_path / "nexus"
    _init_repo(repo)
    _write(cfg, '[setup]\nnexus = "npm run worktree:init"\n')
    res = launcher.start("MN-5", cwd=repo, dry_run=True)
    assert "run `npm run worktree:init`" in res.message
