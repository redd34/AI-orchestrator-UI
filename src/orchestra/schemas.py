"""Every shared type in agent-orchestra. This module is the contract.

Changing anything here is a breaking change for every other module, so prefer
adding fields over altering existing ones. Graph state uses `total=False` because
LangGraph nodes return partial updates, not whole states.
"""

from __future__ import annotations

import operator
from typing import Annotated, Any, Literal, TypedDict

from pydantic import BaseModel, Field

# "cursor" is deliberately present but unimplemented in v1 — see the plan's appendix.
# Keeping it in the Literal means adding the Cursor runner never touches this contract.
Vendor = Literal["claude", "codex", "cursor", "stub"]
Role = Literal["investigate", "investigation_review", "implement", "code_review"]
Effort = Literal["low", "medium", "high", "xhigh", "max"]
# The depth ladder the orchestrator is allowed to choose from: low → medium → default,
# where `None` *is* `default` — no level is passed and the vendor CLI uses its own.
# Deliberately stops short of high/xhigh/max: depth selection may cap a review, never
# escalate one past what the operator staffed.
DEPTH_LADDER: tuple[Effort | None, ...] = ("low", "medium", None)
Sandbox = Literal["read-only", "workspace-write", "danger-full-access"]
Phase = Literal["investigation", "implementation", "done"]
ItemStatus = Literal[
    "queued",
    "investigating",
    "awaiting_gate",
    "implementing",
    "blocked",
    "done",
    "aborted",
    "failed",
]


class AgentSpec(BaseModel):
    """Which vendor fulfils a role right now.

    Lives in graph state rather than in code, so reassigning a role to a different
    vendor is a state edit in Studio — not a refactor.
    """

    vendor: Vendor
    model: str | None = None
    # None is the `default` rung, not "unset": the runner passes no level at all and the
    # vendor CLI uses its own. It is the top of DEPTH_LADDER, so BaseRunner gives it the
    # longest timeout — see resolve_timeout, and the note on timeout_s below.
    effort: Effort | None = "high"
    sandbox: Sandbox = "read-only"
    # None, not 600: a concrete default here is truthy, so it shadowed the effort
    # table in BaseRunner.run and every xhigh reviewer silently got 600s instead of
    # the 1200s its effort asks for — then died mid-review and cost a loop iteration.
    timeout_s: int | None = None


class PromptBundle(BaseModel):
    """A rendered prompt, split by channel.

    Only Claude has a native system-prompt flag. Runners for vendors without one
    concatenate `system` and `user` into a single positional prompt.
    """

    system: str
    user: str


class BlockingIssue(BaseModel):
    what: str
    where: str
    why: str


class NonBlockingIssue(BaseModel):
    what: str
    where: str


class ResolvedPrior(BaseModel):
    item: str
    status: Literal["fixed", "not_fixed", "n/a"]


class Verdict(BaseModel):
    """The single review contract, shared by both reviewer roles.

    `resolved_from_prior` is load-bearing. The classic failure of a review loop is a
    reviewer finding a *fresh* set of nitpicks each round, so it never converges —
    every iteration looks like progress and isn't. Forcing the reviewer to account
    for each prior blocking item is what makes the loop terminate for the right reason.
    """

    approved: bool
    confidence: Literal["low", "medium", "high"]
    blocking: list[BlockingIssue] = Field(default_factory=list)
    non_blocking: list[NonBlockingIssue] = Field(default_factory=list)
    resolved_from_prior: list[ResolvedPrior] = Field(default_factory=list)
    rationale: str

    @property
    def advances(self) -> bool:
        """The loop exits only on an approved verdict with nothing blocking.

        A reviewer that sets approved=True while listing blocking issues is
        contradicting itself; the blocking list wins.
        """
        return self.approved and not self.blocking


class WorkItem(BaseModel):
    item_id: str
    title: str
    description: str
    acceptance: list[str] = Field(default_factory=list)
    # Easy tasks: run implement ⇄ code_review only. The investigation gate never fires
    # for such an item because the investigation loop never runs.
    skip_investigation: bool = False


class RunnerResult(BaseModel):
    """What a subprocess agent invocation produced.

    `ok=False` is never raised as an exception — reviewer nodes convert a failed
    runner into a blocking verdict, so a bad call costs one loop iteration instead
    of killing the run.
    """

    ok: bool
    raw_stdout: str
    parsed: dict | None = None
    error: str | None = None
    duration_s: float = 0.0
    exit_code: int = 0


class Artifact(BaseModel):
    role: Role
    iteration: int
    path: str
    kind: Literal["report", "verdict", "diff"]
    ok: bool = True


# ---------------------------------------------------------------------------
# Graph state
# ---------------------------------------------------------------------------


class WorkItemState(TypedDict, total=False):
    """State for one work item's thread (the child graph)."""

    run_id: str
    item: dict
    target_repo: str
    base_ref: str
    runs_root: str
    worktree_path: str
    branch: str
    agent_specs: dict[str, dict]
    prompt_overrides: dict[str, str]
    gates: list[str]
    max_iterations: int
    phase: Phase
    investigation_iteration: int
    implementation_iteration: int
    # Reducer required: artifacts accumulate across loop iterations. Without it,
    # the last write wins and earlier iterations vanish.
    artifacts: Annotated[list[dict], operator.add]
    last_verdict: dict | None
    # Set only when a node observed a failed call *and* a kill marker: the routers send
    # such an item to a killed_* pause instead of looping. Cleared by that node's exit.
    interrupted: bool
    status: ItemStatus


class RunState(TypedDict, total=False):
    """State for a run (the parent graph), which owns a queue of work items."""

    run_id: str
    start_at: Literal["goal", "items"]
    goal: str | None
    items_file: str | None
    items: list[dict]
    target_repo: str
    base_ref: str
    runs_root: str
    agent_specs: dict[str, dict]
    prompt_overrides: dict[str, str]
    gates: list[str]
    max_iterations: int
    max_parallel: int
    # Run-wide default for WorkItem.skip_investigation. An item carrying its own explicit
    # value still wins, so "skip everything except this one" stays expressible.
    skip_investigation: bool
    # Keyed by item_id: the decision that resumes a child paused at one of its own gates.
    # Consumed by the parent on use, so a stale answer never clears the next gate.
    resume_decisions: dict[str, Any]
    # item_id -> the error that killed it. A node that *raises* never commits its state
    # update, so the child's iteration counter does not advance and `max_iterations`
    # can never fire: without this the item would be re-driven — and re-paid for — by
    # every later parent pass, forever. Cleared by sending that item any decision.
    failed_items: dict[str, str]
    results: Annotated[list[dict], operator.add]


# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

# Reviewers are a different vendor from the agent whose work they review. That
# independence is the point: Codex reads Claude's artifact cold, rather than
# reading Claude's summary of it.
DEFAULT_AGENT_SPECS: dict[str, dict] = {
    "investigate": {
        "vendor": "claude",
        "effort": "high",
        "sandbox": "read-only",
    },
    # Reviewers cap at the `default` rung: the orchestrator picks a depth per review from
    # the size of the change, and this is the ceiling it clamps to. The producer roles
    # stay at "high" — a producer doing the work is not the cost that was being capped.
    "investigation_review": {
        "vendor": "codex",
        "model": "gpt-5.6-sol",
        "effort": None,
        "sandbox": "read-only",
    },
    "implement": {
        "vendor": "claude",
        "effort": "high",
        "sandbox": "workspace-write",
    },
    # workspace-write, not read-only: the reviewer writes its half of the notes channel
    # at local/dev_notes.md. A prompt, not a sandbox, is what keeps it off the code —
    # an accepted risk, recorded in the notes-channel spec.
    "code_review": {
        "vendor": "codex",
        "model": "gpt-5.6-sol",
        "effort": None,
        "sandbox": "workspace-write",
    },
}

DEFAULT_GATES = ["investigation", "final"]
DEFAULT_MAX_ITERATIONS = 3
DEFAULT_MAX_PARALLEL = 2
