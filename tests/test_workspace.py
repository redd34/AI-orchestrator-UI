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

from orchestra.workspace import (
    Worktree,
    capture_diff,
    ensure_worktree,
    purge_item,
    remove_worktree,
    reset_worktree,
)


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


# --- reset -------------------------------------------------------------------------


def test_reset_discards_modified_and_untracked_files(repo: Path, runs_root: Path) -> None:
    wt = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    (wt.path / "a.txt").write_text("the agent broke this\n")
    (wt.path / "junk.txt").write_text("scratch\n")
    (wt.path / "sub").mkdir()
    (wt.path / "sub" / "deep.txt").write_text("nested scratch\n")

    reset_worktree(wt, "main")

    assert (wt.path / "a.txt").read_text() == "hello\n"
    assert not (wt.path / "junk.txt").exists()
    assert not (wt.path / "sub").exists()


def test_reset_discards_committed_work_back_to_base_ref(repo: Path, runs_root: Path) -> None:
    wt = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    base = _run(repo, "rev-parse", "main").strip()
    (wt.path / "feature.txt").write_text("shipped\n")
    _commit_in(wt, "agent work")
    assert _run(wt.path, "rev-parse", "HEAD").strip() != base

    reset_worktree(wt, "main")

    assert _run(wt.path, "rev-parse", "HEAD").strip() == base
    assert not (wt.path / "feature.txt").exists()
    assert capture_diff(wt, "main") == ""


def test_reset_is_a_no_op_on_a_clean_worktree(repo: Path, runs_root: Path) -> None:
    wt = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    head = _run(wt.path, "rev-parse", "HEAD").strip()

    reset_worktree(wt, "main")
    reset_worktree(wt, "main")

    assert _run(wt.path, "rev-parse", "HEAD").strip() == head
    assert (wt.path / "a.txt").read_text() == "hello\n"


def test_reset_keeps_gitignored_files(repo: Path, runs_root: Path) -> None:
    """`git clean -fdx` would take these; the user may well care about a .env or a venv."""
    (repo / ".gitignore").write_text("secrets.env\n")
    _run(repo, "add", "-A")
    _run(repo, "-c", "user.email=t@t.t", "-c", "user.name=t", "commit", "-m", "ignore")
    wt = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    (wt.path / "secrets.env").write_text("TOKEN=1\n")

    reset_worktree(wt, "main")

    assert (wt.path / "secrets.env").read_text() == "TOKEN=1\n"


def test_reset_leaves_the_target_repo_alone(repo: Path, runs_root: Path) -> None:
    wt = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    (repo / "user_scratch.txt").write_text("mine\n")
    (wt.path / "a.txt").write_text("changed\n")

    reset_worktree(wt, "main")

    assert (repo / "user_scratch.txt").read_text() == "mine\n"


# --- purge -------------------------------------------------------------------------


def test_purge_item_removes_the_worktree_and_the_branch(repo: Path, runs_root: Path) -> None:
    wt = ensure_worktree(repo, "r1", "item-1", "main", runs_root)

    did = purge_item(runs_root, "r1", "item-1", repo)

    assert not wt.path.exists()
    assert _worktree_paths(repo) == [str(repo.resolve())]
    assert "orchestra/r1/item-1" not in _run(repo, "branch", "--list")
    assert any("worktree" in line for line in did)
    assert any("orchestra/r1/item-1" in line for line in did)


def test_purge_item_keeps_the_branch_when_asked(repo: Path, runs_root: Path) -> None:
    wt = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    (wt.path / "feature.txt").write_text("shipped\n")
    _commit_in(wt, "agent work")

    purge_item(runs_root, "r1", "item-1", repo, keep_branch=True)

    assert not wt.path.exists()
    assert "orchestra/r1/item-1" in _run(repo, "branch", "--list")


def test_purge_item_survives_a_hand_deleted_worktree_directory(repo: Path, runs_root: Path) -> None:
    """Verified with real git: after `rm -rf` the repo still lists the worktree as
    `prunable`, and `git branch -D` refuses with "used by worktree" until it is pruned."""
    wt = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    shutil.rmtree(wt.path)

    purge_item(runs_root, "r1", "item-1", repo)

    assert _worktree_paths(repo) == [str(repo.resolve())]
    assert "orchestra/r1/item-1" not in _run(repo, "branch", "--list")


def test_purge_item_is_idempotent(repo: Path, runs_root: Path) -> None:
    ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    purge_item(runs_root, "r1", "item-1", repo)
    did = purge_item(runs_root, "r1", "item-1", repo)
    assert did, "a second purge still reports what it found"
    assert _worktree_paths(repo) == [str(repo.resolve())]


def test_purge_item_on_an_item_that_never_existed(repo: Path, runs_root: Path) -> None:
    did = purge_item(runs_root, "r1", "ghost", repo)
    assert did
    assert _worktree_paths(repo) == [str(repo.resolve())]


def test_purge_item_leaves_other_items_alone(repo: Path, runs_root: Path) -> None:
    one = ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    two = ensure_worktree(repo, "r1", "item-2", "main", runs_root)

    purge_item(runs_root, "r1", "item-1", repo)

    assert not one.path.exists()
    assert two.path.is_dir()
    assert "orchestra/r1/item-2" in _run(repo, "branch", "--list")


def test_purge_item_reports_rather_than_raises_when_the_repo_is_gone(
    repo: Path, runs_root: Path, tmp_path: Path
) -> None:
    ensure_worktree(repo, "r1", "item-1", "main", runs_root)
    did = purge_item(runs_root, "r1", "item-1", tmp_path / "vanished-repo")
    assert did, "cleanup over partial state must report, not explode"


def test_commit_worktree_commits_everything_and_is_idempotent(repo, tmp_path):
    """No prompt asks an agent to commit, so without this the branch tip stays at
    base_ref and deleting the worktree destroys the entire change."""
    from orchestra.workspace import commit_worktree, ensure_worktree

    wt = ensure_worktree(repo, "r-c", "i-c", "main", tmp_path / "runs")
    before = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=wt.path, capture_output=True, text=True
    ).stdout.strip()

    (wt.path / "added.py").write_text("x = 1\n")
    (wt.path / "a.txt").write_text("changed\n")
    assert commit_worktree(wt, "i-c: do the thing") is True

    after = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=wt.path, capture_output=True, text=True
    ).stdout.strip()
    assert after != before, "the branch tip did not move"
    assert not subprocess.run(
        ["git", "status", "--porcelain"], cwd=wt.path, capture_output=True, text=True
    ).stdout.strip(), "the worktree is still dirty after committing"
    # The whole point: the work survives losing the worktree.
    names = subprocess.run(
        ["git", "show", "--name-only", "--format=", "HEAD"],
        cwd=wt.path,
        capture_output=True,
        text=True,
    ).stdout.split()
    assert "added.py" in names and "a.txt" in names

    # finalize re-runs on replay, so a second call must be a no-op rather than an error.
    assert commit_worktree(wt, "i-c: do the thing") is False


# --- the notes channel -----------------------------------------------------


def test_setup_excludes_the_notes_directory_from_git(repo, runs_root):
    """`local/` is the two agents' private channel. It must never reach a diff or a
    commit, and the operator's own .gitignore is not ours to edit."""
    wt = ensure_worktree(repo, "r1", "i1", "main", runs_root)
    exclude = Path(
        _run(wt.path, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude").strip()
    )
    assert "local/" in exclude.read_text().splitlines()


def test_the_notes_file_never_reaches_the_captured_diff(repo, runs_root):
    """capture_diff stages everything first, so an unexcluded notes file would land in
    the artifact the reviewer reads — and then in the finalize commit."""
    wt = ensure_worktree(repo, "r1", "i1", "main", runs_root)
    (wt.path / "local").mkdir(exist_ok=True)
    (wt.path / "local" / "dev_notes.md").write_text("# Dev notes\n\nprivate\n")
    (wt.path / "b.txt").write_text("real work\n")

    diff = capture_diff(wt, "main")
    assert "b.txt" in diff
    assert "dev_notes" not in diff
    # git status is what an operator runs to check the worktree is clean of it.
    assert "local/" not in _run(wt.path, "status", "--porcelain")


def test_the_exclude_entry_is_not_duplicated_on_re_setup(repo, runs_root):
    """ensure_worktree is called again on every interrupt resume; an append that did not
    check first would grow the file without bound."""
    ensure_worktree(repo, "r1", "i1", "main", runs_root)
    wt = ensure_worktree(repo, "r1", "i1", "main", runs_root)
    exclude = Path(
        _run(wt.path, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude").strip()
    )
    assert exclude.read_text().splitlines().count("local/") == 1
