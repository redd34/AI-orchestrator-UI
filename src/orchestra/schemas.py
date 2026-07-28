"""Every shared type in agent-orchestra. This module is the contract.

Changing anything here is a breaking change for every other module, so prefer
adding fields over altering existing ones. Graph state uses `total=False` because
LangGraph nodes return partial updates, not whole states.
"""

from __future__ import annotations

import operator
import re
from typing import Annotated, Any, Literal, TypedDict

from pydantic import BaseModel, Field, field_validator, model_validator

# "cursor" is deliberately present but unimplemented in v1 — see the plan's appendix.
# Keeping it in the Literal means adding the Cursor runner never touches this contract.
Vendor = Literal["claude", "codex", "cursor", "stub"]

# A role names a prompt file, and `ORCHESTRA_PROMPTS` lets you add your own — so this is
# a plain `str`, not a Literal over the four that ship. Widening it is what makes a
# pipeline with a `security_review` stage a prompt file rather than a code change.
Role = str
BUILTIN_ROLES: tuple[str, ...] = (
    "investigate",
    "investigation_review",
    "implement",
    "code_review",
)

Effort = Literal["low", "medium", "high", "xhigh", "max"]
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
    effort: Effort = "high"
    sandbox: Sandbox = "read-only"
    # None, not 600: a concrete default here is truthy, so it shadowed the effort
    # table in BaseRunner.run and every xhigh reviewer silently got 600s instead of
    # the 1200s its effort asks for — then died mid-review and cost a loop iteration.
    timeout_s: int | None = None


# A stage id becomes a filename component (`<id>.v3.md`, `logs/<id>.v3.log`) and a node
# target, so it is checked at the form rather than surfacing as a traversal or a mangled
# path five minutes into a run.
_STAGE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class Stage(BaseModel):
    """One step of a pipeline: who runs, on which prompt, and what they are asked for.

    A pipeline is an ordered list of these, and it is the thing you actually control:
    which vendor does what, in which order, and which part of the job each one is asked
    for. The four-role investigate/review/implement/review shape this project started
    with is just the default pipeline (`pipeline.default_pipeline`), not a law.

    `reviews` is what makes a stage a *reviewer*: it names an earlier stage, its output
    contract becomes the `Verdict`, and a rejecting verdict sends the item back to that
    stage instead of forward. A stage without it is a producer and always advances.

    `instruction` is the per-stage ask — "only the auth module", "just the tests",
    "check the migration path". It reaches the agent as its own section of the user
    message, immediately before the output contract, so it cannot be lost in the middle
    of a long prompt.
    """

    id: str
    role: Role
    agent: AgentSpec
    instruction: str = ""
    # The stage id this one reviews. None = a producer.
    reviews: str | None = None
    # Gate name to pause at after this stage advances. It fires only when the run's
    # `gates` list also carries the name, so one pipeline serves a gated and an ungated
    # run without being rewritten.
    gate: str | None = None
    # Whether this stage changes the worktree. A writer's diff is captured after it runs.
    writes: bool = False
    # Overrides the run's `max_iterations` for the loop this stage belongs to.
    max_iterations: int | None = None

    @field_validator("id", "reviews")
    @classmethod
    def _usable_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not _STAGE_ID.match(value):
            raise ValueError(
                f"stage id {value!r} must start alphanumeric and contain only "
                f"letters, digits, dot, dash or underscore"
            )
        return value

    @model_validator(mode="after")
    def _writers_can_write(self) -> Stage:
        # A writer under `read-only` cannot create a file at all, so it would produce an
        # empty diff and a reviewer rejecting every round for work that never happened.
        if self.writes and self.agent.sandbox == "read-only":
            raise ValueError(
                f"stage {self.id!r} writes to the worktree but its sandbox is read-only"
            )
        return self

    @property
    def is_review(self) -> bool:
        return self.reviews is not None

    @property
    def kind(self) -> Literal["report", "verdict", "diff"]:
        """Which artifact this stage's run is recorded as."""
        if self.is_review:
            return "verdict"
        return "diff" if self.writes else "report"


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
    # for such an item because the investigation loop never runs. Shorthand for the
    # default pipeline with its two investigation stages dropped.
    skip_investigation: bool = False
    # This item's own pipeline, winning over the run's. The point of the whole feature:
    # one run can drive a doc fix through two stages and a migration through six, each
    # staffed differently, without launching two runs.
    pipeline: list[dict] | None = None


class RunnerResult(BaseModel):
    """What a subprocess agent invocation produced.

    `ok=False` is never raised as an exception — reviewer nodes convert a failed
    runner into a blocking verdict, so a bad call costs one loop iteration instead
    of killing the run.
    """

    ok: bool
    raw_stdout: str
    # The agent's answer, reduced out of `raw_stdout`. The two differ only for a vendor
    # whose *watchable* output format is a transcript rather than the answer itself:
    # Claude's `--output-format stream-json` writes one JSON event per line as it works,
    # and the artifact the next agent reads has to be the answer, not the transcript.
    #
    # `None` means "nobody reduced anything" — a result built by hand, or by a stub — and
    # reads back as `raw_stdout`. An empty *string* is a real answer of nothing, which is
    # what a transcript cut off before the agent spoke reduces to, and the two must stay
    # distinguishable: the second has to fall through to the caller's "no output" text
    # rather than resurrect the transcript.
    text: str | None = None
    parsed: dict | None = None
    error: str | None = None
    duration_s: float = 0.0
    exit_code: int = 0

    @property
    def answer(self) -> str:
        """What the agent said, whether or not a transcript had to be reduced first."""
        return self.raw_stdout if self.text is None else self.text


class Artifact(BaseModel):
    role: Role
    iteration: int
    path: str
    kind: Literal["report", "verdict", "diff"]
    ok: bool = True
    # Which pipeline stage produced it. A custom pipeline may run the same role twice
    # (two reviewers, different instructions), so (role, iteration) stopped being unique
    # the moment pipelines existed. Defaulted for artifacts recorded before it did.
    stage: str = ""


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
    # The resolved stage list this item is being driven through — the item's own, else
    # the run's, else the default. Resolved once by the parent so a pipeline edited
    # mid-run cannot change what a half-finished item is doing.
    pipeline: list[dict]
    # Index into `pipeline` of the stage that runs next.
    cursor: int
    # Iterations per *loop*, keyed by the producer stage's id. A reviewer shares its
    # target's counter, which is what pairs `implement.v2.md` with `code_review.v2.json`.
    iterations: dict[str, int]
    # Extra rounds a human granted at an exhausted loop, keyed the same way. Separate
    # from `max_iterations` so a grant belongs to the loop it was made for, and so the
    # parent re-sending the run's `max_iterations` can never silently revoke it.
    extra_iterations: dict[str, int]
    # Where the graph goes after the node that just ran. Computed by the node (a router
    # cannot write state) and read by the router, which is also what makes re-entry
    # after a replay a one-line lookup instead of a reconstruction.
    next_node: str
    # The stage the item is at, for the registry projection and the UI.
    stage_id: str | None
    phase: Phase
    investigation_iteration: int
    implementation_iteration: int
    # Reducer required: artifacts accumulate across loop iterations. Without it,
    # the last write wins and earlier iterations vanish.
    artifacts: Annotated[list[dict], operator.add]
    last_verdict: dict | None
    # Which stage returned `last_verdict`. A producer must only be handed a rejection from
    # a reviewer of its *own* loop: "accept anyway" at an exhausted investigation loop
    # otherwise walks that rejection into the implementer's prompt as feedback on an
    # implementation that has not happened.
    last_verdict_stage: str | None
    # The newest verdict each reviewer stage returned, keyed by the *reviewer's* stage id.
    # Two reviewers of one producer share a round but not a blocking list, and
    # `resolved_from_prior` makes each account by name for the items it raised — so one
    # slot for both makes each answer for the other's findings.
    verdicts: dict[str, dict]
    # Set when a node observed a failed call it cannot absorb: a deliberate kill, or a
    # producer nothing reviews. The router sends such an item to `killed_stage` instead of
    # advancing. Cleared by that node's exit.
    interrupted: bool
    # Which of the two it was, so the pause can say. "killed" or "failed".
    interrupted_reason: str | None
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
    # The run's default pipeline. None means "build the default from agent_specs", which
    # is what every run made before pipelines existed reads as.
    pipeline: list[dict] | None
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
    "investigation_review": {
        "vendor": "codex",
        "model": "gpt-5.6-sol",
        "effort": "xhigh",
        "sandbox": "read-only",
    },
    "implement": {
        "vendor": "claude",
        "effort": "high",
        "sandbox": "workspace-write",
    },
    "code_review": {
        "vendor": "codex",
        "model": "gpt-5.6-sol",
        "effort": "xhigh",
        "sandbox": "read-only",
    },
}

DEFAULT_GATES = ["investigation", "final"]
DEFAULT_MAX_ITERATIONS = 3
DEFAULT_MAX_PARALLEL = 2
