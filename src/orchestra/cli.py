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

import fcntl
import json
import os
import shutil
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any

import typer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from pydantic import ValidationError

from orchestra import pipeline as pipe
from orchestra.config import ConfigError, load_config, pick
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
from orchestra.templates import TEMPLATES, template
from orchestra.workspace import Worktree, branch_name, purge_item, reset_worktree, worktree_path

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

CONFIG_OPTION = typer.Option(
    "--config",
    help="TOML config file. Default: ./orchestra.toml, then ~/.orchestra/config.toml.",
)


def _load_config(explicit: Path | None) -> dict:
    """Config is a convenience, but a *broken* config is not — surface it as a bad
    parameter rather than silently running with defaults the user did not choose."""
    try:
        return load_config(explicit=explicit)
    except ConfigError as exc:
        raise typer.BadParameter(str(exc)) from None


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


def _run_pid(runs_root: Path, run_id: str) -> int | None:
    """The pid recorded in `run.pid`, or None if there is no readable one."""
    try:
        return int((runs_root / run_id / "run.pid").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


@contextmanager
def _pidfile(runs_root: Path, run_id: str) -> Iterator[None]:
    """Claim exclusive right to drive this run, and mark it for the UI's liveness check.

    The lock is not a nicety. A plain pidfile let two `orchestra resume` processes drive one
    run at once, which was observed producing duplicate agent calls and *two* `implement`
    agents writing the same git worktree simultaneously.

    `flock` rather than a pid comparison because the kernel releases it when the holder dies,
    however it dies: a crashed run leaves a stale `run.pid` and an unlocked `run.lock`, so the
    next pass simply takes it. Nothing has to reap anything. `LOCK_NB` so a second pass fails
    loudly and immediately instead of hanging behind an agent that may run for an hour.

    `run.pid` stays best-effort and separate: the viewer probes the pid inside it, and it is
    the only way to name the holder in the message below, since flock exposes no owner.
    """
    run_dir = runs_root / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    pidfile = run_dir / "run.pid"
    handle = (run_dir / "run.lock").open("a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        holder = _run_pid(runs_root, run_id)
        who = f"pid {holder}" if holder else "another process"
        typer.echo(
            f"run {run_id} is already being driven by {who} — wait for it to finish, "
            f"or stop it, before starting another pass",
            err=True,
        )
        raise typer.Exit(1) from None

    pidfile.write_text(str(os.getpid()), encoding="utf-8")
    try:
        yield
    finally:
        pidfile.unlink(missing_ok=True)
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


@contextmanager
def _open_run_graph() -> Iterator[tuple[Any, Store, Any]]:
    """`SqliteSaver.from_conn_string` is a context manager — the graph is only usable inside it.

    The checkpointer comes back too because `rm` deletes threads, and the saver is not
    reachable from a compiled graph.
    """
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
            checkpointer,
        )


# ---------------------------------------------------------------------------
# parsing and rendering
# ---------------------------------------------------------------------------


def _load_pipeline(ref: str | None) -> list[dict] | None:
    """Resolve `--pipeline` to a validated stage list: a template name or a JSON file.

    A name is tried first because it is the common case and cheap to check; anything else
    is treated as a path. Both failure modes are `typer.BadParameter`, because a pipeline
    that cannot run must stop the command rather than surface as a broken first stage
    minutes later — the pipeline *is* the configuration now.
    """
    if ref is None:
        return None
    if ref in TEMPLATES:
        return template(ref)
    path = Path(ref).expanduser()
    if not path.exists():
        raise typer.BadParameter(
            f"--pipeline {ref!r} is neither a template name ({', '.join(sorted(TEMPLATES))}) "
            f"nor an existing file"
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise typer.BadParameter(f"could not read pipeline {path}: {exc}") from None
    # A file may hold the stage list directly, or the {name,title,stages} shape the UI
    # exports, because that is what "save this pipeline" produces.
    if isinstance(raw, dict):
        raw = raw.get("stages")
    try:
        return [stage.model_dump() for stage in pipe.validate(raw, check_prompts=True)]
    except pipe.PipelineError as exc:
        raise typer.BadParameter(f"{path}: {exc}") from None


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
    repo: Annotated[
        Path | None,
        typer.Option("--repo", help="Target repository to work in (or defaults.repo)."),
    ] = None,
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
        str | None, typer.Option("--base-ref", help="Ref each worktree branches from.")
    ] = None,
    max_iterations: Annotated[
        int | None,
        typer.Option("--max-iterations", help="Review rounds per loop before pausing."),
    ] = None,
    max_parallel: Annotated[
        int | None,
        typer.Option("--max-parallel", help="Accepted, not yet honoured: items are serial."),
    ] = None,
    gates: Annotated[
        str | None,
        typer.Option(
            "--gates",
            help="Comma-separated human gates: items, investigation, final. Empty for none.",
        ),
    ] = None,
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
    prompt_overrides: Annotated[
        Path | None,
        typer.Option(
            "--prompt-overrides",
            help='JSON file: {role: "extra prompt text"}, appended to that role\'s system prompt.',
        ),
    ] = None,
    pipeline_ref: Annotated[
        str | None,
        typer.Option(
            "--pipeline",
            help=(
                "The ordered stages to drive every item through: a template name, or a "
                "path to a JSON file of stages. See `orchestra pipelines`."
            ),
        ),
    ] = None,
    config_file: Annotated[Path | None, CONFIG_OPTION] = None,
) -> None:
    """Start a run from a goal or a list of work items."""
    config = _load_config(config_file)
    base_ref = pick(config, "defaults", "base_ref", base_ref, "main")
    max_iterations = pick(
        config, "defaults", "max_iterations", max_iterations, DEFAULT_MAX_ITERATIONS
    )
    max_parallel = pick(config, "defaults", "max_parallel", max_parallel, DEFAULT_MAX_PARALLEL)
    # `--gates ""` is meaningful (no gates at all), so the flag is parsed before `pick`
    # sees it: an empty *list* is a real answer, an absent flag is not.
    parsed_gates = None if gates is None else _parse_gates(gates)
    parsed_gates = pick(config, "defaults", "gates", parsed_gates, list(DEFAULT_GATES))
    runs_root = pick(config, "defaults", "runs_root", runs_root, None)
    repo = pick(config, "defaults", "repo", repo, None)
    if repo is None:
        raise typer.BadParameter("provide --repo, or set defaults.repo in a config file")
    repo = Path(repo)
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

    # Layered, each winning over the last: built-in defaults, the config file, the flag.
    specs = {**DEFAULT_AGENT_SPECS, **(config.get("agent_specs") or {})}
    if agent_specs is not None:
        if not agent_specs.exists():
            raise typer.BadParameter(f"no such agent-specs file: {agent_specs}")
        # Merged over the defaults, not replacing them: the launch form staffs the roles
        # a human chose to change, and an unstaffed role must still have a runner.
        specs = {**specs, **json.loads(agent_specs.read_text(encoding="utf-8"))}
        for role, spec in specs.items():
            try:
                AgentSpec(**spec)  # fail here, not five minutes into a run
            except ValidationError as exc:
                raise typer.BadParameter(f"agent-specs[{role}] is unusable: {exc}") from None

    overrides: dict[str, str] = dict(config.get("prompt_overrides") or {})
    if prompt_overrides is not None:
        if not prompt_overrides.exists():
            raise typer.BadParameter(f"no such prompt-overrides file: {prompt_overrides}")
        raw = json.loads(prompt_overrides.read_text(encoding="utf-8"))
        # The loader concatenates this straight into the system prompt, so a nested object
        # would reach an agent as a Python repr rather than fail. Check the shape here.
        if not isinstance(raw, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in raw.items()
        ):
            raise typer.BadParameter(
                f"prompt-overrides must be a flat JSON object of role -> text: {prompt_overrides}"
            )
        overrides = {**overrides, **raw}

    # The flag wins over the config file, which wins over "build the default from
    # agent_specs" — the same layering every other setting here follows.
    stages = _load_pipeline(pick(config, "defaults", "pipeline", pipeline_ref, None))
    if stages is None and config.get("pipeline"):
        try:
            stages = [s.model_dump() for s in pipe.validate(config["pipeline"])]
        except pipe.PipelineError as exc:
            raise typer.BadParameter(f"config pipeline: {exc}") from None

    run_id = run_id_opt or f"r-{uuid.uuid4().hex[:8]}"
    state: dict[str, Any] = {
        "run_id": run_id,
        "start_at": "goal" if goal else "items",
        "goal": goal,
        "target_repo": str(repo.resolve()),
        "base_ref": base_ref,
        "runs_root": str((Path(runs_root) if runs_root else Path.cwd() / "runs").resolve()),
        "agent_specs": specs,
        "prompt_overrides": overrides,
        "pipeline": stages,
        "gates": list(parsed_gates),
        "max_iterations": max_iterations,
        "max_parallel": max_parallel,
    }
    if items:
        state["items_file"] = str(items.resolve())

    with _pidfile(Path(state["runs_root"]), run_id):
        with _open_run_graph() as (graph, _store, _cp):
            result = graph.invoke(state, _cfg(run_id))
        _render_pass(run_id, result)


@app.command()
def pipelines(
    name: Annotated[
        str | None,
        typer.Argument(help="Print this template's stages as JSON, ready to edit and pass back."),
    ] = None,
) -> None:
    """List the pipeline templates, or print one as JSON to edit.

    `orchestra pipelines tdd > my.json`, edit it, `orchestra run --pipeline my.json`. That
    round trip is the whole point: a template is a starting position, not a menu item.
    """
    if name is not None:
        try:
            typer.echo(json.dumps(template(name), indent=2))
        except pipe.PipelineError as exc:
            raise typer.BadParameter(str(exc)) from None
        return

    for key, entry in TEMPLATES.items():
        stages = pipe.parse(entry["stages"])
        typer.echo(f"{key}  —  {entry['title']}")
        typer.echo(f"  {entry['description']}")
        typer.echo(f"  {pipe.summary(stages)}")
        for stage in stages:
            bits = [f"    {stage.id:<20} {stage.role:<22} {stage.agent.vendor}"]
            if stage.reviews:
                bits.append(f"reviews {stage.reviews}")
            if stage.gate:
                bits.append(f"gate:{stage.gate}")
            if stage.writes:
                bits.append("writes")
            typer.echo("  ".join(bits))
            if stage.instruction:
                typer.echo(f"      ask: {stage.instruction[:96]}")
        typer.echo("")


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
    with _open_run_graph() as (graph, store, _cp):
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

    # What this run is actually doing. `agent_specs` alone stopped describing that once the
    # order and the per-stage instructions became yours to set, and an item's own pipeline
    # may differ from the run's — so it is read off the item rows, which carry the resolved
    # list, and falls back to the run's own.
    stages = next(
        (row["pipeline"] for row in store.list_items(run_id) if row.get("pipeline")),
        run_row.get("pipeline") if run_row else None,
    )
    if stages:
        typer.echo(f"  pipeline: {pipe.summary(pipe.parse(stages))}")
        for stage in pipe.parse(stages):
            if stage.instruction:
                typer.echo(f"    {stage.id}: {stage.instruction.splitlines()[0][:88]}")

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

    with _open_run_graph() as (graph, _store, _cp):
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


# ---------------------------------------------------------------------------
# cleanup: reset the code, or delete the run
# ---------------------------------------------------------------------------

RUNS_ROOT_OPTION = typer.Option(
    "--runs-root", help="Where worktrees and artifacts live (default: the run's own, else ./runs)."
)
YES_OPTION = typer.Option("--yes", help="Skip the confirmation prompt.")


def _resolve_runs_root(explicit: Path | None, values: dict) -> Path:
    """An explicit flag wins; otherwise the run's own recorded root, otherwise ./runs.

    The registry has no `runs_root` column, so the run's own answer comes from graph state —
    which is exactly the thing that is missing when a run's checkpoint is already gone. That
    is why `--runs-root` exists: it is the escape hatch for cleaning up partial state.
    """
    if explicit is not None:
        return explicit.resolve()
    stored = values.get("runs_root")
    return Path(stored).resolve() if stored else (Path.cwd() / "runs").resolve()


def _run_dir(runs_root: Path, run_id: str) -> Path:
    """The run's directory, refusing any `run_id` that escapes `runs_root`.

    `run_id` comes off the command line and lands in `shutil.rmtree`. `../..` must be a
    parse error, never a deletion.
    """
    root = runs_root.resolve()
    target = (root / run_id).resolve()
    if target == root or root not in target.parents:
        raise typer.BadParameter(f"run id {run_id!r} does not name a run under {root}")
    return target


def _item_ids(store: Store, runs_root: Path, run_id: str) -> list[str]:
    """Every item of a run, from the registry *and* from disk.

    Cleanup runs over whatever state is left, and the two disagree in both directions: a run
    killed before its first upsert has directories and no rows, and a hand-deleted directory
    leaves a row with nothing under it. Missing either would strand a worktree or a branch.
    """
    ids = [row["item_id"] for row in store.list_items(run_id)]
    seen = set(ids)
    run_dir = runs_root / run_id
    if run_dir.is_dir():
        for child in sorted(run_dir.iterdir()):
            if child.is_dir() and child.name not in seen:
                ids.append(child.name)
                seen.add(child.name)
    return ids


def _refuse_if_alive(runs_root: Path, run_id: str) -> int | None:
    """The pid driving this run, if any. Cleanup under a live agent is data loss."""
    pid = _run_pid(runs_root, run_id)
    return pid if pid is not None and pid_alive(pid) else None


def _confirm(yes: bool) -> None:
    if not yes:
        typer.confirm("proceed?", abort=True)


def _delete_threads(checkpointer: Any, run_id: str, item_ids: list[str]) -> list[str]:
    """Drop the parent thread and one child thread per item.

    Guarded on `hasattr`: `delete_thread` is a relatively recent addition to the savers, and
    losing the history of an already-deleted run is a wart, not a reason to abort a delete
    that has already removed the worktrees.
    """
    if not hasattr(checkpointer, "delete_thread"):
        return [f"  checkpointer has no delete_thread — history for {run_id} left behind"]
    lines = []
    dropped = 0
    for thread in (run_id, *(f"{run_id}::{item_id}" for item_id in item_ids)):
        try:
            checkpointer.delete_thread(thread)
        except Exception as exc:  # noqa: BLE001 - report and carry on; the run is going anyway
            lines.append(f"  thread {thread}: not dropped ({exc})")
        else:
            dropped += 1
    return [f"  dropped {dropped} checkpointer thread(s)", *lines]


@app.command()
def reset(
    run_id: Annotated[str, typer.Argument(help="The run whose worktrees to reset.")],
    item: Annotated[str | None, typer.Option("--item", help="Reset only this work item.")] = None,
    yes: Annotated[bool, YES_OPTION] = False,
    runs_root: Annotated[Path | None, RUNS_ROOT_OPTION] = None,
) -> None:
    """Throw away what the agents did to the code, keeping the run, artifacts and history.

    This is not `rm`: the branches, the run directory, the registry rows and the checkpoints
    all survive, so the run stays resumable and its investigation is still readable. Only the
    working trees go back to `base_ref`.
    """
    with _open_run_graph() as (graph, store, _cp):
        row = store.get_run(run_id) or {}
        values = dict(graph.get_state(_cfg(run_id)).values or {})
        if not row and not values:
            typer.echo(f"unknown run {run_id} — try: orchestra runs", err=True)
            raise typer.Exit(1)

        root = _resolve_runs_root(runs_root, values)
        _run_dir(root, run_id)  # reject a run id that escapes the runs root
        base_ref = row.get("base_ref") or values.get("base_ref")
        if not base_ref:
            typer.echo(f"run {run_id} has no base ref on record — nothing to reset to", err=True)
            raise typer.Exit(1)

        holder = _refuse_if_alive(root, run_id)
        if holder is not None:
            # Resetting a worktree an agent is writing loses that agent's work *and* leaves
            # the run's state describing a tree that no longer matches.
            typer.echo(
                f"run {run_id} is being driven by pid {holder} — stop it before resetting, "
                f"or you will pull the worktree out from under a running agent",
                err=True,
            )
            raise typer.Exit(1)

        item_ids = [item] if item else _item_ids(store, root, run_id)

    targets = [
        (item_id, worktree_path(root, run_id, item_id))
        for item_id in item_ids
        if (worktree_path(root, run_id, item_id) / ".git").exists()
    ]
    if not targets:
        typer.echo(f"run {run_id}: nothing to reset — no worktree on disk")
        return

    typer.echo(f"reset {len(targets)} worktree(s) of run {run_id} to {base_ref}:")
    for item_id, path in targets:
        typer.echo(f"  {item_id}  {path}")
    typer.echo("this discards every change the agents made; ignored files are kept")
    _confirm(yes)

    for item_id, path in targets:
        reset_worktree(Worktree(path=path, branch=branch_name(run_id, item_id)), base_ref)
        typer.echo(f"  {item_id}: reset to {base_ref}")


def _purge_run(
    graph: Any,
    store: Store,
    checkpointer: Any,
    run_id: str,
    runs_root: Path | None,
    *,
    keep_branch: bool,
) -> list[str]:
    """Delete one run's worktrees, branches, directory, registry rows and threads, in that
    order. Worktrees first: `git worktree remove` needs the directory it is about to delete."""
    values = dict(graph.get_state(_cfg(run_id)).values or {})
    row = store.get_run(run_id) or {}
    root = _resolve_runs_root(runs_root, values)
    run_dir = _run_dir(root, run_id)
    item_ids = _item_ids(store, root, run_id)
    lines = [f"{run_id}:"]

    target_repo = row.get("target_repo") or values.get("target_repo")
    if target_repo:
        for item_id in item_ids:
            for did in purge_item(
                root, run_id, item_id, Path(target_repo), keep_branch=keep_branch
            ):
                lines.append(f"  {item_id}: {did}")
    elif item_ids:
        lines.append("  no target repo on record — worktrees and branches left in place")

    if run_dir.is_dir():
        shutil.rmtree(run_dir)
        lines.append(f"  removed {run_dir}")
    else:
        lines.append(f"  no run directory at {run_dir}")

    lines.append(f"  removed the run row and {store.delete_run(run_id)} item row(s)")
    lines.extend(_delete_threads(checkpointer, run_id, item_ids))
    return lines


@app.command(name="rm")
def rm(
    run_id: Annotated[str | None, typer.Argument(help="The run to delete.")] = None,
    all_runs: Annotated[bool, typer.Option("--all", help="Delete every run.")] = False,
    yes: Annotated[bool, YES_OPTION] = False,
    keep_branch: Annotated[
        bool, typer.Option("--keep-branch", help="Delete the worktree but keep its branch.")
    ] = False,
    runs_root: Annotated[Path | None, RUNS_ROOT_OPTION] = None,
) -> None:
    """Delete a run completely: worktrees, branches, artifacts, registry rows and history."""
    if all_runs and run_id:
        raise typer.BadParameter("name a run or pass --all, not both")
    if not all_runs and not run_id:
        raise typer.BadParameter("name a run to delete, or pass --all to delete every run")

    with _open_run_graph() as (graph, store, checkpointer):
        if all_runs:
            root = _resolve_runs_root(runs_root, {})
            targets = [row["run_id"] for row in store.list_runs()]
            seen = set(targets)
            # Directories with no registry row are exactly the runs `orchestra runs` cannot
            # show, so `--all` is the only command that will ever clean them up.
            if root.is_dir():
                targets.extend(
                    child.name
                    for child in sorted(root.iterdir())
                    if child.is_dir() and child.name not in seen
                )
        else:
            targets = [run_id]  # type: ignore[list-item]

        if not targets:
            typer.echo("no runs to delete")
            return

        # All-or-nothing, and checked before anything is offered for confirmation: a partial
        # `--all` leaves a set of runs no one can name.
        alive = []
        for target in targets:
            values = dict(graph.get_state(_cfg(target)).values or {})
            root = _resolve_runs_root(runs_root, values)
            _run_dir(root, target)  # reject a run id that escapes the runs root
            holder = _refuse_if_alive(root, target)
            if holder is not None:
                alive.append((target, holder))
        if alive:
            for target, holder in alive:
                typer.echo(f"run {target} is being driven by pid {holder}", err=True)
            typer.echo("stop it before deleting; nothing was removed", err=True)
            raise typer.Exit(1)

        typer.echo(f"delete {len(targets)} run(s), permanently:")
        for target in targets:
            typer.echo(f"  {target}")
        typer.echo(
            "this removes the worktrees, the artifacts, the registry rows and the history"
            + (" (branches are kept)" if keep_branch else " (and the branches)")
        )
        _confirm(yes)

        for target in targets:
            for line in _purge_run(
                graph, store, checkpointer, target, runs_root, keep_branch=keep_branch
            ):
                typer.echo(line)


@app.command()
def serve(
    host: Annotated[str | None, typer.Option("--host")] = None,
    port: Annotated[int | None, typer.Option("--port")] = None,
    runs_root: Annotated[
        Path | None,
        typer.Option("--runs-root", help="The runs directory to observe (default ./runs)."),
    ] = None,
    config_file: Annotated[Path | None, CONFIG_OPTION] = None,
) -> None:
    """Serve the web UI. Observes runs; closing it never kills one."""
    config = _load_config(config_file)
    host = pick(config, "server", "host", host, "127.0.0.1")
    port = pick(config, "server", "port", port, 8321)
    runs_root = pick(config, "server", "runs_root", runs_root, None)
    # Imported here so every other command keeps working if the server extras break.
    import uvicorn

    from orchestra.server import create_app

    root = (Path(runs_root) if runs_root else Path.cwd() / "runs").resolve()
    root.mkdir(parents=True, exist_ok=True)
    typer.echo(f"orchestra UI on http://{host}:{port}  (runs root: {root})")
    uvicorn.run(create_app(runs_root=root, db_path=_db_path()), host=host, port=port)


if __name__ == "__main__":  # pragma: no cover
    app()
