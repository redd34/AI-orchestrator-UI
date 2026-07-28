"""The run (parent) graph: decide on a list of work items, then drive one child thread each.

The children are *separately compiled* graphs invoked from inside `spawn_children`, not
subgraph nodes, because each item owns its own thread and its own interrupts. Three
consequences shape everything below.

1. **A child's interrupt does not bubble up.** A compiled graph invoked with its own
   `thread_id` catches its own `GraphInterrupt` and returns `__interrupt__` in the output,
   so the parent finishes normally with a row per item saying what is waiting and why.
   Nothing here waits for a human on a child's behalf.
2. **A paused child is resumed with `Command(resume=…)`, never re-invoked with input.**
   Re-invoking a thread that has a pending interrupt restarts it from START; the child's
   re-entry router makes that survivable, but it is not a resume and the gate that was
   waiting is simply reached again. `resume_decisions[item_id]` is what turns a paused
   child into a resumed one, and it is consumed once so a stale "approve" can never
   auto-clear the *next* gate the child reaches.
3. **Every pass is idempotent.** Child thread ids are derived (`<run_id>::<item_id>`),
   finished children are left alone, and a child that already carries its own
   `max_iterations` — the "more" grant a human made at an exhausted loop — is never handed
   the run's original value again, which would silently revoke the grant.

`results` accumulates (its reducer is `operator.add`), so each parent pass appends a fresh
row per item. Use `latest_results()` to collapse that into one row per item.

Two limits worth stating plainly. **`max_parallel` is accepted but not yet honoured** —
items are driven one after another, and `spawn_children` logs that it is doing so rather
than letting the setting look like it works. And an item whose child raises is recorded as
a `failed` row so the items behind it in the queue still get their turn; only a
`RunnerError`, which means a programming error rather than an agent failure, is re-raised.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from orchestra import pipeline as pipe
from orchestra.prompts.loader import render
from orchestra.runners.base import BaseRunner, RunnerError
from orchestra.schemas import (
    DEFAULT_AGENT_SPECS,
    DEFAULT_GATES,
    DEFAULT_MAX_ITERATIONS,
    DEFAULT_MAX_PARALLEL,
    AgentSpec,
    RunState,
    WorkItem,
)
from orchestra.store import Store
from orchestra.work_item import _default_runner_factory, build_work_item_graph

log = logging.getLogger(__name__)

# Appended to the investigate prompt so one call can decompose a goal. It deliberately
# overrides the role's own output contract, which is the last thing in the user message.
MASTER_INSTRUCTION = (
    "\n\n## Overriding instruction\n\n"
    "Ignore the output contract above. Do not investigate and do not write any file.\n"
    "Decompose the goal into the smallest set of independent work items that a separate "
    "agent could pick up one at a time, and print ONLY this JSON object:\n\n"
    '{"items": [{"item_id": "item-1", "title": "...", "description": "...", '
    '"acceptance": ["..."]}]}\n'
)

_TERMINAL = frozenset({"done", "aborted"})

_MARKER = r"(?:[-*+]|\d+[.)])"
_TOP_BULLET = re.compile(rf"^{_MARKER}\s+(.*\S)\s*$")
_SUB_BULLET = re.compile(rf"^\s+{_MARKER}\s+(.*\S)\s*$")
_CHECKBOX = re.compile(r"^\[[ xX]\]\s*")


def parse_items_file(path: Path | str) -> list[dict]:
    """Read a WORK_ITEMS.md-style markdown bullet list into work items.

    Top-level bullets are items; *indented* bullets are the acceptance criteria of the
    item above them, which is how these files are actually written. Headings and prose
    are ignored, and a `[ ]`/`[x]` checkbox marker is stripped.
    """
    items: list[dict] = []
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        top = _TOP_BULLET.match(line)
        if top:
            title = _CHECKBOX.sub("", top.group(1)).strip()
            if title:
                items.append(
                    WorkItem(
                        item_id=f"item-{len(items) + 1}", title=title, description=title
                    ).model_dump()
                )
            continue
        sub = _SUB_BULLET.match(line)
        if sub and items:
            criterion = _CHECKBOX.sub("", sub.group(1)).strip()
            if criterion:
                items[-1]["acceptance"].append(criterion)
    return items


def normalize_items(raw: Any) -> list[dict]:
    """Coerce anything item-shaped into valid `WorkItem` dicts with unique ids.

    The master is an LLM and the edited list at the items gate is hand-typed, so neither
    can be trusted to carry an `item_id` — and `item_id` is what a child's thread id and
    worktree are derived from, so duplicates would make two items share one worktree.
    """
    if not isinstance(raw, list):
        return []
    items: list[dict] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw, start=1):
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title") or entry.get("description") or "").strip()
        if not title:
            continue
        item_id = str(entry.get("item_id") or "").strip() or f"item-{index}"
        candidate = item_id
        suffix = 1
        while candidate in seen:
            suffix += 1
            candidate = f"{item_id}-{suffix}"
        seen.add(candidate)
        acceptance = entry.get("acceptance")
        # Validated here rather than at the first stage: a pipeline whose reviewer points
        # forwards never converges, and finding that out five minutes in costs an agent
        # call. `pipe.validate` raises `PipelineError`, which the CLI and the launch form
        # both surface as a bad parameter before anything is spawned.
        custom = entry.get("pipeline")
        if custom:
            custom = [stage.model_dump() for stage in pipe.validate(custom)]
        items.append(
            WorkItem(
                item_id=candidate,
                title=title,
                description=str(entry.get("description") or title),
                acceptance=[str(a) for a in (acceptance or []) if str(a).strip()],
                skip_investigation=bool(entry.get("skip_investigation")),
                pipeline=custom or None,
            ).model_dump()
        )
    return items


def latest_results(state: RunState) -> list[dict]:
    """One row per item, newest pass wins. `results` accumulates across parent passes."""
    latest: dict[str, dict] = {}
    for row in state.get("results") or []:
        latest[row["item_id"]] = row
    return list(latest.values())


def _gates(state: RunState) -> list[str]:
    """Absent means "the defaults"; an explicit empty list means "no gates"."""
    gates = state.get("gates")
    return list(DEFAULT_GATES) if gates is None else list(gates)


def _specs(state: RunState) -> dict[str, dict]:
    return state.get("agent_specs") or DEFAULT_AGENT_SPECS


def _decision(payload: Any) -> tuple[str, Any]:
    """Normalise a resume value into (decision, edited items).

    Studio and the CLI send `{"decision": …}`; a bare string is accepted because a human
    resuming by hand invariably types one.
    """
    if isinstance(payload, str):
        return payload, None
    if isinstance(payload, dict):
        return str(payload.get("decision", "approve")), payload.get("items")
    return "approve", None


def item_pipeline(state: RunState, item: dict) -> list[dict]:
    """The stage list one item is driven through: its own, else the run's, else the default."""
    return pipe.resolve(
        item=item,
        run_pipeline=state.get("pipeline"),
        agent_specs=_specs(state),
    )


def _child_input(state: RunState, item: dict, existing: dict) -> dict:
    """The input for a *fresh* child invocation.

    `max_iterations` is omitted once the thread has one of its own: a human who granted
    "more" at an exhausted loop raised it, and re-sending the run's value would revoke
    that grant and drop the item straight back onto the same gate.

    `pipeline` is omitted for the same reason and a stronger one: it is resolved once, on
    the item's first pass, and a pipeline edited between passes must not change what a
    half-finished item is doing — the cursor it is holding indexes the list it started
    with.
    """
    payload: dict[str, Any] = {
        "run_id": state["run_id"],
        "item": item,
        "target_repo": state["target_repo"],
        "base_ref": state.get("base_ref") or "HEAD",
        "runs_root": state["runs_root"],
        "agent_specs": _specs(state),
        "prompt_overrides": state.get("prompt_overrides") or {},
        "gates": _gates(state),
    }
    if not existing.get("max_iterations"):
        payload["max_iterations"] = state.get("max_iterations") or DEFAULT_MAX_ITERATIONS
    if not existing.get("pipeline"):
        payload["pipeline"] = item_pipeline(state, item)
    return payload


def _pending(snapshot: Any) -> list[Any]:
    """The interrupt payloads a child thread is currently waiting on."""
    return [i.value for task in snapshot.tasks or () for i in task.interrupts or ()]


def _row(item: dict, thread_id: str, values: dict, pending: list[Any]) -> dict:
    """One result row: enough for a caller to render what happened and what is waiting."""
    return {
        "item_id": item["item_id"],
        "title": item.get("title"),
        "thread_id": thread_id,
        "status": values.get("status") or "queued",
        "phase": values.get("phase"),
        "branch": values.get("branch"),
        "worktree_path": values.get("worktree_path"),
        "interrupt": pending[0] if pending else None,
    }


def _run_status(rows: list[dict]) -> str:
    """The run's status as its item rows imply it.

    Three cases used to collapse into "done" and shouldn't have: `all([])` is True, so a
    run with no items — an aborted item list, or a decomposition that produced nothing —
    reported success; a run every item of which was aborted did too; and a failed item
    was indistinguishable from a blocked one.
    """
    if not rows:
        return "empty"
    if any(row["interrupt"] for row in rows):
        return "paused"
    if any(row["status"] == "failed" for row in rows):
        return "failed"
    statuses = {row["status"] for row in rows}
    if statuses <= _TERMINAL:
        return "done" if "done" in statuses else "aborted"
    return "blocked"


def build_run_graph(
    checkpointer: Any = None,
    runner_factory: Callable[[AgentSpec], BaseRunner] | None = None,
    store: Store | None = None,
):
    factory = runner_factory or _default_runner_factory
    if store is not None:
        store.init_schema()
    # The child needs a checkpointer of its own even when the parent has none, or its
    # gates cannot interrupt at all. Sharing the parent's is what lets a caller read a
    # child thread back; thread ids never collide because the children's are derived.
    child = build_work_item_graph(
        checkpointer=checkpointer or InMemorySaver(),
        runner_factory=factory,
        store=store,
    )

    def _record_run(state: RunState, status: str) -> None:
        if store is None:
            return
        store.upsert_run(
            run_id=state["run_id"],
            goal=state.get("goal"),
            target_repo=state.get("target_repo"),
            base_ref=state.get("base_ref"),
            status=status,
            gates=_gates(state),
            agent_specs=_specs(state),
            # The run's own pipeline, if it has one. Recorded so the UI can show what a
            # finished run was actually configured to do — `agent_specs` alone stopped
            # describing that once the order and the instructions became yours to set.
            pipeline=state.get("pipeline"),
            max_parallel=state.get("max_parallel"),
        )

    # ---- nodes ---------------------------------------------------------

    def load_items(state: RunState) -> dict:
        raw = state.get("items")
        if not raw and state.get("items_file"):
            path = Path(state["items_file"])
            if path.suffix == ".json":
                # The web UI writes items as JSON: markdown bullets cannot carry
                # per-item flags like skip_investigation.
                raw = json.loads(path.read_text(encoding="utf-8"))
            else:
                raw = parse_items_file(path)
        items = normalize_items(raw)
        _record_run(state, "running")
        if not items:
            log.warning("run %s has no work items — nothing to spawn", state.get("run_id"))
        return {"items": items}

    def master_decompose(state: RunState) -> dict:
        """One agent call that turns a goal into a work-item list.

        A failure returns no items rather than raising: an empty run is a run the human
        can inspect and retry, whereas a crash here loses the thread's state.
        """
        _record_run(state, "running")
        goal = (state.get("goal") or "").strip()
        if not goal:
            log.error("start_at='goal' but no goal was given")
            return {"items": []}

        spec = AgentSpec(**_specs(state).get("investigate", DEFAULT_AGENT_SPECS["investigate"]))
        bundle = render(
            "investigate",
            spec.vendor,
            {
                "item": {
                    "item_id": "master",
                    "title": goal,
                    "description": goal,
                    "acceptance": [],
                },
                "repo": state["target_repo"],
                "worktree": state["target_repo"],
                "iteration": 1,
                "reviewed_before": False,
                "prior_verdict": None,
                # Every key `_ctx` builds, because `render` uses StrictUndefined and the
                # prompt files are the user's to edit: a `paths.prior` added to
                # `investigate.md` must not make decomposition the one caller that dies.
                "stage": {},
                "paths": {
                    "out": "",
                    "prior": "",
                    "prior_investigation": "",
                    "investigation": "",
                    "diff": "",
                    "inputs": {},
                },
            },
            override=state.get("prompt_overrides", {}).get("master"),
        )
        bundle.user += MASTER_INSTRUCTION

        try:
            result = factory(spec).run(spec, bundle, Path(state["target_repo"]))
        except Exception as exc:  # a broken CLI must not take the run's state with it
            log.error("master decompose raised: %s", exc)
            return {"items": []}
        if not result.ok:
            log.error("master decompose failed: %s", result.error)
            return {"items": []}

        items = normalize_items((result.parsed or {}).get("items"))
        if not items:
            log.error("master decompose returned no usable items: %s", result.raw_stdout[:500])
        return {"items": items}

    def approve_items(state: RunState) -> dict:
        # interrupt() FIRST — this node re-runs from the top on resume.
        decision, edited = _decision(
            interrupt(
                {
                    "kind": "gate",
                    "gate": "items",
                    "items": state.get("items") or [],
                    "options": ["approve", "edit", "abort"],
                }
            )
        )
        if decision == "abort":
            log.warning("run %s aborted at the items gate", state.get("run_id"))
            _record_run(state, "aborted")
            return {"items": []}
        if edited is not None:
            return {"items": normalize_items(edited)}
        return {}

    def _drive(state: RunState, item: dict, decisions: dict) -> dict:
        """Advance one item's child thread by whatever step it is actually due."""
        item_id = item["item_id"]
        thread_id = f"{state['run_id']}::{item_id}"
        snapshot = child.get_state({"configurable": {"thread_id": thread_id}})
        pending = _pending(snapshot)
        values = dict(snapshot.values or {})

        # LangGraph's default recursion limit is 25 super-steps, which the four-stage
        # pipeline fits inside only just. A longer pipeline, or more rounds, would die
        # with GraphRecursionError — recorded as a *failed* item — instead of pausing at
        # the exhausted-loop gate that exists to ask about exactly this.
        stages = pipe.parse(values.get("pipeline") or item_pipeline(state, item))
        cfg = {
            "configurable": {"thread_id": thread_id},
            "recursion_limit": pipe.recursion_limit(stages, state.get("max_iterations")),
        }

        if pending and item_id in decisions:
            child.invoke(Command(resume=decisions[item_id]), cfg)
        elif pending:
            log.info("item %s is paused, awaiting a decision", item_id)
            return _row(item, thread_id, values, pending)
        elif values.get("status") in _TERMINAL:
            return _row(item, thread_id, values, pending)
        else:
            if item_id in decisions:
                log.warning("decision for %s ignored: that thread is not paused", item_id)
            child.invoke(_child_input(state, item, values), cfg)

        snapshot = child.get_state(cfg)
        return _row(item, thread_id, dict(snapshot.values or {}), _pending(snapshot))

    def _error_row(state: RunState, item: dict, exc: Exception) -> dict:
        """One item's failure is that item's, not the run's — the rest still get a turn."""
        thread_id = f"{state['run_id']}::{item['item_id']}"
        try:
            snapshot = child.get_state({"configurable": {"thread_id": thread_id}})
            values = dict(snapshot.values or {})
        except Exception:  # a row is worth more than a second traceback
            values = {}
        row = _row(item, thread_id, values, [])
        row["status"] = "failed"
        row["error"] = f"{type(exc).__name__}: {exc}"
        return row

    def _failed_row(state: RunState, item: dict, error: str) -> dict:
        """Re-report a remembered failure without touching the child thread."""
        thread_id = f"{state['run_id']}::{item['item_id']}"
        row = _row(item, thread_id, {}, [])
        row["status"] = "failed"
        row["error"] = error
        return row

    def spawn_children(state: RunState) -> dict:
        """Drive every item's thread once. Safe to re-run: see the module docstring."""
        items = state.get("items") or []
        decisions = state.get("resume_decisions") or {}
        parallel = state.get("max_parallel") or DEFAULT_MAX_PARALLEL
        if parallel > 1 and len(items) > 1:
            log.info(
                "max_parallel=%d accepted but not yet honoured — the %d items run sequentially",
                parallel,
                len(items),
            )

        failed = dict(state.get("failed_items") or {})
        rows = []
        for item in items:
            item_id = item["item_id"]
            if item_id in failed and item_id not in decisions:
                # Already known broken and nobody asked to retry it. Driving it again
                # would spend another agent call on the same crash — and because the
                # crash prevents the iteration counter committing, there is no
                # max_iterations backstop to stop that repeating forever.
                log.info("item %s is failed; send it a decision to retry", item_id)
                rows.append(_failed_row(state, item, failed[item_id]))
                continue
            try:
                rows.append(_drive(state, item, decisions))
                failed.pop(item_id, None)
            except RunnerError:
                # A programming error or a scripted test runner that ran dry. Swallowing
                # it would hide a runaway loop behind a "failed" row.
                raise
            except Exception as exc:
                log.error("item %s failed: %s", item_id, exc)
                row = _error_row(state, item, exc)
                failed[item_id] = row["error"]
                rows.append(row)
        _record_run(state, _run_status(rows))
        # Decisions are consumed: leaving them in state would silently answer the *next*
        # gate each child reaches with the answer a human gave to the previous one.
        return {"results": rows, "resume_decisions": {}, "failed_items": failed}

    # ---- routers -------------------------------------------------------

    def route_entry(state: RunState) -> Literal["master_decompose", "load_items"]:
        # Once items exist, never decompose again: a resume pass re-enters here, and a
        # second decomposition is a paid call that replaces the queue and orphans any
        # paused child (2026-07-25 audit, bug 1).
        if state.get("items"):
            return "load_items"
        return "master_decompose" if state.get("start_at") == "goal" else "load_items"

    def route_after_items(state: RunState) -> Literal["approve_items", "spawn_children"]:
        """The items gate approves the *list*, so it fires once, before any child exists.

        Every later parent pass is there to drive children that are already running; a
        second interrupt asking the human to re-approve the same list would just be in
        the way of resuming them.
        """
        if "items" in _gates(state) and not state.get("results"):
            return "approve_items"
        return "spawn_children"

    # ---- wiring --------------------------------------------------------

    return (
        StateGraph(RunState)
        .add_node("master_decompose", master_decompose)
        .add_node("load_items", load_items)
        .add_node("approve_items", approve_items)
        .add_node("spawn_children", spawn_children)
        .add_conditional_edges(START, route_entry, ["master_decompose", "load_items"])
        .add_conditional_edges(
            "master_decompose", route_after_items, ["approve_items", "spawn_children"]
        )
        .add_conditional_edges("load_items", route_after_items, ["approve_items", "spawn_children"])
        .add_edge("approve_items", "spawn_children")
        .add_edge("spawn_children", END)
        .compile(checkpointer=checkpointer)
    )
