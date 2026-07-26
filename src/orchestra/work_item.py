"""The work-item child graph: investigate ⇄ review, then implement ⇄ review.

Three properties keep this graph honest when it is interrupted and resumed, and every one
of them is a rule from the design spec §7 rather than a preference:

- Every node that pauses calls `interrupt()` as its first statement, because resuming
  re-runs the node from the top.
- Every node is safe to re-run. `setup_worktree` in particular seeds state only where it
  is missing: the parent graph re-invokes a paused child thread with the item's *initial*
  input, which restarts this graph from START, so a setup node that reset the iteration
  counters would silently replay the whole investigation.
- Nodes that route with `Command(goto=…)` have no static edge out of them, or both
  destinations would run.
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

from orchestra.depth import choose_depth
from orchestra.prompts.loader import render
from orchestra.runners.base import BaseRunner
from orchestra.runners.claude_code import ClaudeRunner
from orchestra.runners.codex import CodexRunner
from orchestra.runners.cursor import CursorRunner
from orchestra.schemas import (
    DEFAULT_MAX_ITERATIONS,
    AgentSpec,
    Artifact,
    Effort,
    RunnerResult,
    Verdict,
    WorkItemState,
)
from orchestra.store import Store
from orchestra.workspace import (
    Worktree,
    capture_diff,
    commit_worktree,
    dev_notes_path,
    ensure_dev_notes,
    ensure_worktree,
    worktree_path,
)

log = logging.getLogger(__name__)

RUNNERS: dict[str, type[BaseRunner]] = {
    "claude": ClaudeRunner,
    "codex": CodexRunner,
    "cursor": CursorRunner,
}


def _default_runner_factory(spec: AgentSpec) -> BaseRunner:
    try:
        return RUNNERS[spec.vendor]()
    except KeyError:
        raise ValueError(f"no runner for vendor {spec.vendor!r}") from None


def _cwd(state: WorkItemState) -> Path:
    """Where an agent for this item runs. The worktree once setup has been through."""
    return Path(state.get("worktree_path") or state["target_repo"])


def _item_dir(state: WorkItemState) -> Path:
    # Derived from workspace.worktree_path so the artifact directory and the worktree
    # agree on the resolved runs_root — comparing the two as strings otherwise fails.
    return worktree_path(Path(state["runs_root"]), state["run_id"], state["item"]["item_id"]).parent


def _consume_control(state: WorkItemState, role: str, iteration: int) -> bool:
    """True if a kill marker aimed at *this* invocation was present, removing it.

    Call this only once a call has already failed. Consuming it here is what makes a
    deliberate kill pause the item exactly once, while timeouts and crashes keep costing
    a normal loop iteration; consuming it on a *successful* call would let a marker
    written mid-run evaporate against the wrong stage.

    The role/iteration check is what stops an *orphaned* marker — one whose agent
    finished before the signal landed — from lying in wait and dressing up some later,
    unrelated timeout as a deliberate kill. A marker naming a different invocation is
    stale by definition, so it is removed and ignored.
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
    # An unscoped marker (hand-written, or from an older server) still counts: only a
    # marker that names a *different* invocation is rejected.
    aimed_role = payload.get("role")
    aimed_iteration = payload.get("iteration")
    if aimed_role is not None and aimed_role != role:
        return False
    return not (aimed_iteration is not None and int(aimed_iteration) != int(iteration))


def _max_iterations(state: WorkItemState) -> int:
    return state.get("max_iterations") or DEFAULT_MAX_ITERATIONS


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


def _review_status(state: WorkItemState, gate: str, iteration: int, verdict: dict, ongoing: str):
    """The item status a reviewer's verdict implies, so the registry mirrors the graph."""
    if Verdict(**verdict).advances:
        return "awaiting_gate" if gate in state.get("gates", []) else ongoing
    if iteration >= _max_iterations(state):
        return "blocked"
    return ongoing


def _prior_verdict(state: WorkItemState) -> dict | None:
    """The rejection the next agent must answer, or None.

    An *advancing* verdict is deliberately not passed on: the prompts read `prior_verdict`
    as "a reviewer rejected your previous attempt", so handing the implementer the
    investigation's approval would invent a rejection that never happened.
    """
    raw = state.get("last_verdict")
    if not raw:
        return None
    verdict = Verdict(**raw)
    return None if verdict.advances else verdict.model_dump()


def _ctx(
    state: WorkItemState,
    *,
    iteration: int,
    out_name: str,
    inv_iteration: int,
    impl_iteration: int,
) -> dict[str, Any]:
    """Prompt context. `render` uses StrictUndefined, so every key here is required.

    `inv_iteration` and `impl_iteration` are tracked separately on purpose: the
    implementer must be pointed at the investigation that was *approved*, which is not
    the same version number as the implementation round it is working on.
    """
    d = _item_dir(state)
    return {
        "item": state["item"],
        "repo": state["target_repo"],
        "worktree": state.get("worktree_path", ""),
        "iteration": iteration,
        "paths": {
            "investigation": str(d / f"investigation.v{inv_iteration}.md"),
            "diff": str(d / f"diff.v{impl_iteration}.patch"),
            "out": str(d / out_name),
            # The previous round's report, so a rejected investigator revises instead of
            # re-reading the whole repository cold. Empty on the first round.
            "prior_investigation": (
                str(d / f"investigation.v{inv_iteration - 1}.md") if inv_iteration > 1 else ""
            ),
            # The implementer/reviewer channel. Inside the worktree, so the path is
            # stable across every round of the loop, and git-excluded so it never
            # reaches a diff. Both loop roles are given it; the file is created by
            # the orchestrator before the first `implement` call.
            "dev_notes": str(dev_notes_path(_cwd(state))),
        },
        "prior_verdict": _prior_verdict(state),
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
        role: str,
        *,
        iteration: int,
        out_name: str,
        inv_iteration: int,
        impl_iteration: int,
        expect_json: bool = True,
        spec_patch: dict | None = None,
    ) -> RunnerResult:
        # The patch is applied to the staffed spec, not to state: staffing is the
        # operator's standing decision, and a per-call choice must not overwrite it.
        spec = AgentSpec(**{**state["agent_specs"][role], **(spec_patch or {})})
        ctx = _ctx(
            state,
            iteration=iteration,
            out_name=out_name,
            inv_iteration=inv_iteration,
            impl_iteration=impl_iteration,
        )
        # The effort this call actually runs at, in the words a prompt can use. A role
        # told to work "at the given level" has to be told the level, and `None` — the
        # rung where no flag is passed — has no written form of its own.
        ctx["depth"] = spec.effort or "default"
        bundle = render(
            role,
            spec.vendor,
            ctx,
            override=state.get("prompt_overrides", {}).get(role),
        )
        cwd = _cwd(state)
        log_prefix = _item_dir(state) / "logs" / f"{role}.v{iteration}"
        return factory(spec).run(
            spec,
            bundle,
            cwd,
            expect_json=expect_json,
            log_prefix=log_prefix,
            meta={
                "role": role,
                "iteration": iteration,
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
        """
        body = result.raw_stdout.strip() or f"(no output — runner error: {result.error})"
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
            iteration=iteration,
            worktree_path=merged.get("worktree_path"),
            branch=merged.get("branch"),
            artifacts=artifacts,
            last_verdict=merged.get("last_verdict"),
        )
        return update

    def _artifact(state: WorkItemState, role: str, iteration: int, name: str, kind, ok: bool):
        return Artifact(
            role=role,
            iteration=iteration,
            path=str(_item_dir(state) / name),
            kind=kind,
            ok=ok,
        ).model_dump()

    # ---- nodes ---------------------------------------------------------

    def setup_worktree(state: WorkItemState, config: RunnableConfig) -> dict:
        """Re-runs whenever a paused thread is re-invoked with its initial input.

        `ensure_worktree` is check-before-create, and everything else here is seeded with
        `state.get(...)` rather than overwritten — resetting the counters or the verdict
        would restart a half-finished item from the top.
        """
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
            "phase": state.get("phase") or "investigation",
            "status": state.get("status") or "investigating",
            "investigation_iteration": state.get("investigation_iteration", 0),
            "implementation_iteration": state.get("implementation_iteration", 0),
        }
        return _persist(state, config, update)

    def investigate(state: WorkItemState, config: RunnableConfig) -> dict:
        it = state.get("investigation_iteration", 0) + 1
        name = f"investigation.v{it}.md"
        result = _call(
            state,
            "investigate",
            iteration=it,
            out_name=name,
            inv_iteration=it,
            impl_iteration=max(state.get("implementation_iteration", 0), 1),
            expect_json=False,
        )
        _write_report(state, name, result)
        # `not result.ok` first: the marker must survive a stage that succeeded.
        interrupted = not result.ok and _consume_control(state, "investigate", it)
        update = {
            "investigation_iteration": it,
            "phase": "investigation",
            "status": "investigating",
            "interrupted": interrupted,
            "artifacts": [_artifact(state, "investigate", it, name, "report", result.ok)],
        }
        return _persist(state, config, update)

    def investigation_review(state: WorkItemState, config: RunnableConfig) -> dict:
        it = state["investigation_iteration"]
        name = f"review.v{it}.json"
        result = _call(
            state,
            "investigation_review",
            iteration=it,
            out_name=name,
            inv_iteration=it,
            impl_iteration=max(state.get("implementation_iteration", 0), 1),
        )
        verdict = _verdict_of(result)
        # The verdict only ever exists in the reviewer's stdout; nothing else persists it.
        (_item_dir(state) / name).write_text(json.dumps(verdict, indent=2), encoding="utf-8")

        status = _review_status(state, "investigation", it, verdict, "investigating")
        interrupted = not result.ok and _consume_control(state, "investigation_review", it)

        update = {
            "last_verdict": verdict,
            "status": status,
            "interrupted": interrupted,
            "artifacts": [_artifact(state, "investigation_review", it, name, "verdict", result.ok)],
        }
        return _persist(state, config, update)

    def implement(state: WorkItemState, config: RunnableConfig) -> dict:
        it = state.get("implementation_iteration", 0) + 1
        name = f"diff.v{it}.patch"
        # Before the call, not after: the prompt hands the implementer this path and
        # tells it to write there, and an agent should not have to create it first.
        ensure_dev_notes(_cwd(state))
        result = _call(
            state,
            "implement",
            iteration=it,
            out_name=f"implementation.v{it}.md",
            inv_iteration=state.get("investigation_iteration") or 0,
            impl_iteration=it,
            expect_json=False,
        )
        _write_report(state, f"implementation.v{it}.md", result)
        wt = Worktree(path=Path(state["worktree_path"]), branch=state["branch"])
        (_item_dir(state) / name).write_text(capture_diff(wt, state["base_ref"]), encoding="utf-8")

        interrupted = not result.ok and _consume_control(state, "implement", it)
        update = {
            "implementation_iteration": it,
            "phase": "implementation",
            "status": "implementing",
            "interrupted": interrupted,
            "artifacts": [_artifact(state, "implement", it, name, "diff", result.ok)],
        }
        return _persist(state, config, update)

    def _review_depth(state: WorkItemState, iteration: int) -> Effort | None:
        """How deeply this review thinks: from the size of the change it is reviewing,
        raised by the implementer's marker, clamped to the staffed effort.

        Both inputs are read from disk rather than state — the diff is the artifact
        `implement` just wrote, and the notes are whatever the agent left there. Neither
        belongs in the checkpoint.
        """
        diff = _item_dir(state) / f"diff.v{iteration}.patch"
        notes = dev_notes_path(_cwd(state))
        return choose_depth(
            diff.read_text(encoding="utf-8") if diff.exists() else "",
            notes=notes.read_text(encoding="utf-8") if notes.exists() else "",
            ceiling=AgentSpec(**state["agent_specs"]["code_review"]).effort,
        )

    def code_review(state: WorkItemState, config: RunnableConfig) -> dict:
        it = state["implementation_iteration"]
        name = f"code_review.v{it}.json"
        result = _call(
            state,
            "code_review",
            iteration=it,
            out_name=name,
            inv_iteration=state.get("investigation_iteration") or 0,
            impl_iteration=it,
            spec_patch={"effort": _review_depth(state, it)},
        )
        verdict = _verdict_of(result)
        (_item_dir(state) / name).write_text(json.dumps(verdict, indent=2), encoding="utf-8")

        status = _review_status(state, "final", it, verdict, "implementing")
        interrupted = not result.ok and _consume_control(state, "code_review", it)

        update = {
            "last_verdict": verdict,
            "status": status,
            "interrupted": interrupted,
            "artifacts": [_artifact(state, "code_review", it, name, "verdict", result.ok)],
        }
        return _persist(state, config, update)

    def gate_investigation(
        state: WorkItemState, config: RunnableConfig
    ) -> Command[Literal["implement", "__end__"]]:
        # interrupt() FIRST — this node re-runs from the top on resume.
        decision, _ = _resume(
            interrupt(
                {
                    "kind": "gate",
                    "gate": "investigation",
                    "item": state["item"],
                    "verdict": state.get("last_verdict"),
                    "artifacts": state.get("artifacts", []),
                    "options": ["approve", "abort"],
                }
            )
        )
        if decision == "abort":
            update = {"status": "aborted"}
            _persist(state, config, update)
            return Command(update=update, goto=END)
        update = {"phase": "implementation", "status": "implementing"}
        _persist(state, config, update)
        return Command(update=update, goto="implement")

    def gate_final(
        state: WorkItemState, config: RunnableConfig
    ) -> Command[Literal["finalize", "__end__"]]:
        decision, _ = _resume(
            interrupt(
                {
                    "kind": "gate",
                    "gate": "final",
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
        return Command(goto="finalize")

    def killed_investigation(
        state: WorkItemState, config: RunnableConfig
    ) -> Command[Literal["investigate", "implement", "gate_investigation", "__end__"]]:
        # interrupt() FIRST — this node re-runs from the top on resume.
        decision, _ = _resume(
            interrupt(
                {
                    "kind": "killed",
                    "phase": "investigation",
                    "iteration": state.get("investigation_iteration", 0),
                    "artifacts": state.get("artifacts", []),
                    "options": ["retry", "skip", "abort"],
                }
            )
        )
        if decision == "abort":
            update = {"status": "aborted", "interrupted": False}
            _persist(state, config, update)
            return Command(update=update, goto=END)
        if decision == "skip":
            # skip advances past the *stage*, not past a human gate the run configured.
            if "investigation" in state.get("gates", []):
                update = {"interrupted": False, "status": "awaiting_gate"}
                _persist(state, config, update)
                return Command(update=update, goto="gate_investigation")
            update = {
                "interrupted": False,
                "phase": "implementation",
                "status": "implementing",
            }
            _persist(state, config, update)
            return Command(update=update, goto="implement")
        update = {"interrupted": False, "status": "investigating"}
        _persist(state, config, update)
        return Command(update=update, goto="investigate")

    def killed_implementation(
        state: WorkItemState, config: RunnableConfig
    ) -> Command[Literal["implement", "gate_final", "finalize", "__end__"]]:
        decision, _ = _resume(
            interrupt(
                {
                    "kind": "killed",
                    "phase": "implementation",
                    "iteration": state.get("implementation_iteration", 0),
                    "artifacts": state.get("artifacts", []),
                    "options": ["retry", "skip", "abort"],
                }
            )
        )
        if decision == "abort":
            update = {"status": "aborted", "interrupted": False}
            _persist(state, config, update)
            return Command(update=update, goto=END)
        if decision == "skip":
            if "final" in state.get("gates", []):
                update = {"interrupted": False, "status": "awaiting_gate"}
                _persist(state, config, update)
                return Command(update=update, goto="gate_final")
            update = {"interrupted": False}
            _persist(state, config, update)
            return Command(update=update, goto="finalize")
        update = {"interrupted": False, "status": "implementing"}
        _persist(state, config, update)
        return Command(update=update, goto="implement")

    def exhausted_investigation(
        state: WorkItemState, config: RunnableConfig
    ) -> Command[Literal["investigate", "implement", "__end__"]]:
        decision, extra = _resume(
            interrupt(
                {
                    "kind": "loop_exhausted",
                    "phase": "investigation",
                    "iterations": state["investigation_iteration"],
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
            update = {
                "max_iterations": _max_iterations(state) + extra,
                "status": "investigating",
            }
            _persist(state, config, update)
            return Command(update=update, goto="investigate")
        update = {"phase": "implementation", "status": "implementing"}
        _persist(state, config, update)
        return Command(update=update, goto="implement")

    def exhausted_implementation(
        state: WorkItemState, config: RunnableConfig
    ) -> Command[Literal["implement", "finalize", "__end__"]]:
        decision, extra = _resume(
            interrupt(
                {
                    "kind": "loop_exhausted",
                    "phase": "implementation",
                    "iterations": state["implementation_iteration"],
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
            update = {
                "max_iterations": _max_iterations(state) + extra,
                "status": "implementing",
            }
            _persist(state, config, update)
            return Command(update=update, goto="implement")
        return Command(goto="finalize")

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
        return _persist(state, config, {"status": "done", "phase": "done"})

    # ---- routers -------------------------------------------------------

    def after_investigate(
        state: WorkItemState,
    ) -> Literal["killed_investigation", "investigation_review"]:
        return "killed_investigation" if state.get("interrupted") else "investigation_review"

    def after_implement(state: WorkItemState) -> Literal["killed_implementation", "code_review"]:
        return "killed_implementation" if state.get("interrupted") else "code_review"

    def after_investigation_review(
        state: WorkItemState,
    ) -> Literal[
        "investigate",
        "gate_investigation",
        "implement",
        "exhausted_investigation",
        "killed_investigation",
    ]:
        if state.get("interrupted"):
            return "killed_investigation"
        verdict = Verdict(**state["last_verdict"])
        if verdict.advances:
            if "investigation" in state.get("gates", []):
                return "gate_investigation"
            return "implement"
        if state["investigation_iteration"] >= _max_iterations(state):
            return "exhausted_investigation"
        return "investigate"

    def after_code_review(
        state: WorkItemState,
    ) -> Literal[
        "implement",
        "gate_final",
        "finalize",
        "exhausted_implementation",
        "killed_implementation",
    ]:
        if state.get("interrupted"):
            return "killed_implementation"
        verdict = Verdict(**state["last_verdict"])
        if verdict.advances:
            return "gate_final" if "final" in state.get("gates", []) else "finalize"
        if state["implementation_iteration"] >= _max_iterations(state):
            return "exhausted_implementation"
        return "implement"

    def after_setup(state: WorkItemState) -> str:
        """Re-entry point for a thread that is already part-way through.

        Re-invoking a paused thread with input restarts the graph from START rather than
        resuming the pending interrupt, so without this the gate that was waiting for a
        human would be reached by re-running the investigation that produced it.
        """
        if state.get("status") in {"done", "aborted"} or state.get("phase") == "done":
            return END
        if state.get("interrupted"):
            # The human never answered the kill; replaying the stage would spend a
            # second agent call to ask the same question.
            return (
                "killed_implementation"
                if state.get("phase") == "implementation"
                else "killed_investigation"
            )
        if state.get("phase") == "implementation":
            if not state.get("implementation_iteration") or not state.get("last_verdict"):
                return "implement"
            return after_code_review(state)
        if state["item"].get("skip_investigation") and not state.get("investigation_iteration"):
            # phase is still "investigation" on a fresh thread; implement() sets it.
            return "implement"
        if not state.get("investigation_iteration") or not state.get("last_verdict"):
            return "investigate"
        return after_investigation_review(state)

    # ---- wiring --------------------------------------------------------

    builder = (
        StateGraph(WorkItemState)
        .add_node("setup_worktree", setup_worktree)
        .add_node("investigate", investigate)
        .add_node("investigation_review", investigation_review)
        .add_node("gate_investigation", gate_investigation)
        .add_node("exhausted_investigation", exhausted_investigation)
        .add_node("implement", implement)
        .add_node("code_review", code_review)
        .add_node("gate_final", gate_final)
        .add_node("exhausted_implementation", exhausted_implementation)
        .add_node("killed_investigation", killed_investigation)
        .add_node("killed_implementation", killed_implementation)
        .add_node("finalize", finalize)
        .add_edge(START, "setup_worktree")
        .add_conditional_edges(
            "setup_worktree",
            after_setup,
            [
                "investigate",
                "gate_investigation",
                "exhausted_investigation",
                "implement",
                "gate_final",
                "exhausted_implementation",
                "finalize",
                "killed_investigation",
                "killed_implementation",
                END,
            ],
        )
        .add_conditional_edges(
            "investigate", after_investigate, ["killed_investigation", "investigation_review"]
        )
        .add_conditional_edges(
            "investigation_review",
            after_investigation_review,
            [
                "investigate",
                "gate_investigation",
                "implement",
                "exhausted_investigation",
                "killed_investigation",
            ],
        )
        .add_conditional_edges(
            "implement", after_implement, ["killed_implementation", "code_review"]
        )
        .add_conditional_edges(
            "code_review",
            after_code_review,
            [
                "implement",
                "gate_final",
                "finalize",
                "exhausted_implementation",
                "killed_implementation",
            ],
        )
        .add_edge("finalize", END)
    )
    # gate_* and exhausted_* nodes route via Command(goto=…) only — deliberately
    # no static edges out of them, or both targets would execute.
    return builder.compile(checkpointer=checkpointer)
