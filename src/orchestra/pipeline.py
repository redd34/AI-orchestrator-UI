"""Pipelines: the ordered list of stages a work item is driven through.

This module is deliberately pure. It knows nothing about LangGraph, subprocesses or the
filesystem — it answers *which stage runs next and what its artifact is called*, and
`work_item.py` does the rest. That split is what makes the routing rules testable without
spawning a graph, and it is where every question about pipeline shape belongs.

The mental model:

    pipeline = [stage, stage, stage, …]        run in order
    stage.reviews = "<earlier stage id>"        makes it a reviewer of that stage
    a rejecting verdict → goto the reviewed stage; an approving one → carry on

The four-role investigate ⇄ investigation_review, implement ⇄ code_review shape the
project started with is exactly `default_pipeline()`. Nothing downstream special-cases
it, which is the point: a pipeline of six stages across three vendors takes the same code
path as the default one.

**Iterations belong to a loop, not a stage.** The counter is keyed by the *producer's*
id, and a reviewer reads its target's counter rather than owning one. That is what pairs
`implement.v2.md` with `code_review.v2.json`, and it is why granting "more" at an
exhausted loop raises one number rather than several.
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from orchestra.schemas import (
    DEFAULT_AGENT_SPECS,
    DEFAULT_MAX_ITERATIONS,
    AgentSpec,
    Stage,
)


class PipelineError(ValueError):
    """A pipeline that cannot be run. Raised at the form, never mid-run."""


# The default pipeline's stages, in order. Each names the role whose prompt it uses and
# which stage it reviews; the agent comes from the run's `agent_specs`, so the existing
# staffing controls keep working unchanged.
_DEFAULT_SHAPE: tuple[dict[str, Any], ...] = (
    {"id": "investigate", "role": "investigate", "phase": "investigation"},
    {
        "id": "investigation_review",
        "role": "investigation_review",
        "reviews": "investigate",
        "gate": "investigation",
        "phase": "investigation",
    },
    {"id": "implement", "role": "implement", "writes": True, "phase": "implementation"},
    {
        "id": "code_review",
        "role": "code_review",
        "reviews": "implement",
        "gate": "final",
        "phase": "implementation",
    },
)

# Which half of the classic two-phase run a stage belongs to. It drives only the `phase`
# the registry and the UI display, and the `investigation_*`/`implementation_*` mirrors
# kept for callers that predate pipelines. A role nobody has heard of is implementation
# work, because that is the phase whose gate is `final`.
_INVESTIGATION_ROLES = frozenset({"investigate", "investigation_review"})


def phase_of(stage: Stage) -> str:
    """The phase a stage reports as. Display only — routing never consults it."""
    return "investigation" if stage.role in _INVESTIGATION_ROLES else "implementation"


def default_pipeline(
    agent_specs: dict[str, dict] | None = None,
    *,
    skip_investigation: bool = False,
) -> list[dict]:
    """The classic four-stage pipeline, staffed from `agent_specs`.

    Every run made before pipelines existed resolves to exactly this, which is what makes
    the feature additive: `agent_specs` still says who does what, it just says it through
    a pipeline now.
    """
    specs = {**DEFAULT_AGENT_SPECS, **(agent_specs or {})}
    stages: list[dict] = []
    for shape in _DEFAULT_SHAPE:
        if skip_investigation and shape["phase"] == "investigation":
            continue
        role = shape["role"]
        stage = {k: v for k, v in shape.items() if k != "phase"}
        agent = dict(specs.get(role) or DEFAULT_AGENT_SPECS[role])
        if stage.get("writes") and agent.get("sandbox", "read-only") == "read-only":
            # `writes` is orchestra's claim about this stage, not the user's, so orchestra
            # owns the sandbox that makes it true. Staffing a role replaces its whole spec
            # — `{"implement": {"vendor": "codex"}}` from the launch form carries no
            # sandbox at all — and a read-only implementer cannot create a file, so it
            # produces an empty diff and a reviewer that rejects every round for work that
            # never happened. An *authored* pipeline is different: there the sandbox is a
            # field you set, and `Stage` rejects the contradiction rather than papering
            # over it.
            agent["sandbox"] = "workspace-write"
        stage["agent"] = agent
        stages.append(stage)
    return stages


def parse(raw: Any) -> list[Stage]:
    """Coerce a list of stage dicts into `Stage`s, reporting *which* one is broken.

    Pydantic's own error for a list names the index; a pipeline is edited by stage id, so
    the id is what has to be in the message.
    """
    if not isinstance(raw, list) or not raw:
        raise PipelineError("a pipeline must be a non-empty list of stages")
    stages: list[Stage] = []
    for index, entry in enumerate(raw):
        if isinstance(entry, Stage):
            stages.append(entry)
            continue
        if not isinstance(entry, dict):
            raise PipelineError(f"stage {index}: expected an object, got {type(entry).__name__}")
        try:
            stages.append(Stage(**entry))
        except ValidationError as exc:
            named = repr(entry.get("id")) if entry.get("id") else f"#{index}"
            raise PipelineError(f"stage {named}: {exc}") from None
    return stages


def validate(raw: Any, *, check_prompts: bool = False) -> list[Stage]:
    """Parse and check a pipeline, or raise `PipelineError` saying exactly what is wrong.

    Everything here is a mistake that would otherwise cost real agent time before showing
    itself: a reviewer pointed at a stage that runs *after* it never converges, a
    duplicate id makes two stages overwrite each other's artifacts, and a role with no
    prompt file dies on the first call.
    """
    stages = parse(raw)

    seen: dict[str, Stage] = {}
    for stage in stages:
        if stage.id in seen:
            raise PipelineError(
                f"duplicate stage id {stage.id!r}: two stages would write the same artifacts"
            )
        seen[stage.id] = stage

    for index, stage in enumerate(stages):
        if stage.reviews is None:
            continue
        if stage.reviews == stage.id:
            raise PipelineError(
                f"stage {stage.id!r} reviews itself — point it at the stage that produces "
                f"the work it judges"
            )
        target = seen.get(stage.reviews)
        if target is None:
            raise PipelineError(
                f"stage {stage.id!r} reviews {stage.reviews!r}, which is not in this pipeline"
            )
        if _index_of(stages, stage.reviews) > index:
            raise PipelineError(
                f"stage {stage.id!r} reviews {stage.reviews!r}, which runs after it — "
                f"a reviewer must come after the stage it sends work back to"
            )
        if target.is_review:
            raise PipelineError(
                f"stage {stage.id!r} reviews {stage.reviews!r}, which is itself a reviewer; "
                f"point it at the stage that produces the work"
            )

    # No "at least one producer" check: the four rules above already guarantee one. A
    # reviewer's target must exist, run earlier, not be itself and not be a reviewer, so
    # the first stage of any pipeline that passes them is a producer. A separate check
    # would be unreachable, and `tests/test_pipeline.py` pins that reasoning rather than
    # the dead branch.

    if check_prompts:
        _check_prompts(stages)
    return stages


def _check_prompts(stages: list[Stage]) -> None:
    """Fail now if a stage names a role with no prompt file anywhere on the search path.

    Imported here rather than at module scope so `pipeline` stays importable by anything
    that only wants the shape rules.
    """
    from orchestra.prompts.loader import resolve_prompt_file

    for stage in stages:
        try:
            resolve_prompt_file(stage.role, stage.agent.vendor)
        except FileNotFoundError as exc:
            raise PipelineError(f"stage {stage.id!r}: {exc}") from None


def _index_of(stages: list[Stage], stage_id: str) -> int:
    for index, stage in enumerate(stages):
        if stage.id == stage_id:
            return index
    return -1


def index_of(stages: list[Stage], stage_id: str) -> int:
    """The position of `stage_id`, or -1. Public because the graph routes by cursor."""
    return _index_of(stages, stage_id)


def resolve(
    *,
    item: dict,
    run_pipeline: Any = None,
    agent_specs: dict[str, dict] | None = None,
) -> list[dict]:
    """The pipeline one item is actually driven through, most specific first.

    Item's own → the run's → the default built from `agent_specs`. Resolved once, by the
    parent, and stored in the child's state: a pipeline edited between passes must not
    change what a half-finished item is doing.
    """
    raw = item.get("pipeline") or run_pipeline
    if not raw:
        raw = default_pipeline(agent_specs, skip_investigation=bool(item.get("skip_investigation")))
    return [stage.model_dump() for stage in validate(raw)]


# ---------------------------------------------------------------------------
# Per-stage naming and counters
# ---------------------------------------------------------------------------


def counter_key(stage: Stage) -> str:
    """Which loop's iteration counter this stage reads. A reviewer shares its target's."""
    return stage.reviews or stage.id


def iteration_for(stage: Stage, iterations: dict[str, int]) -> int:
    """The version number this stage's next run carries.

    A producer takes the next one — running it *is* a new round. A reviewer takes the
    current one, because it is reviewing the round that just happened.
    """
    current = int(iterations.get(counter_key(stage), 0))
    return current if stage.is_review else current + 1


def artifact_name(stage: Stage, iteration: int) -> str:
    """The file a stage's run is saved as.

    Named after the stage, not the role: a pipeline with two `code_review` stages must
    not have them overwrite each other, and reading a run's directory should tell you
    which pipeline produced it without cross-referencing anything.
    """
    return f"{stage.id}.v{iteration}.{'json' if stage.is_review else 'md'}"


def diff_name(stage: Stage, iteration: int) -> str:
    """Where a writing stage's captured diff goes."""
    return f"{stage.id}.diff.v{iteration}.patch"


def log_prefix(stage: Stage, iteration: int) -> str:
    """The stem of the `logs/` triplet (`.log`, `.prompt.md`, `.meta.json`)."""
    return f"{stage.id}.v{iteration}"


def max_iterations_for(stage: Stage, run_max: int | None) -> int:
    return stage.max_iterations or run_max or DEFAULT_MAX_ITERATIONS


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------


def next_index(stages: list[Stage], cursor: int) -> int:
    """The stage after `cursor`, or len(stages) meaning "the pipeline is finished"."""
    return min(cursor + 1, len(stages))


def loop_end(stages: list[Stage], producer_id: str) -> int:
    """The index just past the last stage belonging to `producer_id`'s loop.

    "Accept anyway" at an exhausted loop, and "skip" at a killed agent, both mean *move
    past this whole loop* — not merely past the one stage that happened to be running,
    which would drop the item straight back into the reviewer it just escaped.
    """
    last = _index_of(stages, producer_id)
    if last < 0:
        return len(stages)
    for index in range(last + 1, len(stages)):
        if stages[index].reviews == producer_id:
            last = index
    return last + 1


def specs_of(stages: list[Stage]) -> dict[str, dict]:
    """`{stage_id: agent spec}` — what the UI and the registry display as staffing."""
    return {stage.id: stage.agent.model_dump() for stage in stages}


def summary(stages: list[Stage]) -> str:
    """A one-line rendering: `investigate(claude) → investigation_review(codex)⇄ …`."""
    parts = []
    for stage in stages:
        arrow = "⇄" if stage.is_review else ""
        parts.append(f"{stage.id}({stage.agent.vendor}){arrow}")
    return " → ".join(parts)


def recursion_limit(stages: list[Stage], run_max: int | None) -> int:
    """A ceiling generous enough for the pipeline that was actually configured.

    LangGraph's default is 25 steps, which the classic four-stage pipeline fits inside
    only because three rounds of two loops is 24. A six-stage pipeline at five iterations
    does not, and it would die with `GraphRecursionError` — reported as a failed item —
    rather than at the exhausted-loop gate that exists precisely to ask about this.
    """
    rounds = max(run_max or DEFAULT_MAX_ITERATIONS, 1)
    for stage in stages:
        rounds = max(rounds, stage.max_iterations or 0)
    return max(25, len(stages) * rounds * 2 + 25)


def validated_specs(specs: dict[str, dict] | None) -> dict[str, dict]:
    """Run every agent spec through `AgentSpec` so a typo fails at the command."""
    for role, spec in (specs or {}).items():
        try:
            AgentSpec(**spec)
        except ValidationError as exc:
            raise PipelineError(f"agent_specs[{role}]: {exc}") from None
    return dict(specs or {})
