"""The work-item child graph: one generic stage executor, driven by a pipeline.

There is exactly one node that calls an agent. Which agent, on which prompt, asked for
what, and where the item goes next are all read out of `state["pipeline"]` — an ordered
list of `Stage`s (see `pipeline.py`) — rather than compiled into the topology. That is
what lets a run drive one item through `investigate ⇄ review, implement ⇄ review` and the
next through `implement → security_review → code_review` without a second graph, and it
is why `pipeline.py` holds the routing rules: they are decisions about a list, not about
LangGraph.

```
setup_worktree ──► run_stage ◄──────────────┐
                    │  │  │  │              │
                    │  │  │  └─► gate ⏸ ────┤
                    │  │  └────► exhausted ⏸┤
                    │  └───────► killed ⏸ ──┘
                    └──► finalize ──► END
```

Three properties keep this graph honest when it is interrupted and resumed, and every one
of them is a rule from the design spec §7 rather than a preference:

- Every node that pauses calls `interrupt()` as its first statement, because resuming
  re-runs the node from the top.
- Every node is safe to re-run. `setup_worktree` in particular seeds state only where it
  is missing: the parent graph re-invokes a paused child thread with the item's *initial*
  input, which restarts this graph from START, so a setup node that reset the cursor
  would silently replay the whole pipeline.
- Nodes that route with `Command(goto=…)` have no static edge out of them, or both
  destinations would run.

A fourth is new here. **Routers cannot write state**, so every node computes where it is
going, stores it in `next_node` (and `cursor`), and the router just reads it back. Re-entry
after a replay is then the same lookup rather than a reconstruction of which loop the item
was in — which is what the old `after_setup` had to do, and got wrong twice.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import ValidationError

from orchestra import pipeline as pipe
from orchestra.prompts.loader import render
from orchestra.runners.base import BaseRunner
from orchestra.runners.claude_code import ClaudeRunner
from orchestra.runners.codex import CodexRunner
from orchestra.runners.cursor import CursorRunner
from orchestra.schemas import (
    DEFAULT_MAX_ITERATIONS,
    AgentSpec,
    Artifact,
    RunnerResult,
    Stage,
    Verdict,
    WorkItemState,
)
from orchestra.store import Store
from orchestra.workspace import (
    Worktree,
    capture_diff,
    commit_worktree,
    ensure_worktree,
    worktree_path,
)

log = logging.getLogger(__name__)

RUNNERS: dict[str, type[BaseRunner]] = {
    "claude": ClaudeRunner,
    "codex": CodexRunner,
    "cursor": CursorRunner,
}

_STATUS_OF_PHASE = {"investigation": "investigating", "implementation": "implementing"}


def _default_runner_factory(spec: AgentSpec) -> BaseRunner:
    try:
        return RUNNERS[spec.vendor]()
    except KeyError:
        raise ValueError(f"no runner for vendor {spec.vendor!r}") from None


def _item_dir(state: WorkItemState) -> Path:
    # Derived from workspace.worktree_path so the artifact directory and the worktree
    # agree on the resolved runs_root — comparing the two as strings otherwise fails.
    return worktree_path(Path(state["runs_root"]), state["run_id"], state["item"]["item_id"]).parent


def _stages(state: WorkItemState) -> list[Stage]:
    """This item's pipeline. Resolved by the parent; rebuilt here only as a fallback.

    A thread checkpointed before pipelines existed has no `pipeline` key, and its state
    still says exactly what it was doing — `agent_specs` and the item's
    `skip_investigation`. Rebuilding the default from those is what lets such a run
    resume instead of failing at the first node.
    """
    raw = state.get("pipeline")
    if not raw:
        raw = pipe.default_pipeline(
            state.get("agent_specs"),
            skip_investigation=bool(state["item"].get("skip_investigation")),
        )
    return pipe.parse(raw)


def _consume_control(state: WorkItemState, stage: Stage, iteration: int) -> bool:
    """True if a kill marker aimed at *this* invocation was present, removing it.

    Call this only once a call has already failed. Consuming it here is what makes a
    deliberate kill pause the item exactly once, while timeouts and crashes keep costing
    a normal loop iteration; consuming it on a *successful* call would let a marker
    written mid-run evaporate against the wrong stage.

    The scope check is what stops an *orphaned* marker — one whose agent finished before
    the signal landed — from lying in wait and dressing up some later, unrelated timeout
    as a deliberate kill. A marker naming a different invocation is stale by definition,
    so it is removed and ignored. It is matched on `stage` when it carries one, because a
    pipeline may run the same role twice and `role` stopped being unique then; `role` is
    still honoured for markers written by hand or by an older server.
    """
    marker = _item_dir(state) / "control.json"
    if not marker.exists():
        return False
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        payload = {}
    marker.unlink(missing_ok=True)
    if not isinstance(payload, dict):
        return False
    aimed_stage = payload.get("stage")
    if aimed_stage is not None:
        if aimed_stage != stage.id:
            return False
    elif (aimed_role := payload.get("role")) is not None and aimed_role != stage.role:
        return False
    aimed_iteration = payload.get("iteration")
    return not (aimed_iteration is not None and int(aimed_iteration) != int(iteration))


def _limit(state: WorkItemState, stage: Stage) -> int:
    """How many rounds this stage's loop gets, including any `more` a human granted."""
    granted = (state.get("extra_iterations") or {}).get(pipe.counter_key(stage), 0)
    base = pipe.max_iterations_for(stage, state.get("max_iterations") or DEFAULT_MAX_ITERATIONS)
    return base + int(granted)


def _reject(rationale: str, why: str) -> dict:
    """A verdict standing in for a reviewer that never produced one."""
    return Verdict(
        approved=False,
        confidence="low",
        blocking=[{"what": "reviewer did not return a usable verdict", "where": "-", "why": why}],
        rationale=rationale,
    ).model_dump()


def _verdict_of(result: RunnerResult) -> dict:
    """Always a complete, valid Verdict dict — a failed call costs an iteration, not the run."""
    if not result.ok:
        return _reject(f"runner failed: {result.error}", result.error or "unknown")
    try:
        return Verdict(**(result.parsed or {})).model_dump()
    except ValidationError as exc:
        return _reject("reviewer returned an unusable verdict", str(exc))


def _prior_verdict(state: WorkItemState, stages: list[Stage], stage: Stage) -> dict | None:
    """The rejection *this* stage has to answer, or None.

    A **reviewer** answers its own previous verdict. Two reviewers of one producer share a
    round but not a blocking list, and `resolved_from_prior` requires an entry for every
    prior item by name — so a single slot for both makes each account for findings it
    never raised, outside its own brief and unjudgeable.

    A **producer** answers the reviewer that sent it back, and only a reviewer of its own
    loop. Otherwise "accept anyway" at an exhausted investigation loop leaves that
    rejection as the newest verdict in state and the implementer opens on "a code reviewer
    rejected your previous attempt", about a plan, for work it has not started.

    An *advancing* verdict is never passed on at all: the prompts read `prior_verdict` as
    "you were rejected", so an approval would invent a rejection that never happened.
    """
    verdicts = state.get("verdicts")
    if verdicts is None:
        # Checkpointed before per-stage verdicts existed. `last_verdict` is what the graph
        # read then, so a thread resumed across the upgrade keeps behaving as it did.
        raw = state.get("last_verdict")
    elif stage.is_review:
        raw = verdicts.get(stage.id)
    elif state.get("last_verdict_stage") in {s.id for s in stages if s.reviews == stage.id}:
        raw = state.get("last_verdict")
    else:
        raw = None
    if not raw:
        return None
    verdict = Verdict(**raw)
    return None if verdict.advances else verdict.model_dump()


def _newest_by_stage(state: WorkItemState) -> dict[str, str]:
    """The newest artifact each stage has produced, keyed by stage id.

    Read off the recorded `artifacts` rather than recomputed from the counters, because
    the artifact list is the only thing that knows what actually reached disk. Later
    entries overwrite earlier ones, and the list is append-ordered, so the last write
    per stage wins.
    """
    newest: dict[str, str] = {}
    for artifact in state.get("artifacts") or []:
        key = artifact.get("stage") or artifact.get("role")
        if key and artifact.get("kind") != "diff":
            newest[str(key)] = str(artifact.get("path") or "")
    return newest


def _newest_diff(state: WorkItemState) -> str:
    for artifact in reversed(state.get("artifacts") or []):
        if artifact.get("kind") == "diff":
            return str(artifact.get("path") or "")
    return ""


def _ctx(
    state: WorkItemState,
    stages: list[Stage],
    stage: Stage,
    iteration: int,
) -> dict[str, Any]:
    """Prompt context. `render` uses StrictUndefined, so every key here is required.

    `paths.investigation` and `paths.diff` are named rather than positional on purpose:
    the packaged prompts ask for "the plan" and "the change under review", and in a
    custom pipeline those are whichever stages produced them, not fixed file names.
    `paths.inputs` is the general form — every stage's newest artifact, by stage id — so
    a hand-written prompt can name any upstream stage it likes.
    """
    directory = _item_dir(state)
    newest = _newest_by_stage(state)
    plan = next(
        (newest[s.id] for s in reversed(stages) if s.role == "investigate" and s.id in newest),
        "",
    )
    prior = directory / pipe.artifact_name(stage, iteration - 1) if iteration > 1 else None
    if prior is not None and not prior.exists():
        # A second reviewer of one producer first runs at whatever round the first one let
        # through, so its own v1 may never have been written. Naming a file that does not
        # exist sends an agent hunting for it and then guessing.
        prior = None
    verdicts = state.get("verdicts")
    return {
        "item": state["item"],
        "repo": state["target_repo"],
        "worktree": state.get("worktree_path", ""),
        "iteration": iteration,
        # Whether *this* stage has judged this loop before. The re-review clause has to key
        # on this rather than on the round number: a second reviewer can first run at
        # iteration 2, and an iteration-keyed clause tells it not to raise anything new on
        # the only look it gets. Falls back to the round number for a thread checkpointed
        # before per-stage verdicts existed, which is exactly what it read then.
        "reviewed_before": stage.id in verdicts if verdicts is not None else iteration > 1,
        "stage": stage.model_dump(),
        "paths": {
            "out": str(directory / pipe.artifact_name(stage, iteration)),
            # This stage's own previous output, so a rejected agent revises instead of
            # re-deriving everything cold. Empty on the first round.
            "prior": str(prior) if prior else "",
            "prior_investigation": str(prior) if prior else "",
            "investigation": plan,
            "diff": _newest_diff(state),
            "inputs": newest,
        },
        "prior_verdict": _prior_verdict(state, stages, stage),
    }


def _resume(payload: Any) -> tuple[str, int]:
    """Normalise a resume value into (decision, extra iterations).

    Studio and the CLI both send `{"decision": …}`; a bare string is accepted because a
    human resuming by hand invariably types one.
    """
    if isinstance(payload, str):
        return payload, 2
    if isinstance(payload, dict):
        return str(payload.get("decision", "approve")), int(payload.get("extra", 2))
    return "approve", 2


def build_work_item_graph(
    checkpointer: Any = None,
    runner_factory: Callable[[AgentSpec], BaseRunner] | None = None,
    store: Store | None = None,
):
    factory = runner_factory or _default_runner_factory
    if store is not None:
        store.init_schema()

    def _call(
        state: WorkItemState,
        stages: list[Stage],
        stage: Stage,
        iteration: int,
    ) -> RunnerResult:
        """Render this stage's prompt and spend the money."""
        spec = stage.agent
        bundle = render(
            stage.role,
            spec.vendor,
            _ctx(state, stages, stage, iteration),
            override=state.get("prompt_overrides", {}).get(stage.role),
            instruction=stage.instruction,
            reviewer=stage.is_review,
        )
        cwd = Path(state.get("worktree_path") or state["target_repo"])
        return factory(spec).run(
            spec,
            bundle,
            cwd,
            expect_json=stage.is_review,
            log_prefix=_item_dir(state) / "logs" / pipe.log_prefix(stage, iteration),
            meta={
                "stage": stage.id,
                "role": stage.role,
                "iteration": iteration,
                "reviews": stage.reviews,
                "vendor": spec.vendor,
                "model": spec.model,
                "effort": spec.effort,
                "sandbox": spec.sandbox,
            },
        )

    def _write_report(state: WorkItemState, name: str, result: RunnerResult) -> None:
        """Persist a producer's stdout as its artifact.

        Producers cannot write this file themselves: read-only roles run under
        `--permission-mode plan` / `--sandbox read-only`, which forbid file creation
        outright. Asking them to meant the investigation artifact was never created and
        the reviewer rejected every iteration for a missing file. The orchestrator owns
        artifact paths for every role, exactly as it already did for verdicts.

        `answer`, not `raw_stdout`: for a vendor whose watchable output is a transcript the
        two differ, and the reviewer reads this file. Saving the transcript would hand it a
        screenful of tool calls to review instead of the report.
        """
        body = result.answer.strip() or f"(no output — runner error: {result.error})"
        (_item_dir(state) / name).write_text(body, encoding="utf-8")

    def _persist(state: WorkItemState, config: RunnableConfig | None, update: dict) -> dict:
        """Project the post-update row into the registry. Upsert, so replay is free."""
        if store is None:
            return update
        merged: dict = {**state, **{k: v for k, v in update.items() if k != "artifacts"}}
        artifacts = list(state.get("artifacts") or []) + list(update.get("artifacts") or [])
        phase = merged.get("phase") or "investigation"
        iteration = (
            merged.get("investigation_iteration", 0)
            if phase == "investigation"
            else merged.get("implementation_iteration", 0)
        )
        item = state["item"]
        store.upsert_item(
            item_id=item["item_id"],
            run_id=state["run_id"],
            thread_id=(config or {}).get("configurable", {}).get("thread_id"),
            title=item.get("title"),
            description=item.get("description"),
            status=merged.get("status"),
            phase=phase,
            stage=merged.get("stage_id"),
            pipeline=merged.get("pipeline"),
            iteration=iteration,
            worktree_path=merged.get("worktree_path"),
            branch=merged.get("branch"),
            artifacts=artifacts,
            last_verdict=merged.get("last_verdict"),
        )
        return update

    def _artifact(state: WorkItemState, stage: Stage, iteration: int, name: str, ok: bool) -> dict:
        return Artifact(
            role=stage.role,
            stage=stage.id,
            iteration=iteration,
            path=str(_item_dir(state) / name),
            kind=stage.kind,
            ok=ok,
        ).model_dump()

    # ---- routing helpers ------------------------------------------------
    #
    # These decide *where the item goes* and are the whole of the graph's control flow.
    # Each returns the state keys the caller merges into its update.

    def _at(stages: list[Stage], cursor: int) -> dict:
        """Land on `cursor`, or finish if the pipeline has run out of stages."""
        if cursor >= len(stages):
            return {"cursor": len(stages), "next_node": "finalize"}
        return {"cursor": cursor, "next_node": "run_stage"}

    def _advance(state: WorkItemState, stages: list[Stage], cursor: int) -> dict:
        """Leave the stage at `cursor`, pausing first if it carries a live gate."""
        stage = stages[cursor]
        if stage.gate and stage.gate in (state.get("gates") or []):
            return {"cursor": cursor, "next_node": "gate_stage"}
        return _at(stages, cursor + 1)

    def _past_loop(state: WorkItemState, stages: list[Stage], stage: Stage, *, gated: bool) -> dict:
        """Move past every stage of `stage`'s loop, not merely past `stage` itself.

        Skipping a killed investigator has to clear its reviewer too, or the item lands
        straight back in the reviewer it was just released from, reviewing an artifact
        that was never written.
        """
        end = pipe.loop_end(stages, pipe.counter_key(stage))
        if gated:
            return _advance(state, stages, end - 1)
        return _at(stages, end)

    # ---- nodes ---------------------------------------------------------

    def setup_worktree(state: WorkItemState, config: RunnableConfig) -> dict:
        """Re-runs whenever a paused thread is re-invoked with its initial input.

        `ensure_worktree` is check-before-create, and everything else here is seeded with
        `state.get(...)` rather than overwritten — resetting the cursor or the counters
        would restart a half-finished item from the top.
        """
        stages = _stages(state)
        wt = ensure_worktree(
            Path(state["target_repo"]),
            state["run_id"],
            state["item"]["item_id"],
            state["base_ref"],
            Path(state["runs_root"]),
        )
        _item_dir(state).mkdir(parents=True, exist_ok=True)
        update = {
            "worktree_path": str(wt.path),
            "branch": wt.branch,
            "pipeline": [stage.model_dump() for stage in stages],
            "cursor": state.get("cursor", 0),
            "iterations": state.get("iterations") or {},
            "extra_iterations": state.get("extra_iterations") or {},
            "phase": state.get("phase") or pipe.phase_of(stages[0]),
            "status": state.get("status") or _STATUS_OF_PHASE[pipe.phase_of(stages[0])],
            "investigation_iteration": state.get("investigation_iteration", 0),
            "implementation_iteration": state.get("implementation_iteration", 0),
        }
        return _persist(state, config, update)

    def run_stage(state: WorkItemState, config: RunnableConfig) -> dict:
        """Run the stage the cursor points at, then decide where the item goes next.

        The one node that spends money. Everything specific to a stage — which prompt,
        which vendor, whether the output is a verdict or a report, whether a diff is
        captured — comes out of the `Stage`, so adding a kind of stage is a change to
        `pipeline.py` and a prompt file, never to the topology.
        """
        stages = _stages(state)
        cursor = min(state.get("cursor", 0), len(stages) - 1)
        stage = stages[cursor]
        key = pipe.counter_key(stage)
        iterations = dict(state.get("iterations") or {})
        iteration = pipe.iteration_for(stage, iterations)
        phase = pipe.phase_of(stage)

        result = _call(state, stages, stage, iteration)

        name = pipe.artifact_name(stage, iteration)
        verdict: dict | None = None
        if stage.is_review:
            verdict = _verdict_of(result)
            # The verdict only ever exists in the reviewer's stdout; nothing else saves it.
            (_item_dir(state) / name).write_text(json.dumps(verdict, indent=2), encoding="utf-8")
            artifact_file = name
        else:
            _write_report(state, name, result)
            iterations[key] = iteration
            artifact_file = name
            if stage.writes:
                artifact_file = pipe.diff_name(stage, iteration)
                wt = Worktree(path=Path(state["worktree_path"]), branch=state["branch"])
                (_item_dir(state) / artifact_file).write_text(
                    capture_diff(wt, state["base_ref"]), encoding="utf-8"
                )

        # `not result.ok` first: the marker must survive a stage that succeeded.
        killed = not result.ok and _consume_control(state, stage, iteration)
        # A failed call that no later stage can turn into feedback has to pause. What
        # normally absorbs one is the reviewer converting it into a rejecting verdict
        # (Decision 10) — so this is the case where there is no such reviewer, and it
        # covers two shapes with one rule, because validation forbids reviewing a reviewer:
        #
        #   a producer nothing reviews — without this the item advances on an artifact
        #   reading "(no output — runner error: …)", reaches finalize and reports `done`,
        #   the exact class of bug `_run_status` exists to prevent;
        #
        #   a reviewer, always — the verdict it would synthesise says "reviewer did not
        #   return a usable verdict", which reaches the *producer* as a blocking item to
        #   fix. A whole producer round is then spent re-deriving work nobody found fault
        #   with, against feedback nobody can act on.
        unabsorbed = not result.ok and not killed and not any(s.reviews == stage.id for s in stages)
        interrupted = killed or unabsorbed

        update: dict[str, Any] = {
            "iterations": iterations,
            "stage_id": stage.id,
            "phase": phase,
            "status": _STATUS_OF_PHASE[phase],
            "interrupted": interrupted,
            "interrupted_reason": "killed" if killed else ("failed" if unabsorbed else None),
            "artifacts": [_artifact(state, stage, iteration, artifact_file, result.ok)],
            f"{phase}_iteration": iteration,
        }
        # A verdict from a call that never judged anything is not this reviewer's opinion,
        # so it must not become the prior its retry has to account for by name. The file
        # is still written — it is the record of the attempt, and the retry overwrites it.
        if verdict is not None and not interrupted:
            update["last_verdict"] = verdict
            update["last_verdict_stage"] = stage.id
            update["verdicts"] = {**(state.get("verdicts") or {}), stage.id: verdict}

        if interrupted:
            update |= {"cursor": cursor, "next_node": "killed_stage"}
        elif verdict is not None and not Verdict(**verdict).advances:
            if iterations.get(key, 0) >= _limit(state, stage):
                update |= {"cursor": cursor, "next_node": "exhausted_stage"}
            else:
                # Back to the stage this one reviews — the whole point of `reviews`.
                update |= _at(stages, pipe.index_of(stages, key))
        else:
            update |= _advance(state, stages, cursor)

        if update["next_node"] == "gate_stage":
            update["status"] = "awaiting_gate"
        elif update["next_node"] == "exhausted_stage":
            update["status"] = "blocked"
        return _persist(state, config, update)

    def gate_stage(
        state: WorkItemState, config: RunnableConfig
    ) -> Command[Literal["run_stage", "finalize", "__end__"]]:
        # interrupt() FIRST — this node re-runs from the top on resume.
        stages = _stages(state)
        cursor = min(state.get("cursor", 0), len(stages) - 1)
        stage = stages[cursor]
        decision, _ = _resume(
            interrupt(
                {
                    "kind": "gate",
                    "gate": stage.gate,
                    "stage": stage.id,
                    "item": state["item"],
                    "verdict": state.get("last_verdict"),
                    "artifacts": state.get("artifacts", []),
                    "branch": state.get("branch"),
                    "options": ["approve", "abort"],
                }
            )
        )
        if decision == "abort":
            update = {"status": "aborted"}
            _persist(state, config, update)
            return Command(update=update, goto=END)
        moved = _at(stages, cursor + 1)
        update = {**moved, "status": _next_status(stages, moved)}
        _persist(state, config, update)
        return Command(update=update, goto=moved["next_node"])

    def exhausted_stage(
        state: WorkItemState, config: RunnableConfig
    ) -> Command[Literal["run_stage", "finalize", "__end__"]]:
        # interrupt() FIRST — this node re-runs from the top on resume.
        stages = _stages(state)
        cursor = min(state.get("cursor", 0), len(stages) - 1)
        stage = stages[cursor]
        key = pipe.counter_key(stage)
        decision, extra = _resume(
            interrupt(
                {
                    "kind": "loop_exhausted",
                    "phase": pipe.phase_of(stage),
                    "stage": stage.id,
                    "reviews": stage.reviews,
                    "iterations": (state.get("iterations") or {}).get(key, 0),
                    "verdict": state.get("last_verdict"),
                    "artifacts": state.get("artifacts", []),
                    "options": ["accept", "more", "abort"],
                }
            )
        )
        if decision == "abort":
            update = {"status": "aborted"}
            _persist(state, config, update)
            return Command(update=update, goto=END)
        if decision == "more":
            granted = dict(state.get("extra_iterations") or {})
            granted[key] = int(granted.get(key, 0)) + extra
            moved = _at(stages, pipe.index_of(stages, key))
            update = {
                **moved,
                "extra_iterations": granted,
                "status": _next_status(stages, moved),
            }
            _persist(state, config, update)
            return Command(update=update, goto=moved["next_node"])
        # "accept anyway" is the human overriding the reviewer, so it clears the whole
        # loop — including the gate, which would only ask the same question again.
        moved = _past_loop(state, stages, stage, gated=False)
        update = {**moved, "status": _next_status(stages, moved)}
        _persist(state, config, update)
        return Command(update=update, goto=moved["next_node"])

    def killed_stage(
        state: WorkItemState, config: RunnableConfig
    ) -> Command[Literal["run_stage", "gate_stage", "finalize", "__end__"]]:
        # interrupt() FIRST — this node re-runs from the top on resume.
        stages = _stages(state)
        cursor = min(state.get("cursor", 0), len(stages) - 1)
        stage = stages[cursor]
        decision, _ = _resume(
            interrupt(
                {
                    "kind": "killed",
                    # Why the call did not come back usable: a deliberate kill, or a
                    # failure with no reviewer to turn into a rejecting verdict. The
                    # question — retry, skip or abort — is the same either way.
                    "reason": state.get("interrupted_reason") or "killed",
                    "phase": pipe.phase_of(stage),
                    "stage": stage.id,
                    "role": stage.role,
                    "iteration": (state.get("iterations") or {}).get(pipe.counter_key(stage), 0),
                    "artifacts": state.get("artifacts", []),
                    "options": ["retry", "skip", "abort"],
                }
            )
        )
        if decision == "abort":
            update = {"status": "aborted", "interrupted": False, "interrupted_reason": None}
            _persist(state, config, update)
            return Command(update=update, goto=END)
        if decision == "skip":
            # skip advances past the *loop*, not past a human gate the run configured.
            moved = _past_loop(state, stages, stage, gated=True)
        else:
            moved = _at(stages, cursor)
        update = {
            **moved,
            "interrupted": False,
            "interrupted_reason": None,
            "status": _next_status(stages, moved),
        }
        _persist(state, config, update)
        return Command(update=update, goto=moved["next_node"])

    def _next_status(stages: list[Stage], moved: dict) -> str:
        """The status implied by where the item is heading."""
        if moved["next_node"] == "gate_stage":
            return "awaiting_gate"
        if moved["next_node"] == "finalize":
            return "implementing"
        return _STATUS_OF_PHASE[pipe.phase_of(stages[moved["cursor"]])]

    def finalize(state: WorkItemState, config: RunnableConfig) -> dict:
        """Commit the accepted work, then mark the item done.

        Committing here rather than asking the agent to do it keeps the orchestrator the
        only writer of history, the same way it already owns branches and artifact paths.
        Until this existed the branch tip stayed at `base_ref` and the whole change lived
        as uncommitted worktree state, so `git merge` did nothing and deleting the
        worktree destroyed the work.

        A failure to commit must not fail the item: the change is still on disk and the
        diff artifact still records it, which is strictly better than a `failed` row.
        """
        item = state["item"]
        if state.get("worktree_path") and state.get("branch"):
            wt = Worktree(path=Path(state["worktree_path"]), branch=state["branch"])
            message = f"{item['item_id']}: {item.get('title') or 'orchestra work item'}"
            try:
                commit_worktree(wt, message)
            except (RuntimeError, OSError) as exc:
                log.warning("could not commit %s: %s", item["item_id"], exc)
        return _persist(state, config, {"status": "done", "phase": "done", "next_node": "finalize"})

    # ---- routers -------------------------------------------------------

    def after_stage(state: WorkItemState) -> str:
        return state.get("next_node") or "finalize"

    def after_setup(state: WorkItemState) -> str:
        """Re-entry point for a thread that is already part-way through.

        Re-invoking a paused thread with input restarts the graph from START rather than
        resuming the pending interrupt, so without this the gate that was waiting for a
        human would be reached by re-running the stage that produced it. `next_node` is
        written by whichever node last committed, so this is a lookup — the previous
        version reconstructed the position from four counters and got it wrong twice.
        """
        if state.get("status") in {"done", "aborted"} or state.get("phase") == "done":
            return END
        if state.get("interrupted"):
            # The human never answered the kill; replaying the stage would spend a
            # second agent call to ask the same question.
            return "killed_stage"
        return state.get("next_node") or "run_stage"

    # ---- wiring --------------------------------------------------------

    _TARGETS = ["run_stage", "gate_stage", "exhausted_stage", "killed_stage", "finalize"]

    builder = (
        StateGraph(WorkItemState)
        .add_node("setup_worktree", setup_worktree)
        .add_node("run_stage", run_stage)
        .add_node("gate_stage", gate_stage)
        .add_node("exhausted_stage", exhausted_stage)
        .add_node("killed_stage", killed_stage)
        .add_node("finalize", finalize)
        .add_edge(START, "setup_worktree")
        .add_conditional_edges("setup_worktree", after_setup, [*_TARGETS, END])
        .add_conditional_edges("run_stage", after_stage, _TARGETS)
        .add_edge("finalize", END)
    )
    # gate_stage, exhausted_stage and killed_stage route via Command(goto=…) only —
    # deliberately no static edges out of them, or both targets would execute.
    return builder.compile(checkpointer=checkpointer)
