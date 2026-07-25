"""The web UI's backend: an observer and process-spawner, never a state owner.

It renders what the runs report — registry rows, log/prompt/meta files, checkpointer
interrupts — and mutates nothing directly: every action spawns the same detached
`orchestra …` commands a human would type. Closing the server kills nothing.

The UI's governing rule (TUI spec §7) applies to this module too: the pipeline shape is
never hardcoded. Invocations are whatever `(role, iteration)` tuples exist in `logs/`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
import subprocess
from collections.abc import Callable
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from langgraph.checkpoint.sqlite import SqliteSaver
from pydantic import BaseModel, field_validator, model_validator

from orchestra.cli import DECISIONS, pid_alive
from orchestra.graph import build_run_graph, latest_results
from orchestra.schemas import AgentSpec
from orchestra.store import DEFAULT_DB, Store

_META_NAME = re.compile(r"^(?P<role>.+)\.v(?P<iteration>\d+)\.meta\.json$")

# How often a tail re-reads a growing file. Polling is correct at this scale
# (TUI spec §6): one reader, one local file, half a second of latency.
_POLL_S = 0.5
# An idle SSE stream still has to say something occasionally or intermediaries
# will close it. A comment line is a no-op to EventSource.
_KEEPALIVE_EVERY = 30

# Test seam, like cli.RUNNER_FACTORY: tests inject a recorder; None = real detached spawn.
SPAWN: Callable[[list[str]], int] | None = None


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
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            # meta.json is rewritten on exit; a torn read is a transient, and the next
            # poll two seconds later gets it. Dropping the row beats a 500.
            continue
        if not isinstance(meta, dict):
            continue
        stem = meta_file.name.removesuffix(".meta.json")
        running = meta.get("exit_code") is None and pid_alive(int(meta.get("pid") or 0))
        out.append(
            {
                **meta,
                "role": meta.get("role") or match["role"],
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

    @app.get("/api/runs")
    def list_runs() -> list[dict]:
        rows = _store().list_runs()
        for row in rows:
            row["alive"] = _run_alive(row["run_id"])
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
                    "goal": None,
                    "target_repo": None,
                }
                for d in runs_root.iterdir()
                if d.is_dir() and d.name not in known
            ]
            rows = sorted(extra, key=lambda r: r["run_id"]) + rows
        return rows

    @app.get("/api/runs/{run_id}")
    def run_detail(run_id: str) -> dict:
        run_dir = _safe(runs_root / run_id)
        store = _store()
        run = store.get_run(run_id)
        if run is None:
            if not run_dir.is_dir():
                raise HTTPException(status_code=404, detail=f"unknown run {run_id}")
            run = {"run_id": run_id, "status": "starting"}
        run["alive"] = _run_alive(run_id)
        items = store.list_items(run_id)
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
        checkpoint_db = db.parent / "checkpoints.db"
        if not checkpoint_db.exists():
            return {"pending": []}
        with SqliteSaver.from_conn_string(str(checkpoint_db)) as checkpointer:
            graph = build_run_graph(checkpointer=checkpointer)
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

        async def _gen():
            offset = 0
            idle = 0
            while True:
                chunk = ""
                if target.exists():
                    with target.open("r", encoding="utf-8", errors="replace") as fh:
                        fh.seek(offset)
                        chunk = fh.read()
                        offset = fh.tell()
                if chunk:
                    idle = 0
                    yield f"data: {json.dumps({'chunk': chunk})}\n\n"
                    continue  # drain fast while there is content
                if _finished(target):
                    yield "event: eof\ndata: {}\n\n"
                    return
                idle += 1
                if idle % _KEEPALIVE_EVERY == 0:
                    yield ": keepalive\n\n"
                await asyncio.sleep(_POLL_S)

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
        _spawn_detached(argv, run_dir / "launch.log")
        return {"run_id": run_id}

    @app.post("/api/runs/{run_id}/resume")
    def resume_run(run_id: str, request: ResumeRequest) -> dict:
        run_dir = _safe(runs_root / run_id)
        argv = ["orchestra", "resume", run_id, "--decision", request.decision]
        if request.item:
            argv += ["--item", request.item]
        if request.decision == "more":
            argv += ["--extra", str(request.extra)]
        _spawn_detached(argv, run_dir / "launch.log")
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
        # waiting to dress up some later, unrelated timeout as a deliberate kill.
        (item_dir / "control.json").write_text(
            json.dumps(
                {
                    "action": "interrupt",
                    "role": inv["role"],
                    "iteration": inv["iteration"],
                    "pid": inv["pid"],
                }
            ),
            encoding="utf-8",
        )
        _terminate(int(inv["pid"]))
        return {"killed": inv["pid"], "role": inv["role"], "iteration": inv["iteration"]}

    # ---- the page ------------------------------------------------------

    app.mount("/static", StaticFiles(directory=static_dir), name="static")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(static_dir / "index.html")

    return app
