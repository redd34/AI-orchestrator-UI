"""The web UI's backend: an observer and process-spawner, never a state owner.

It renders what the runs report — registry rows, log/prompt/meta files, checkpointer
interrupts — and mutates nothing directly: every action spawns the same detached
`orchestra …` commands a human would type. Closing the server kills nothing.

The UI's governing rule (TUI spec §7) applies to this module too: the pipeline shape is
never hardcoded. Invocations are whatever `(role, iteration)` tuples exist in `logs/`.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import signal
import sqlite3
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, get_args

import anyio
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from langgraph.checkpoint.sqlite import SqliteSaver
from pydantic import BaseModel, field_validator, model_validator

from orchestra import pipeline as pipe
from orchestra.cli import DECISIONS, pid_alive
from orchestra.graph import build_run_graph, latest_results
from orchestra.schemas import BUILTIN_ROLES, AgentSpec, Effort, Sandbox, Vendor
from orchestra.store import DEFAULT_DB, Store
from orchestra.templates import catalogue

_META_NAME = re.compile(r"^(?P<role>.+)\.v(?P<iteration>\d+)\.meta\.json$")

# How often a tail re-reads a growing file. Polling is correct at this scale
# (TUI spec §6): one reader, one local file, half a second of latency.
_POLL_S = 0.5
# An idle SSE stream still has to say something occasionally or intermediaries
# will close it. A comment line is a no-op to EventSource.
_KEEPALIVE_EVERY = 30

# Test seam, like cli.RUNNER_FACTORY: tests inject a recorder; None = real detached spawn.
SPAWN: Callable[[list[str]], int] | None = None

# Parsed meta files, keyed by (path, mtime_ns, size). Bounded because a long-lived
# server accumulates one entry per rewrite of every meta file it has ever seen.
_META_CACHE: dict[tuple[str, int, int], dict] = {}
_META_CACHE_MAX = 4096


def _spawn_detached(argv: list[str], log_to: Path) -> int:
    """Fire-and-forget: the child owns its own session, so the server dying never kills
    a run. Its stdout lands in a launch log for post-mortems."""
    if SPAWN is not None:
        return SPAWN(argv)
    log_to.parent.mkdir(parents=True, exist_ok=True)
    with log_to.open("ab") as sink:
        proc = subprocess.Popen(
            argv,
            stdout=sink,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    return proc.pid


def _terminate(pid: int) -> None:
    """SIGTERM an agent — its whole tree when that is provably safe.

    Runners spawn agents with `start_new_session`, so an agent is its own group leader
    and its group is exactly its own tree: signalling the group is what stops the
    helpers it spawned (MCP servers, language servers), which otherwise keep its stdout
    open and leave the runner unable to finish the call.

    The `pgid == pid` guard is not a formality. If the pid is *not* a group leader its
    group is whatever group its parent was in — for anything this server did not spawn
    that is the server's own group, and `killpg` would take down the UI and every run
    with it.
    """
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        if os.getpgid(pid) == pid:
            os.killpg(pid, signal.SIGTERM)
            return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGTERM)


class LaunchRequest(BaseModel):
    repo: str
    goal: str | None = None
    items: list[dict] | None = None
    base_ref: str = "main"
    gates: list[str] | None = None
    max_iterations: int = 3
    agent_specs: dict[str, dict] | None = None
    # The run's pipeline. Absent means "build the default from agent_specs", so the older
    # staffing-only form still launches a run.
    pipeline: list[dict] | None = None

    @model_validator(mode="after")
    def _goal_xor_items(self) -> LaunchRequest:
        if bool(self.goal) == bool(self.items):
            raise ValueError("provide exactly one of goal or items")
        return self

    @field_validator("agent_specs")
    @classmethod
    def _specs_are_usable(cls, value: dict[str, dict] | None) -> dict[str, dict] | None:
        # Reject a bad staffing choice at the form, not five minutes into a run.
        for role, spec in (value or {}).items():
            try:
                AgentSpec(**spec)
            except Exception as exc:
                raise ValueError(f"agent_specs[{role}]: {exc}") from None
        return value

    @field_validator("pipeline")
    @classmethod
    def _pipeline_runs(cls, value: list[dict] | None) -> list[dict] | None:
        """Every rule `pipeline.validate` knows, enforced at the form.

        `check_prompts` is on here and nowhere else in the request path: the server is the
        one caller that knows the prompt search path the spawned run will inherit, and a
        stage naming a role with no prompt file is a 422 on the form rather than a failed
        item four stages in.
        """
        if value is None:
            return None
        try:
            return [stage.model_dump() for stage in pipe.validate(value, check_prompts=True)]
        except pipe.PipelineError as exc:
            raise ValueError(str(exc)) from None

    @field_validator("items")
    @classmethod
    def _item_pipelines_run(cls, value: list[dict] | None) -> list[dict] | None:
        """A per-item pipeline is checked too — it is the same mistake, one level down."""
        for item in value or []:
            custom = item.get("pipeline") if isinstance(item, dict) else None
            if not custom:
                continue
            try:
                item["pipeline"] = [s.model_dump() for s in pipe.validate(custom)]
            except pipe.PipelineError as exc:
                raise ValueError(
                    f"items[{item.get('item_id') or item.get('title')}]: {exc}"
                ) from None
        return value


class ResumeRequest(BaseModel):
    item: str | None = None
    decision: str
    extra: int = 2

    @field_validator("decision")
    @classmethod
    def _known_decision(cls, value: str) -> str:
        # The same list the CLI enforces: an unknown decision is normalised by the graph
        # into "carry on", which at a gate means silently approving something.
        if value not in DECISIONS:
            raise ValueError(f"unknown decision {value!r}; expected one of {DECISIONS}")
        return value


class ResetRequest(BaseModel):
    item: str | None = None


def _read_meta(meta_file: Path) -> dict | None:
    """Parse a meta file, memoised on (path, mtime, size).

    The browser polls every two seconds and a finished invocation's meta never changes
    again, so re-parsing every file on every poll is almost pure waste — the identity
    triple is what makes skipping it safe rather than merely fast.
    """
    try:
        stat = meta_file.stat()
    except OSError:
        return None
    key = (str(meta_file), stat.st_mtime_ns, stat.st_size)
    cached = _META_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        # meta.json is rewritten on exit; a torn read is a transient, and the next poll
        # two seconds later gets it. Dropping the row beats a 500 — and never caching a
        # failure means the retry actually happens.
        return None
    if not isinstance(meta, dict):
        return None
    if len(_META_CACHE) >= _META_CACHE_MAX:
        # Keys are versioned by mtime, so entries are never reused after a rewrite.
        # Dropping the lot is cheaper than tracking recency for a pure read cache.
        _META_CACHE.clear()
    _META_CACHE[key] = meta
    return meta


def _invocations(item_dir: Path) -> list[dict]:
    """Every agent invocation an item has made, discovered from its meta files.

    Discovery, not enumeration: a run with three stages or one renders identically,
    because this never consults a role list.
    """
    logs = item_dir / "logs"
    if not logs.is_dir():
        return []
    out: list[dict] = []
    for meta_file in sorted(logs.iterdir()):
        match = _META_NAME.match(meta_file.name)
        if not match:
            continue
        meta = _read_meta(meta_file)
        if meta is None:
            continue
        stem = meta_file.name.removesuffix(".meta.json")
        running = meta.get("exit_code") is None and pid_alive(int(meta.get("pid") or 0))
        out.append(
            {
                **meta,
                "role": meta.get("role") or match["role"],
                # The log stem is the stage id, so the filename is the fallback for an
                # invocation logged before stages had names of their own.
                "stage": meta.get("stage") or match["role"],
                "iteration": int(meta.get("iteration") or match["iteration"]),
                "running": running,
                "log": str(logs / f"{stem}.log"),
                "prompt": str(logs / f"{stem}.prompt.md"),
            }
        )
    out.sort(key=lambda inv: (inv.get("started_at") or "", inv["iteration"]))
    return out


def create_app(runs_root: Path, db_path: Path | None = None) -> FastAPI:
    runs_root = Path(runs_root).resolve()
    db = Path(db_path or os.environ.get("ORCHESTRA_DB") or DEFAULT_DB)
    app = FastAPI(title="agent-orchestra")
    static_dir = Path(__file__).parent / "static"

    _graph_cache: dict[str, Any] = {}
    _graph_lock = threading.Lock()

    def _store() -> Store:
        store = Store(db)
        store.init_schema()
        return store

    def _safe(raw: str | Path) -> Path:
        """Resolve a client-supplied path and refuse anything outside runs_root."""
        target = Path(raw).resolve()
        if not target.is_relative_to(runs_root):
            raise HTTPException(status_code=400, detail="path outside runs root")
        return target

    def _run_alive(run_id: str) -> bool:
        pidfile = runs_root / run_id / "run.pid"
        try:
            return pid_alive(int(pidfile.read_text().strip()))
        except (OSError, ValueError):
            return False

    def _running_now(run_id: str) -> list[dict]:
        """The live invocations of one run, for the cross-run "what is running" view.

        Parallelism in this product is across runs, so the sidebar is the only place the
        concurrency model is visible at all.
        """
        run_dir = runs_root / run_id
        if not run_dir.is_dir():
            return []
        out: list[dict] = []
        for item_dir in sorted(run_dir.iterdir()):
            if not item_dir.is_dir():
                continue
            out += [
                {
                    "item_id": item_dir.name,
                    "stage": inv["stage"],
                    "role": inv["role"],
                    "vendor": inv.get("vendor"),
                    "iteration": inv["iteration"],
                    "started_at": inv.get("started_at"),
                }
                for inv in _invocations(item_dir)
                if inv["running"]
            ]
        return out

    def _pending_graph() -> Any | None:
        """The compiled run graph, built once and kept for the server's lifetime.

        Compiling costs ~17ms of a ~22ms request and the browser polls this every two
        seconds per open tab. The graph is stateless apart from the checkpointer, and
        `SqliteSaver` routes every statement through an internal lock over a connection
        opened with `check_same_thread=False`, so one instance can back every request.

        Returns None while the checkpointer does not exist yet — that is a state the run
        leaves, not a permanent one, so it is deliberately never cached.
        """
        checkpoint_db = db.parent / "checkpoints.db"
        try:
            stat = checkpoint_db.stat()
        except OSError:
            return None
        # Held open across requests, so the identity that matters is the inode, not the
        # path: a db deleted and recreated underneath us would otherwise be served from
        # a connection to the dead file forever.
        inode = (stat.st_dev, stat.st_ino)
        with _graph_lock:
            if _graph_cache.get("inode") != inode:
                conn = sqlite3.connect(str(checkpoint_db), check_same_thread=False)
                with contextlib.suppress(Exception):
                    if old := _graph_cache.get("conn"):
                        old.close()
                _graph_cache["conn"] = conn
                _graph_cache["inode"] = inode
                _graph_cache["graph"] = build_run_graph(checkpointer=SqliteSaver(conn))
            return _graph_cache["graph"]

    def _finished(log_path: Path) -> bool:
        """Whether a tail of `log_path` can stop.

        A per-invocation log ends when its meta records an exit code. A log with no meta
        beside it — the run's `launch.log` — ends when nothing is driving the run.
        """
        meta_file = Path(str(log_path).removesuffix(".log") + ".meta.json")
        if meta_file.exists():
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return False
            return meta.get("exit_code") is not None
        try:
            run_id = log_path.relative_to(runs_root).parts[0]
        except (ValueError, IndexError):
            return True
        return not _run_alive(run_id)

    # ---- read API ------------------------------------------------------

    @app.get("/api/vocabulary")
    def vocabulary() -> dict:
        """Every choice the pipeline builder can offer, straight from the schemas.

        The page holds no vendor list, no effort ladder and no role list of its own. Those
        are `Literal`s in `schemas.py`, and a UI keeping a second copy of them is a UI
        that goes stale the moment a vendor is added — the exact failure the old launch
        form had, with its four hardcoded roles.
        """
        return {
            # "stub" is a test runner and has no business in a launch form.
            "vendors": [v for v in get_args(Vendor) if v != "stub"],
            "efforts": list(get_args(Effort)),
            "sandboxes": list(get_args(Sandbox)),
            "roles": list(BUILTIN_ROLES),
            "gates": ["items", "investigation", "final"],
            "templates": catalogue(),
            "default_pipeline": pipe.default_pipeline(),
        }

    @app.post("/api/pipeline/validate")
    def validate_pipeline(stages: list[dict]) -> dict:
        """Check a pipeline without launching anything.

        The builder calls this as you edit, so "this reviewer points at a stage that runs
        after it" arrives while you are looking at the stage, not as a 422 on submit.
        """
        try:
            parsed = pipe.validate(stages, check_prompts=True)
        except pipe.PipelineError as exc:
            return {"ok": False, "error": str(exc)}
        return {
            "ok": True,
            "summary": pipe.summary(parsed),
            "stages": [stage.model_dump() for stage in parsed],
        }

    @app.get("/api/runs")
    def list_runs() -> list[dict]:
        rows = _store().list_runs()
        for row in rows:
            row["alive"] = _run_alive(row["run_id"])
            row["running"] = _running_now(row["run_id"])
        # A run that was launched a second ago has a directory but no registry row yet:
        # the driving process writes that row. Showing it as "starting" is the
        # difference between the UI reacting to the launch button and looking broken.
        known = {row["run_id"] for row in rows}
        if runs_root.is_dir():
            extra = [
                {
                    "run_id": d.name,
                    "status": "starting",
                    "alive": _run_alive(d.name),
                    "running": _running_now(d.name),
                    "goal": None,
                    "target_repo": None,
                }
                for d in runs_root.iterdir()
                if d.is_dir() and d.name not in known
            ]
            rows = sorted(extra, key=lambda r: r["run_id"]) + rows
        return rows

    @app.get("/api/runs/{run_id}")
    def run_detail(run_id: str, request: Request, response: Response) -> Any:
        run_dir = _safe(runs_root / run_id)
        store = _store()
        run = store.get_run(run_id)
        if run is None:
            if not run_dir.is_dir():
                raise HTTPException(status_code=404, detail=f"unknown run {run_id}")
            run = {"run_id": run_id, "status": "starting"}
        alive = _run_alive(run_id)
        items = store.list_items(run_id)

        # ~20KB re-sent 30x/minute per open tab, almost always byte-identical.
        #
        # The tag covers exactly what the payload contains — the two registry rows'
        # updated_at, the meta files, and liveness — and deliberately not the logs. A
        # max-mtime walk of the whole run directory would be busted by every append to
        # a growing log, i.e. constantly, and precisely while someone is watching; log
        # bytes reach the browser over /api/tail, never through this payload. Liveness
        # is in the tag because a driving process can die without touching any file.
        newest = 0
        for meta_file in run_dir.glob("*/logs/*.meta.json"):
            with contextlib.suppress(OSError):
                newest = max(newest, meta_file.stat().st_mtime_ns)
        stamps = [str(run.get("updated_at")), str(alive), str(newest)]
        stamps += [str(item.get("updated_at")) for item in items]
        etag = f'"{hashlib.sha256(chr(0).join(stamps).encode()).hexdigest()[:32]}"'
        response.headers["ETag"] = etag
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag})

        run["alive"] = alive
        for item in items:
            item["invocations"] = _invocations(run_dir / item["item_id"])
        return {"run": run, "items": items, "launch_log": str(run_dir / "launch.log")}

    @app.get("/api/runs/{run_id}/pending")
    def pending(run_id: str) -> dict:
        """What each paused item is waiting on, from the checkpointer — the registry
        cannot answer this (it is a projection; the checkpointer is the truth).

        `item_id: null` is the run's own items gate, which lives on the parent thread
        and never appears in `results`.
        """
        graph = _pending_graph()
        if graph is None:
            return {"pending": []}
        snapshot = graph.get_state({"configurable": {"thread_id": run_id}})
        values = dict(snapshot.values or {})
        parent = [
            {"item_id": None, "interrupt": dict(i.value or {})}
            for task in snapshot.tasks or ()
            for i in task.interrupts or ()
        ]
        rows = [
            {"item_id": row["item_id"], "interrupt": row["interrupt"]}
            for row in latest_results(values)
            if row.get("interrupt")
        ]
        return {"pending": parent + rows}

    @app.get("/api/file", response_class=PlainTextResponse)
    def read_file(path: str) -> str:
        target = _safe(path)
        if not target.is_file():
            raise HTTPException(status_code=404, detail="no such file")
        return target.read_text(encoding="utf-8", errors="replace")

    @app.get("/api/tail")
    def tail(path: str) -> StreamingResponse:
        target = _safe(path)

        def _read_since(offset: int) -> tuple[str, int]:
            if not target.exists():
                return "", offset
            with target.open("r", encoding="utf-8", errors="replace") as fh:
                fh.seek(offset)
                return fh.read(), fh.tell()

        async def _gen():
            offset = 0
            idle = 0
            while True:
                # Blocking file I/O off the event loop: every open tail otherwise stalls
                # every other request twice a second.
                chunk, offset = await anyio.to_thread.run_sync(_read_since, offset)
                if chunk:
                    idle = 0
                    yield f"data: {json.dumps({'chunk': chunk})}\n\n"
                    continue  # drain fast while there is content
                if await anyio.to_thread.run_sync(_finished, target):
                    yield "event: eof\ndata: {}\n\n"
                    return
                idle += 1
                if idle % _KEEPALIVE_EVERY == 0:
                    yield ": keepalive\n\n"
                await anyio.sleep(_POLL_S)

        return StreamingResponse(_gen(), media_type="text/event-stream")

    # ---- actions -------------------------------------------------------

    @app.post("/api/runs")
    def launch(request: LaunchRequest) -> dict:
        run_id = f"r-{os.urandom(4).hex()}"
        run_dir = runs_root / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        argv = [
            "orchestra",
            "run",
            "--repo",
            request.repo,
            "--run-id",
            run_id,
            "--runs-root",
            str(runs_root),
            "--base-ref",
            request.base_ref,
            "--max-iterations",
            str(request.max_iterations),
        ]
        if request.gates is not None:
            argv += ["--gates", ",".join(request.gates)]
        if request.goal:
            argv += ["--goal", request.goal]
        else:
            items_file = run_dir / "items.json"
            items_file.write_text(json.dumps(request.items, indent=2), encoding="utf-8")
            argv += ["--items", str(items_file)]
        if request.agent_specs is not None:
            specs_file = run_dir / "agent_specs.json"
            specs_file.write_text(json.dumps(request.agent_specs, indent=2), encoding="utf-8")
            argv += ["--agent-specs", str(specs_file)]
        if request.pipeline is not None:
            # Written into the run directory rather than passed inline: it is the record of
            # what this run was configured to do, and it survives for post-mortems next to
            # the artifacts it produced.
            pipeline_file = run_dir / "pipeline.json"
            pipeline_file.write_text(json.dumps(request.pipeline, indent=2), encoding="utf-8")
            argv += ["--pipeline", str(pipeline_file)]
        _spawn_detached(argv, run_dir / "launch.log")
        return {"run_id": run_id}

    @app.post("/api/runs/{run_id}/resume")
    def resume_run(run_id: str, request: ResumeRequest) -> dict:
        run_dir = _safe(runs_root / run_id)
        # Two concurrent passes duplicate agent calls and put two implementers in the
        # same git worktree. /pending reads the parent thread's `results`, which only
        # commit when a pass *ends*, so a stale row with live buttons stays on screen
        # for the entire duration of one — this is what stops the second click.
        if _run_alive(run_id):
            raise HTTPException(status_code=409, detail="a pass is already running for this run")
        argv = ["orchestra", "resume", run_id, "--decision", request.decision]
        if request.item:
            argv += ["--item", request.item]
        if request.decision == "more":
            argv += ["--extra", str(request.extra)]
        _spawn_detached(argv, run_dir / "launch.log")
        return {"spawned": True}

    @app.post("/api/runs/{run_id}/reset")
    def reset_run(run_id: str, request: ResetRequest | None = None) -> dict:
        """Discard uncommitted agent changes in the worktree(s); keep the run."""
        run_dir = _safe(runs_root / run_id)
        if _run_alive(run_id):
            raise HTTPException(
                status_code=409, detail="run is alive; resetting now would lose work"
            )
        # --runs-root or the CLI resets worktrees under *its* default root, which is not
        # necessarily the one this server was pointed at. `launch` passes it for the
        # same reason; on a destructive command getting it wrong is unrecoverable.
        argv = ["orchestra", "reset", run_id, "--runs-root", str(runs_root)]
        if request and request.item:
            argv += ["--item", request.item]
        argv += ["--yes"]
        _spawn_detached(argv, run_dir / "launch.log")
        return {"spawned": True}

    @app.delete("/api/runs/{run_id}")
    def remove_run(run_id: str, keep_branch: bool = False) -> dict:
        """Delete the run entirely: worktrees, branches, artifacts, registry rows."""
        _safe(runs_root / run_id)
        if _run_alive(run_id):
            raise HTTPException(status_code=409, detail="run is alive; stop it before deleting")
        argv = ["orchestra", "rm", run_id, "--runs-root", str(runs_root), "--yes"]
        if keep_branch:
            argv += ["--keep-branch"]
        # Deliberately not runs/<id>/launch.log: `rm` deletes that directory, and
        # recreating it for a log would leave the run showing as "starting" forever.
        _spawn_detached(argv, runs_root / "rm.log")
        return {"spawned": True}

    @app.post("/api/runs/{run_id}/items/{item_id}/kill")
    def kill(run_id: str, item_id: str) -> dict:
        item_dir = _safe(runs_root / run_id / item_id)
        running = [inv for inv in _invocations(item_dir) if inv["running"]]
        if not running:
            raise HTTPException(status_code=409, detail="no running invocation for this item")
        inv = running[-1]
        # Marker BEFORE signal: the node checks it when it observes the failed call,
        # and the order guarantees the kill is classified as deliberate, not a timeout.
        # Scoped to the invocation being killed: an agent that finishes before the
        # signal lands leaves this marker behind, and an unscoped one would sit there
        # waiting to dress up some later, unrelated timeout as a deliberate kill. The
        # scope is the *stage*, because a pipeline may run one role twice and `role`
        # stopped identifying an invocation then; it is still written for markers read by
        # an older orchestra.
        (item_dir / "control.json").write_text(
            json.dumps(
                {
                    "action": "interrupt",
                    "stage": inv.get("stage") or inv["role"],
                    "role": inv["role"],
                    "iteration": inv["iteration"],
                    "pid": inv["pid"],
                }
            ),
            encoding="utf-8",
        )
        _terminate(int(inv["pid"]))
        return {
            "killed": inv["pid"],
            "stage": inv.get("stage") or inv["role"],
            "role": inv["role"],
            "iteration": inv["iteration"],
        }

    # ---- the page ------------------------------------------------------

    app.mount("/static", StaticFiles(directory=static_dir), name="static")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(static_dir / "index.html")

    @app.get("/favicon.ico")
    def favicon() -> Response:
        """204, so the browser stops asking and the console stays readable.

        A 404 per page load is five lines of noise in the log you go to when something is
        actually wrong, which is the only reason this exists.
        """
        return Response(status_code=204)

    return app
