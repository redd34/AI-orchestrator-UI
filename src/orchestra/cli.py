"""The `orchestra` command line: start a run, list runs, inspect one, resume a paused item.

`resume` is not a convenience. The default gates are `["investigation", "final"]`, so every
realistic run stops with a child waiting for a human — without a way to answer that, a run is
a dead end.

How a pause reaches this file matters, because it is not where you would look for it. Each work
item is a *separately compiled* graph invoked with its own `thread_id`, so a child catches its
own `GraphInterrupt` and the parent finishes normally (see the `graph.py` docstring). Therefore:

- `result["__interrupt__"]` on the parent only ever means the parent's *own* items gate.
- a child paused at a phase gate shows up as `row["interrupt"]` inside `results`, which is why
  rendering goes through `latest_results()` — `results` accumulates one row per item per pass.
- resuming a child is a *new parent pass* carrying `resume_decisions={item_id: decision}` on the
  same parent thread (the run id). The parent consumes each decision once.

Both the checkpointer and the registry live under one directory, chosen by `ORCHESTRA_DB`.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any

import typer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from pydantic import ValidationError

from orchestra.graph import build_run_graph, latest_results
from orchestra.runners.base import BaseRunner
from orchestra.schemas import (
    DEFAULT_AGENT_SPECS,
    DEFAULT_GATES,
    DEFAULT_MAX_ITERATIONS,
    DEFAULT_MAX_PARALLEL,
    AgentSpec,
)
from orchestra.store import DEFAULT_DB, Store

app = typer.Typer(
    help="Local multi-agent orchestrator: investigate/review, then implement/code-review.",
    no_args_is_help=True,
)

# Test seam. Graph tests must never spawn a real agent CLI, and the CLI is the one place that
# would: tests set this to a factory returning a StubRunner. None means the real runners.
RUNNER_FACTORY: Callable[[AgentSpec], BaseRunner] | None = None

# What a human may type at a gate. `approve`/`abort` answer a phase gate; an exhausted loop
# offers `accept`/`more`/`abort`; a killed agent offers `retry`/`skip`/`abort`. The graph
# normalises anything else to "carry on", so an unknown decision is rejected here rather
# than silently approving something. `edit` is deliberately absent: editing the item list
# needs a new list, which only Studio can supply.
DECISIONS = ("approve", "abort", "accept", "more", "retry", "skip")


# ---------------------------------------------------------------------------
# paths
# ---------------------------------------------------------------------------


def _db_path() -> Path:
    return Path(os.environ.get("ORCHESTRA_DB") or DEFAULT_DB)


def _checkpoint_path() -> Path:
    """The checkpointer sits beside the registry, so one ORCHESTRA_DB moves both."""
    return _db_path().parent / "checkpoints.db"


def _cfg(run_id: str) -> dict:
    return {"configurable": {"thread_id": run_id}}


def pid_alive(pid: int) -> bool:
    """Signal-0 liveness probe. False for a dead or never-existing pid.

    Non-positive pids are rejected before the syscall: `os.kill(0, …)` targets the
    *caller's own process group*, so a meta.json missing its pid would otherwise read
    as "running" forever — and whoever pressed kill would signal the server itself.
    """
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError, ValueError):
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    return True


@contextmanager
def _pidfile(runs_root: Path, run_id: str) -> Iterator[None]:
    """Mark this process as the one driving the run, for the UI's liveness check.

    Best-effort on cleanup: a crash leaves a stale file, which is exactly the case
    the viewer detects by probing the pid inside it.
    """
    run_dir = runs_root / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    pidfile = run_dir / "run.pid"
    pidfile.write_text(str(os.getpid()), encoding="utf-8")
    try:
        yield
    finally:
        pidfile.unlink(missing_ok=True)


@contextmanager
def _open_run_graph() -> Iterator[tuple[Any, Store]]:
    """`SqliteSaver.from_conn_string` is a context manager — the graph is only usable inside it."""
    store = Store(_db_path())
    store.init_schema()
    _checkpoint_path().parent.mkdir(parents=True, exist_ok=True)
    with SqliteSaver.from_conn_string(str(_checkpoint_path())) as checkpointer:
        yield (
            build_run_graph(
                checkpointer=checkpointer,
                runner_factory=RUNNER_FACTORY,
                store=store,
            ),
            store,
        )


# ---------------------------------------------------------------------------
# parsing and rendering
# ---------------------------------------------------------------------------


def _parse_gates(raw: str) -> list[str]:
    """`--gates ""` means no gates at all, and must not become `[""]`.

    The graph reads an absent `gates` as "the defaults" and an empty list as "none", so the
    difference between `[]` and `[""]` is the difference between an ungated run and a run
    whose gate names never match anything.
    """
    return [gate.strip() for gate in raw.split(",") if gate.strip()]


def _verdict_lines(verdict: dict | None, indent: str) -> list[str]:
    """The verdict and rationale that led to a gate — the thing a human actually judges."""
    if not verdict:
        return []
    state = "approved" if verdict.get("approved") else "rejected"
    head = f"{indent}verdict: {state} (confidence {verdict.get('confidence') or '?'})"
    rationale = str(verdict.get("rationale") or "").strip()
    lines = [f"{head} — {rationale}" if rationale else head]
    for issue in verdict.get("blocking") or []:
        where = issue.get("where") or "-"
        lines.append(f"{indent}  blocking: {issue.get('what')} [{where}] — {issue.get('why')}")
    return lines


def _resume_lines(run_id: str, options: list[str], item_id: str | None, indent: str) -> list[str]:
    """The literal commands that answer this pause. A pause the human cannot answer is a hang."""
    target = f" --item {item_id}" if item_id else ""
    lines = []
    for option in options or ["approve", "abort"]:
        if option == "edit":
            lines.append(f"{indent}(to edit the item list, use Studio: langgraph dev)")
            continue
        extra = " --extra 2" if option == "more" else ""
        lines.append(f"{indent}orchestra resume {run_id}{target} --decision {option}{extra}")
    return lines


def _pause_lines(run_id: str, item_id: str | None, payload: dict) -> list[str]:
    """Render one pending interrupt: which item, which gate, why, and what to type next."""
    who = item_id or "the item list"
    if payload.get("kind") == "loop_exhausted":
        head = (
            f"  {who}: {payload.get('phase')} loop exhausted after "
            f"{payload.get('iterations')} iteration(s)"
        )
    else:
        head = f"  {who}: waiting at the {payload.get('gate')} gate"
    lines = [head, *_verdict_lines(payload.get("verdict"), "    ")]
    if payload.get("items"):
        for item in payload["items"]:
            lines.append(f"    proposed: {item.get('item_id')}  {item.get('title')}")
    lines.append("    resume with:")
    lines.extend(_resume_lines(run_id, payload.get("options") or [], item_id, "      "))
    return lines


def _render_pass(run_id: str, result: dict) -> None:
    """Everything one parent pass produced: a row per item, then every pending pause.

    Exits non-zero when an item failed outright, so a script driving this can tell the
    difference between "waiting for you" and "went wrong".
    """
    rows = latest_results(result)
    typer.echo(f"run {run_id}")
    if not rows:
        typer.echo("  no work items")
    for row in rows:
        typer.echo(
            f"  {row['item_id']:<16} {row['status']:<14} "
            f"{row.get('phase') or '-':<15} {row.get('branch') or '-'}"
        )
        if row.get("error"):
            typer.echo(f"    error: {row['error']}")

    # A parent interrupt is the items gate — the only gate the parent owns itself.
    parent = result.get("__interrupt__") or ()
    paused = [row for row in rows if row.get("interrupt")]
    if parent or paused:
        typer.echo("")
        typer.echo("paused — waiting for a decision:")
        for pending in parent:
            for line in _pause_lines(run_id, None, dict(pending.value or {})):
                typer.echo(line)
        for row in paused:
            for line in _pause_lines(run_id, row["item_id"], dict(row["interrupt"])):
                typer.echo(line)

    if any(row["status"] == "failed" for row in rows):
        raise typer.Exit(1)


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


@app.command()
def run(
    repo: Annotated[Path, typer.Option("--repo", help="Target repository to work in.")],
    goal: Annotated[
        str | None, typer.Option("--goal", help="Goal for the master to decompose.")
    ] = None,
    items: Annotated[
        Path | None,
        typer.Option(
            "--items",
            help=(
                "Work items: a WORK_ITEMS.md-style bullet list, or a .json array of "
                "{item_id, title, description, acceptance, skip_investigation}."
            ),
        ),
    ] = None,
    base_ref: Annotated[
        str, typer.Option("--base-ref", help="Ref each worktree branches from.")
    ] = "main",
    max_iterations: Annotated[
        int, typer.Option("--max-iterations", help="Review rounds per loop before pausing.")
    ] = DEFAULT_MAX_ITERATIONS,
    max_parallel: Annotated[
        int, typer.Option("--max-parallel", help="Accepted, not yet honoured: items are serial.")
    ] = DEFAULT_MAX_PARALLEL,
    gates: Annotated[
        str,
        typer.Option(
            "--gates",
            help="Comma-separated human gates: items, investigation, final. Empty for none.",
        ),
    ] = ",".join(DEFAULT_GATES),
    runs_root: Annotated[
        Path | None,
        typer.Option("--runs-root", help="Where worktrees and artifacts go (default ./runs)."),
    ] = None,
    run_id_opt: Annotated[
        str | None,
        typer.Option("--run-id", help="Caller-chosen run id (the web UI pre-generates one)."),
    ] = None,
    agent_specs: Annotated[
        Path | None,
        typer.Option("--agent-specs", help="JSON file: {role: {vendor, model, effort, sandbox}}."),
    ] = None,
) -> None:
    """Start a run from a goal or a list of work items."""
    if not goal and not items:
        raise typer.BadParameter("provide either --goal or --items")
    if goal and items:
        raise typer.BadParameter("provide either --goal or --items, not both")
    if items and not items.exists():
        raise typer.BadParameter(f"no such items file: {items}")
    # Caught here rather than as a `git worktree add` failure per item, which is the same
    # mistake reported once per work item and buried in a git error.
    if not repo.exists():
        raise typer.BadParameter(f"no such repository: {repo}")

    specs = DEFAULT_AGENT_SPECS
    if agent_specs is not None:
        if not agent_specs.exists():
            raise typer.BadParameter(f"no such agent-specs file: {agent_specs}")
        # Merged over the defaults, not replacing them: the launch form staffs the roles
        # a human chose to change, and an unstaffed role must still have a runner.
        specs = {**DEFAULT_AGENT_SPECS, **json.loads(agent_specs.read_text(encoding="utf-8"))}
        for role, spec in specs.items():
            try:
                AgentSpec(**spec)  # fail here, not five minutes into a run
            except ValidationError as exc:
                raise typer.BadParameter(f"agent-specs[{role}] is unusable: {exc}") from None

    run_id = run_id_opt or f"r-{uuid.uuid4().hex[:8]}"
    state: dict[str, Any] = {
        "run_id": run_id,
        "start_at": "goal" if goal else "items",
        "goal": goal,
        "target_repo": str(repo.resolve()),
        "base_ref": base_ref,
        "runs_root": str((runs_root or Path.cwd() / "runs").resolve()),
        "agent_specs": specs,
        "prompt_overrides": {},
        "gates": _parse_gates(gates),
        "max_iterations": max_iterations,
        "max_parallel": max_parallel,
    }
    if items:
        state["items_file"] = str(items.resolve())

    with _pidfile(Path(state["runs_root"]), run_id):
        with _open_run_graph() as (graph, _store):
            result = graph.invoke(state, _cfg(run_id))
        _render_pass(run_id, result)


@app.command()
def runs() -> None:
    """List every run in the registry, newest first."""
    store = Store(_db_path())
    store.init_schema()
    rows = store.list_runs()
    if not rows:
        typer.echo("no runs yet — start one with: orchestra run --repo . --goal '...'")
        return
    for row in rows:
        typer.echo(
            f"{row['run_id']:<12} {row.get('status') or '-':<9} "
            f"{row.get('updated_at') or '':<26} {row.get('goal') or row.get('target_repo') or ''}"
        )


@app.command()
def show(run_id: Annotated[str, typer.Argument(help="The run to inspect.")]) -> None:
    """Show a run's work items, and what any paused item is waiting for."""
    with _open_run_graph() as (graph, store):
        run_row = store.get_run(run_id)
        values = dict(graph.get_state(_cfg(run_id)).values or {})

    if run_row is None and not values:
        typer.echo(f"unknown run {run_id} — try: orchestra runs", err=True)
        raise typer.Exit(1)

    if run_row:
        typer.echo(
            f"run {run_id}  status {run_row.get('status') or '-'}  "
            f"repo {run_row.get('target_repo') or '-'}  base {run_row.get('base_ref') or '-'}  "
            f"gates {','.join(run_row.get('gates') or []) or '-'}"
        )
        if run_row.get("goal"):
            typer.echo(f"  goal: {run_row['goal']}")
    else:
        typer.echo(f"run {run_id}")

    # The registry carries iteration counts; only the checkpointer knows what is pending.
    waiting = {
        row["item_id"]: row["interrupt"] for row in latest_results(values) if row.get("interrupt")
    }
    rows = store.list_items(run_id)
    if not rows:
        # No registry rows yet (or a run driven without one): the parent's own result rows
        # are the next best projection.
        rows = [{**row, "iteration": None, "description": None} for row in latest_results(values)]
    if not rows:
        typer.echo("  no work items")
        return

    typer.echo("")
    typer.echo(f"  {'item':<16} {'status':<14} {'phase':<15} {'iter':<5} branch")
    for row in rows:
        iteration = row.get("iteration")
        typer.echo(
            f"  {row['item_id']:<16} {row.get('status') or '-':<14} "
            f"{row.get('phase') or '-':<15} {'-' if iteration is None else iteration:<5} "
            f"{row.get('branch') or '-'}"
        )
        if row.get("title"):
            typer.echo(f"    {row['title']}")

    if waiting:
        typer.echo("")
        typer.echo("paused — waiting for a decision:")
        for item_id, payload in waiting.items():
            for line in _pause_lines(run_id, item_id, dict(payload)):
                typer.echo(line)


@app.command()
def resume(
    run_id: Annotated[str, typer.Argument(help="The run to advance.")],
    decision: Annotated[str, typer.Option("--decision", help=f"One of: {', '.join(DECISIONS)}.")],
    item: Annotated[
        str | None,
        typer.Option("--item", help="The paused work item. Omit only for the run's items gate."),
    ] = None,
    extra: Annotated[
        int, typer.Option("--extra", help="With --decision more: how many iterations to grant.")
    ] = 2,
) -> None:
    """Answer a gate: approve or abort an item, or grant `more` iterations to a spent loop."""
    if decision not in DECISIONS:
        raise typer.BadParameter(f"unknown decision {decision!r}; expected one of {DECISIONS}")

    with _open_run_graph() as (graph, _store):
        snapshot = graph.get_state(_cfg(run_id))
        if not snapshot.values:
            typer.echo(f"unknown run {run_id} — try: orchestra runs", err=True)
            raise typer.Exit(1)
        # Interrupts on the *parent* thread are its items gate. Everything else is a child,
        # which is resumed by a fresh parent pass carrying the decision.
        parent_paused = any(task.interrupts for task in snapshot.tasks or ())
        runs_root = Path(snapshot.values.get("runs_root") or Path.cwd() / "runs")

        with _pidfile(runs_root, run_id):
            if item is None:
                if not parent_paused:
                    typer.echo(
                        f"run {run_id} is not paused at its items gate — name the work item "
                        f"with --item; `orchestra show {run_id}` lists them",
                        err=True,
                    )
                    raise typer.Exit(1)
                result = graph.invoke(Command(resume={"decision": decision}), _cfg(run_id))
            else:
                if parent_paused:
                    typer.echo(
                        f"run {run_id} is paused at its own items gate; resume it without --item",
                        err=True,
                    )
                    raise typer.Exit(1)
                payload = {"decision": decision, "extra": extra}
                result = graph.invoke({"resume_decisions": {item: payload}}, _cfg(run_id))

            # Inside the context manager: `_render_pass` raises typer.Exit on a failed
            # item, and `finally` still clears the marker.
            _render_pass(run_id, result)


@app.command()
def serve(
    host: Annotated[str, typer.Option("--host")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port")] = 8321,
    runs_root: Annotated[
        Path | None,
        typer.Option("--runs-root", help="The runs directory to observe (default ./runs)."),
    ] = None,
) -> None:
    """Serve the web UI. Observes runs; closing it never kills one."""
    # Imported here so every other command keeps working if the server extras break.
    import uvicorn

    from orchestra.server import create_app

    root = (runs_root or Path.cwd() / "runs").resolve()
    root.mkdir(parents=True, exist_ok=True)
    typer.echo(f"orchestra UI on http://{host}:{port}  (runs root: {root})")
    uvicorn.run(create_app(runs_root=root, db_path=_db_path()), host=host, port=port)


if __name__ == "__main__":  # pragma: no cover
    app()
