"""Worktree lifecycle tests.

These use a real throwaway git repo under pytest's tmp_path — git's behaviour around
already-registered worktrees and reused branches is precisely what we need to pin down,
and a mock would assert nothing about it.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from orchestra.workspace import Worktree, capture_diff, ensure_worktree, remove_worktree


def _run(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)
    return proc.stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _run(r, "init", "-b", "main")
    _run(r, "config", "user.email", "t@t.t")
    _run(r, "config", "user.name", "t")
    (r / "a.txt").write_text("hello\n")
    _run(r, "add", "-A")
    _run(r, "commit", "-m", "init")
    return r


@pytest.fixture
def runs_root(tmp_path: Path) -> Path:
    return tmp_path / "runs"


def _worktree_paths(repo: Path) -> list[str]:
    out = _run(repo, "worktree", "list", "--porcelain")
    return [line.split(" ", 1)[1] for line in out.splitlines() if line.startswith("worktree ")]


def _commit_in(wt: Worktree, message: str) -> None:
    _run(wt.path, "config", "user.email", "t@t.t")
    _run(wt.path, "config", "user.name", "t")
    _run(wt.path, "add", "-A")
    _run(wt.path, "commit", "-m", message)


# --- creation ----------------------------------------------------------------------


def test_creates_worktree_on_its_own_branch(repo: Path, runs_root: Path) -> None:
    wt = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    assert wt.path.is_dir()
    assert (wt.path / "a.txt").read_text() == "hello\n"
    assert wt.branch == "orchestra/r1/item-1"
    assert wt.path == (runs_root.resolve() / "r1" / "item-1" / "worktree")
    assert _run(wt.path, "rev-parse", "--abbrev-ref", "HEAD").strip() == "orchestra/r1/item-1"


def test_separate_items_get_separate_worktrees(repo: Path, runs_root: Path) -> None:
    one = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    two = ensure_worktree(repo, "r1", "item-2", "main", runs_root)
    assert one.path != two.path
    assert one.branch != two.branch
    (one.path / "a.txt").write_text("only in one\n")
    assert (two.path / "a.txt").read_text() == "hello\n"
    assert (repo / "a.txt").read_text() == "hello\n"


# --- idempotence: the whole point of this module -----------------------------------


def test_ensure_is_idempotent_does_not_raise_and_returns_same_path(
    repo: Path, runs_root: Path
) -> None:
    """LangGraph re-runs the node on every interrupt resume, with identical arguments."""
    first = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    second = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    third = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    assert second == first
    assert third == first
    assert second.path == first.path
    assert second.branch == first.branch


def test_ensure_does_not_destroy_uncommitted_work(repo: Path, runs_root: Path) -> None:
    first = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    (first.path / "scratch.txt").write_text("work in progress\n")
    (first.path / "a.txt").write_text("hello\nedited\n")

    second = ensure_worktree(repo, "r1", "item-1", "main", runs_root)

    assert second.path == first.path
    assert (second.path / "scratch.txt").read_text() == "work in progress\n"
    assert (second.path / "a.txt").read_text() == "hello\nedited\n"


def test_ensure_does_not_destroy_committed_work(repo: Path, runs_root: Path) -> None:
    first = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    (first.path / "feature.txt").write_text("shipped\n")
    _commit_in(first, "agent work")
    head = _run(first.path, "rev-parse", "HEAD").strip()

    second = ensure_worktree(repo, "r1", "item-1", "main", runs_root)

    assert _run(second.path, "rev-parse", "HEAD").strip() == head
    assert (second.path / "feature.txt").read_text() == "shipped\n"


def test_ensure_does_not_register_a_duplicate_worktree(repo: Path, runs_root: Path) -> None:
    ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    before = _worktree_paths(repo)
    ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    assert _worktree_paths(repo) == before
    assert len(before) == 2  # the main checkout plus ours


def test_ensure_reuses_branch_after_cleanup(repo: Path, runs_root: Path) -> None:
    """After remove_worktree the branch survives; the directory does not."""
    first = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    (first.path / "feature.txt").write_text("shipped\n")
    _commit_in(first, "agent work")
    head = _run(first.path, "rev-parse", "HEAD").strip()
    remove_worktree(first, repo)
    assert not first.path.exists()

    again = ensure_worktree(repo, "r1", "item-1", "main", runs_root)

    assert again.path == first.path
    assert again.branch == first.branch
    assert _run(again.path, "rev-parse", "HEAD").strip() == head, "branch history was lost"
    assert (again.path / "feature.txt").read_text() == "shipped\n"


def test_ensure_recovers_from_directory_deleted_behind_gits_back(
    repo: Path, runs_root: Path
) -> None:
    """A crashed run can leave git's worktree registry pointing at a vanished directory."""
    first = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    shutil.rmtree(first.path)

    again = ensure_worktree(repo, "r1", "item-1", "main", runs_root)

    assert again.path == first.path
    assert (again.path / "a.txt").read_text() == "hello\n"


# --- diffs -------------------------------------------------------------------------


def test_capture_diff_returns_uncommitted_changes(repo: Path, runs_root: Path) -> None:
    wt = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    (wt.path / "a.txt").write_text("hello\nworld\n")
    diff = capture_diff(wt, "main")
    assert "+world" in diff
    assert "a.txt" in diff


def test_capture_diff_returns_untracked_files(repo: Path, runs_root: Path) -> None:
    wt = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    (wt.path / "brand_new.py").write_text("print('hi')\n")
    diff = capture_diff(wt, "main")
    assert "brand_new.py" in diff
    assert "+print('hi')" in diff


def test_capture_diff_returns_committed_changes(repo: Path, runs_root: Path) -> None:
    wt = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    (wt.path / "a.txt").write_text("hello\nworld\n")
    _commit_in(wt, "agent committed its work")
    diff = capture_diff(wt, "main")
    assert "+world" in diff


def test_capture_diff_returns_committed_and_uncommitted_together(
    repo: Path, runs_root: Path
) -> None:
    wt = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    (wt.path / "a.txt").write_text("hello\ncommitted\n")
    _commit_in(wt, "half the work")
    (wt.path / "b.txt").write_text("still dirty\n")
    diff = capture_diff(wt, "main")
    assert "+committed" in diff
    assert "+still dirty" in diff


def test_capture_diff_is_empty_when_nothing_changed(repo: Path, runs_root: Path) -> None:
    wt = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    assert capture_diff(wt, "main") == ""


def test_capture_diff_is_repeatable(repo: Path, runs_root: Path) -> None:
    """Called from a node that re-runs on resume, so it must not consume its own input."""
    wt = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    (wt.path / "a.txt").write_text("hello\nworld\n")
    assert capture_diff(wt, "main") == capture_diff(wt, "main")


# --- removal -----------------------------------------------------------------------


def test_remove_worktree_cleans_up(repo: Path, runs_root: Path) -> None:
    wt = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    remove_worktree(wt, repo)
    assert not wt.path.exists()
    assert str(wt.path) not in _worktree_paths(repo)


def test_remove_worktree_discards_dirty_state(repo: Path, runs_root: Path) -> None:
    wt = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    (wt.path / "untracked.txt").write_text("junk\n")
    (wt.path / "a.txt").write_text("modified\n")
    remove_worktree(wt, repo)
    assert not wt.path.exists()


def test_remove_worktree_is_idempotent(repo: Path, runs_root: Path) -> None:
    wt = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    remove_worktree(wt, repo)
    remove_worktree(wt, repo)
    assert not wt.path.exists()


def test_remove_worktree_keeps_the_main_checkout(repo: Path, runs_root: Path) -> None:
    wt = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    remove_worktree(wt, repo)
    assert (repo / "a.txt").read_text() == "hello\n"
    assert _worktree_paths(repo) == [str(repo.resolve())]
