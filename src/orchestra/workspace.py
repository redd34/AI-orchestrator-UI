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


# The two agents' private channel inside the worktree. `dev_notes.md` lives here, and
# the whole directory is excluded so nothing written to it can reach a diff or a commit.
NOTES_DIR = "local"
NOTES_FILE = "dev_notes.md"


NOTES_HEADING = """# Dev notes

A shared scratchpad for the implementer and the reviewer. Git never sees it.

Append; never rewrite or delete what the other agent wrote. Sign each entry with the
role and iteration that wrote it, e.g. `## implement v2`.

The implementer may ask for a deeper review with an HTML-comment depth marker; its prompt
carries the exact syntax. A marker can only raise the depth the orchestrator picked, never
lower it. Deliberately not spelled out here: this heading is inside the file the depth
parser reads, and an example would be indistinguishable from a real request.
"""


def dev_notes_path(worktree: Path) -> Path:
    return Path(worktree) / NOTES_DIR / NOTES_FILE


def ensure_dev_notes(worktree: Path) -> Path:
    """Create the notes file with its heading if it is not there yet, and return it.

    The orchestrator owns creation so neither agent has to handle "does it exist yet".
    Create-if-missing, never rewrite: the file is the record of an exchange that spans
    every round of the loop, and this runs again before each one.
    """
    path = dev_notes_path(worktree)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(NOTES_HEADING, encoding="utf-8")
    return path


def _exclude_notes_dir(wt_path: Path) -> None:
    """Keep `local/` out of git without touching a tracked file.

    `.git/info/exclude` and not `.gitignore`: the operator's ignore file is theirs, is
    tracked, and would carry our bookkeeping into their history. capture_diff stages
    everything before diffing, so an unexcluded notes file would land in the artifact the
    reviewer reads and then in the finalize commit.

    Idempotent because ensure_worktree re-runs on every interrupt resume — a bare append
    would grow this file once per resume, forever.
    """
    proc = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"],
        cwd=str(wt_path),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return
    exclude = Path(proc.stdout.strip())
    entry = f"{NOTES_DIR}/"
    existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if entry in existing.splitlines():
        return
    exclude.parent.mkdir(parents=True, exist_ok=True)
    prefix = "" if not existing or existing.endswith("\n") else "\n"
    with exclude.open("a", encoding="utf-8") as fh:
        fh.write(f"{prefix}{entry}\n")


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
        # Ours already, with the agent's work in it. Touching it is the bug we are avoiding —
        # the exclude entry is the one exception, because it is idempotent and because a
        # worktree created before the notes channel existed still needs it.
        _exclude_notes_dir(path)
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

    _exclude_notes_dir(path)
    return Worktree(path=path, branch=branch)


def capture_diff(wt: Worktree, base_ref: str) -> str:
    """Everything the agent changed against `base_ref`, committed or not.

    Staging first is what makes untracked files visible to `git diff`; an implementing agent
    routinely leaves new files uncommitted.
    """
    _git(wt.path, "add", "-A")
    return _git(wt.path, "diff", "--cached", base_ref)


def commit_worktree(wt: Worktree, message: str) -> bool:
    """Commit everything in the worktree. True if a commit was made.

    Without this the branch is a lie. No prompt asks an agent to commit, so the branch tip
    stays at `base_ref` and the entire change lives as uncommitted worktree state: `git
    merge` is a no-op, and `remove_worktree`'s promise that the branch keeps the work
    recoverable is false in the normal case — which matters a great deal now that
    `orchestra rm` deletes worktrees for a living.

    Idempotent: a second call on a clean tree commits nothing and returns False, which is
    what makes it safe in `finalize`, a node that re-runs on every replay.
    """
    _git(wt.path, "add", "-A")
    if not _git(wt.path, "status", "--porcelain").strip():
        return False
    _git(wt.path, "commit", "-m", message, "--no-verify")
    return True


def remove_worktree(wt: Worktree, repo: Path) -> None:
    """Drop the worktree directory, keeping the branch so the work is still recoverable.

    "Recoverable" is only true for work that was committed — see `commit_worktree`.
    """
    repo = Path(repo).resolve()
    if wt.path.exists():
        _git(repo, "worktree", "remove", "--force", str(wt.path))
    _git(repo, "worktree", "prune")


def reset_worktree(wt: Worktree, base_ref: str) -> None:
    """Throw away everything the agent did to the code, back to `base_ref`.

    `-fd` and deliberately not `-fdx`: `-x` also removes ignored files, which in a worktree
    branched from a real repository means the `.env`, the virtualenv and the build cache a
    human may well still want. Discarding the agent's work should not cost the user theirs.

    Idempotent — a second call on an already-reset worktree is a no-op, which matters
    because `orchestra reset` is the command people run twice when unsure it took.
    """
    _git(wt.path, "reset", "--hard", base_ref)
    _git(wt.path, "clean", "-fd")


def purge_item(
    runs_root: Path,
    run_id: str,
    item_id: str,
    target_repo: Path,
    *,
    keep_branch: bool = False,
) -> list[str]:
    """Remove one item's worktree and, unless kept, its branch. Returns what it actually did.

    This is cleanup over whatever state is left, so "already gone" is success rather than an
    error: it runs against crashed runs, hand-deleted directories and repos that have since
    moved. Nothing here raises; the returned lines are what the CLI prints.

    The prune inside `remove_worktree` is load-bearing, not tidiness. Verified against real
    git: after a bare `rm -rf` of the worktree directory the *target repo* still lists the
    worktree, marked `prunable`, and `git branch -D` refuses with "cannot delete branch
    'x' used by worktree at ...". Pruning first is what makes the branch deletable.
    """
    repo = Path(target_repo).resolve()
    path = worktree_path(runs_root, run_id, item_id)
    branch = branch_name(run_id, item_id)
    existed = path.exists()
    did: list[str] = []

    try:
        remove_worktree(Worktree(path=path, branch=branch), repo)
    except (RuntimeError, OSError) as exc:
        did.append(f"worktree {path}: not removed ({exc})")
    else:
        did.append(f"removed worktree {path}" if existed else f"no worktree at {path}")

    if keep_branch:
        did.append(f"kept branch {branch}")
        return did

    try:
        if not _branch_exists(repo, branch):
            did.append(f"no branch {branch}")
            return did
        proc = subprocess.run(
            ["git", "branch", "-D", branch],
            cwd=str(repo),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:  # the repo itself moved or was deleted
        did.append(f"branch {branch}: not deleted ({exc})")
        return did

    if proc.returncode == 0:
        did.append(f"deleted branch {branch}")
    else:
        did.append(f"branch {branch}: not deleted ({proc.stderr.strip()})")
    return did
