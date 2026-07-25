"""Git worktree lifecycle.

Every function here re-runs on interrupt resume: LangGraph replays a node from the top when
resuming, and a subgraph interrupt replays the *parent* node too. So nothing here may assume
it is being called for the first time. See design spec §7.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Worktree:
    path: Path
    branch: str


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {cwd}: {proc.stderr.strip()}")
    return proc.stdout


def _branch_exists(repo: Path, branch: str) -> bool:
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def worktree_path(runs_root: Path, run_id: str, item_id: str) -> Path:
    return Path(runs_root).resolve() / run_id / item_id / "worktree"


def branch_name(run_id: str, item_id: str) -> str:
    return f"orchestra/{run_id}/{item_id}"


def ensure_worktree(
    repo: Path, run_id: str, item_id: str, base_ref: str, runs_root: Path
) -> Worktree:
    """Check before create. Called repeatedly with identical arguments during normal operation.

    A second call must not raise, must return the same path, and must leave whatever the agent
    has already done in that worktree untouched.
    """
    repo = Path(repo).resolve()
    branch = branch_name(run_id, item_id)
    path = worktree_path(runs_root, run_id, item_id)

    if (path / ".git").exists():
        # Ours already, with the agent's work in it. Touching it is the bug we are avoiding.
        return Worktree(path=path, branch=branch)

    # A crashed run can leave the registry pointing at a directory that no longer exists;
    # git then refuses to re-add that path until the stale entry is dropped.
    _git(repo, "worktree", "prune")

    if path.exists():
        shutil.rmtree(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    if _branch_exists(repo, branch):
        # Cleanup removes the directory but keeps the branch; reattach rather than restart.
        _git(repo, "worktree", "add", str(path), branch)
    else:
        _git(repo, "worktree", "add", "-b", branch, str(path), base_ref)

    return Worktree(path=path, branch=branch)


def capture_diff(wt: Worktree, base_ref: str) -> str:
    """Everything the agent changed against `base_ref`, committed or not.

    Staging first is what makes untracked files visible to `git diff`; an implementing agent
    routinely leaves new files uncommitted.
    """
    _git(wt.path, "add", "-A")
    return _git(wt.path, "diff", "--cached", base_ref)


def remove_worktree(wt: Worktree, repo: Path) -> None:
    """Drop the worktree directory, keeping the branch so the work is still recoverable."""
    repo = Path(repo).resolve()
    if wt.path.exists():
        _git(repo, "worktree", "remove", "--force", str(wt.path))
    _git(repo, "worktree", "prune")
