"""The server is an observer: these tests build the filesystem/registry state by hand
and assert the API reports it. No agents, no graphs (except /pending, which reads a
real checkpointer the same way the CLI does)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from orchestra.server import create_app
from orchestra.store import Store


@pytest.fixture
def runs_root(tmp_path):
    return tmp_path / "runs"


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "db" / "registry.db"


@pytest.fixture
def client(runs_root, db_path, monkeypatch):
    # /pending opens the checkpointer beside the registry, exactly like the CLI.
    monkeypatch.setenv("ORCHESTRA_DB", str(db_path))
    return TestClient(create_app(runs_root=runs_root, db_path=db_path))


def _seed(db_path, runs_root):
    store = Store(db_path)
    store.init_schema()
    store.upsert_run(run_id="r-1", status="paused", target_repo="/tmp/x", goal="do it")
    store.upsert_item(
        item_id="i-1",
        run_id="r-1",
        status="investigating",
        phase="investigation",
        iteration=1,
        title="First",
    )
    logs = runs_root / "r-1" / "i-1" / "logs"
    logs.mkdir(parents=True)
    (logs / "investigate.v1.log").write_text("thinking...\n")
    (logs / "investigate.v1.prompt.md").write_text("# System\n\nS\n\n# User\n\nU\n")
    (logs / "investigate.v1.meta.json").write_text(
        json.dumps(
            {
                "role": "investigate",
                "iteration": 1,
                "vendor": "claude",
                "model": None,
                "effort": "high",
                "sandbox": "read-only",
                "pid": 99999999,
                "argv": ["claude", "-p"],
                "started_at": "2026-07-25T00:00:00+00:00",
                "finished_at": None,
                "exit_code": None,
            }
        )
    )
    return store


# ---------------------------------------------------------------------------
# read API
# ---------------------------------------------------------------------------


def test_list_runs(client, db_path, runs_root):
    _seed(db_path, runs_root)
    rows = client.get("/api/runs").json()
    assert rows[0]["run_id"] == "r-1"
    assert rows[0]["alive"] is False  # no run.pid on disk


def test_list_runs_reports_a_live_driving_process(client, db_path, runs_root):
    import os

    _seed(db_path, runs_root)
    (runs_root / "r-1" / "run.pid").write_text(str(os.getpid()))
    assert client.get("/api/runs").json()[0]["alive"] is True


def test_list_runs_ignores_a_stale_pidfile(client, db_path, runs_root):
    _seed(db_path, runs_root)
    (runs_root / "r-1" / "run.pid").write_text("99999999")
    assert client.get("/api/runs").json()[0]["alive"] is False


def test_run_detail_discovers_invocations_from_disk(client, db_path, runs_root):
    _seed(db_path, runs_root)
    detail = client.get("/api/runs/r-1").json()
    assert detail["run"]["run_id"] == "r-1"
    (item,) = detail["items"]
    assert item["item_id"] == "i-1"
    (inv,) = item["invocations"]
    assert inv["role"] == "investigate"
    assert inv["iteration"] == 1
    assert inv["running"] is False  # exit_code None but pid 99999999 is dead
    assert inv["log"].endswith("investigate.v1.log")
    assert inv["prompt"].endswith("investigate.v1.prompt.md")


def test_run_detail_never_assumes_the_pipeline_shape(client, db_path, runs_root):
    """TUI spec §7: the tree is whatever (role, iteration) tuples exist on disk."""
    _seed(db_path, runs_root)
    logs = runs_root / "r-1" / "i-1" / "logs"
    (logs / "benchmark.v3.meta.json").write_text(
        json.dumps({"role": "benchmark", "iteration": 3, "pid": 1, "exit_code": 0})
    )
    roles = {inv["role"] for inv in client.get("/api/runs/r-1").json()["items"][0]["invocations"]}
    assert roles == {"investigate", "benchmark"}


def test_run_detail_survives_a_half_written_meta_file(client, db_path, runs_root):
    """meta.json is written while an agent is spawning; a torn read must not 500."""
    _seed(db_path, runs_root)
    (runs_root / "r-1" / "i-1" / "logs" / "implement.v1.meta.json").write_text('{"role": "impl')
    detail = client.get("/api/runs/r-1")
    assert detail.status_code == 200
    assert len(detail.json()["items"][0]["invocations"]) == 1


def test_invocation_without_a_pid_is_not_running(client, db_path, runs_root):
    """A meta written before the pid was known must not read as a live agent — and must
    not offer a kill button that would signal the server's own process group."""
    _seed(db_path, runs_root)
    (runs_root / "r-1" / "i-1" / "logs" / "implement.v1.meta.json").write_text(
        json.dumps({"role": "implement", "iteration": 1, "pid": None, "exit_code": None})
    )
    invocations = client.get("/api/runs/r-1").json()["items"][0]["invocations"]
    assert all(inv["running"] is False for inv in invocations)
    assert client.post("/api/runs/r-1/items/i-1/kill").status_code == 409


def test_unknown_run_404s(client):
    assert client.get("/api/runs/nope").status_code == 404


def test_file_endpoint_is_jailed_to_runs_root(client, db_path, runs_root):
    _seed(db_path, runs_root)
    log = runs_root / "r-1" / "i-1" / "logs" / "investigate.v1.log"
    ok = client.get("/api/file", params={"path": str(log)})
    assert ok.status_code == 200
    assert "thinking" in ok.text
    evil = client.get("/api/file", params={"path": "/etc/passwd"})
    assert evil.status_code == 400
    sneaky = client.get("/api/file", params={"path": str(runs_root / ".." / "outside.txt")})
    assert sneaky.status_code == 400


def test_file_endpoint_404s_for_a_missing_file(client, db_path, runs_root):
    _seed(db_path, runs_root)
    missing = runs_root / "r-1" / "i-1" / "logs" / "nope.log"
    assert client.get("/api/file", params={"path": str(missing)}).status_code == 404


def test_pending_returns_empty_for_run_without_checkpoints(client, db_path, runs_root):
    _seed(db_path, runs_root)
    assert client.get("/api/runs/r-1/pending").json() == {"pending": []}


def test_pending_compiles_the_graph_once_across_polls(client, db_path, runs_root, monkeypatch):
    """Compiling the graph is ~17ms of a 22ms request and the browser polls every 2s.

    The absent-db case must stay uncached: the checkpointer is created by the run, so a
    server started first would otherwise answer "no checkpoints" forever.
    """
    import orchestra.server as server

    _seed(db_path, runs_root)
    calls = []
    real = server.build_run_graph
    monkeypatch.setattr(server, "build_run_graph", lambda **kw: (calls.append(kw), real(**kw))[1])

    assert client.get("/api/runs/r-1/pending").json() == {"pending": []}
    assert calls == []

    checkpoints = db_path.parent / "checkpoints.db"
    checkpoints.touch()
    assert client.get("/api/runs/r-1/pending").json() == {"pending": []}
    assert client.get("/api/runs/r-1/pending").json() == {"pending": []}
    assert len(calls) == 1

    # Held open across requests, so a db replaced underneath the server must be noticed:
    # otherwise every later poll is answered from a connection to the deleted file.
    checkpoints.unlink()
    assert client.get("/api/runs/r-1/pending").json() == {"pending": []}
    assert len(calls) == 1
    checkpoints.touch()
    assert client.get("/api/runs/r-1/pending").json() == {"pending": []}
    assert len(calls) == 2


def test_run_detail_is_conditional_on_an_etag(client, db_path, runs_root):
    """~20KB re-sent 30x/minute per open tab, almost always byte-identical."""
    _seed(db_path, runs_root)
    first = client.get("/api/runs/r-1")
    etag = first.headers["etag"]
    assert etag

    unchanged = client.get("/api/runs/r-1", headers={"If-None-Match": etag})
    assert unchanged.status_code == 304
    assert unchanged.content == b""

    (runs_root / "r-1" / "i-1" / "logs" / "implement.v1.meta.json").write_text(
        json.dumps({"role": "implement", "iteration": 1, "pid": 1, "exit_code": 0})
    )
    changed = client.get("/api/runs/r-1", headers={"If-None-Match": etag})
    assert changed.status_code == 200
    assert changed.headers["etag"] != etag


def test_run_detail_etag_ignores_growing_logs(client, db_path, runs_root):
    """Log bytes reach the browser over /api/tail, never through this payload. Tagging
    them would bust the tag on every append — i.e. constantly, and exactly while someone
    is watching, which is the case the tag exists for."""
    _seed(db_path, runs_root)
    etag = client.get("/api/runs/r-1").headers["etag"]
    with (runs_root / "r-1" / "i-1" / "logs" / "investigate.v1.log").open("a") as fh:
        fh.write("more output\n")
    assert client.get("/api/runs/r-1", headers={"If-None-Match": etag}).status_code == 304


def test_run_detail_etag_tracks_a_registry_update(client, db_path, runs_root):
    """An item's phase can change without a single meta file being rewritten."""
    _seed(db_path, runs_root)
    etag = client.get("/api/runs/r-1").headers["etag"]
    store = Store(db_path)
    store.upsert_item(item_id="i-1", run_id="r-1", status="implementing", phase="implementation")
    assert client.get("/api/runs/r-1", headers={"If-None-Match": etag}).status_code == 200


def test_run_detail_etag_tracks_whether_the_run_is_alive(client, db_path, runs_root):
    """A driving process can die without touching a single file under the run dir."""
    import os

    _seed(db_path, runs_root)
    (runs_root / "r-1" / "run.pid").write_text(str(os.getpid()))
    alive = client.get("/api/runs/r-1")
    assert alive.json()["run"]["alive"] is True
    (runs_root / "r-1" / "run.pid").write_text("99999999")
    after = client.get("/api/runs/r-1", headers={"If-None-Match": alive.headers["etag"]})
    assert after.status_code == 200
    assert after.json()["run"]["alive"] is False


def test_list_runs_reports_what_is_running_now(client, db_path, runs_root):
    """Parallelism here is across runs, so the sidebar is the only place it is visible."""
    import os

    _seed(db_path, runs_root)
    logs = runs_root / "r-1" / "i-1" / "logs"
    meta = json.loads((logs / "investigate.v1.meta.json").read_text())
    meta["pid"] = os.getpid()
    (logs / "investigate.v1.meta.json").write_text(json.dumps(meta))
    (row,) = client.get("/api/runs").json()
    assert row["running"] == [
        {
            "item_id": "i-1",
            "stage": "investigate",
            "role": "investigate",
            "vendor": "claude",
            "iteration": 1,
            "started_at": "2026-07-25T00:00:00+00:00",
        }
    ]


def test_list_runs_reports_nothing_running_when_nothing_is(client, db_path, runs_root):
    _seed(db_path, runs_root)  # seeded meta has a dead pid
    assert client.get("/api/runs").json()[0]["running"] == []


# ---------------------------------------------------------------------------
# SSE tail
# ---------------------------------------------------------------------------


def test_tail_streams_a_finished_log_and_ends(client, db_path, runs_root):
    _seed(db_path, runs_root)
    logs = runs_root / "r-1" / "i-1" / "logs"
    # Mark the invocation finished so the stream terminates.
    meta = json.loads((logs / "investigate.v1.meta.json").read_text())
    meta["exit_code"] = 0
    (logs / "investigate.v1.meta.json").write_text(json.dumps(meta))

    with client.stream(
        "GET", "/api/tail", params={"path": str(logs / "investigate.v1.log")}
    ) as response:
        assert response.status_code == 200
        body = "".join(response.iter_text())
    assert "thinking" in body
    assert "event: eof" in body


def test_tail_of_a_log_that_does_not_exist_yet_still_ends(client, db_path, runs_root):
    """A viewer can open the tab before the runner has created the file."""
    _seed(db_path, runs_root)
    logs = runs_root / "r-1" / "i-1" / "logs"
    (logs / "implement.v1.meta.json").write_text(json.dumps({"role": "implement", "exit_code": 1}))
    with client.stream(
        "GET", "/api/tail", params={"path": str(logs / "implement.v1.log")}
    ) as response:
        body = "".join(response.iter_text())
    assert "event: eof" in body


def test_tail_refuses_paths_outside_runs_root(client, db_path, runs_root):
    _seed(db_path, runs_root)
    assert client.get("/api/tail", params={"path": "/etc/passwd"}).status_code == 400


# ---------------------------------------------------------------------------
# actions
# ---------------------------------------------------------------------------


def test_launch_spawns_detached_run(client, runs_root, monkeypatch):
    import orchestra.server as server

    spawned = []
    monkeypatch.setattr(server, "SPAWN", lambda argv: spawned.append(argv) or 12345)
    response = client.post(
        "/api/runs",
        json={
            "repo": "/tmp/somerepo",
            "items": [{"title": "easy", "skip_investigation": True}],
            "gates": ["final"],
        },
    )
    assert response.status_code == 200
    run_id = response.json()["run_id"]
    (argv,) = spawned
    assert argv[:2] == ["orchestra", "run"]
    assert "--run-id" in argv and run_id in argv
    items_file = Path(argv[argv.index("--items") + 1])
    assert items_file.suffix == ".json"
    assert json.loads(items_file.read_text())[0]["skip_investigation"] is True
    assert "--gates" in argv and "final" in argv[argv.index("--gates") + 1]


def test_launch_with_a_goal_passes_it_through(client, monkeypatch):
    import orchestra.server as server

    spawned = []
    monkeypatch.setattr(server, "SPAWN", lambda argv: spawned.append(argv) or 1)
    assert client.post("/api/runs", json={"repo": "/tmp/x", "goal": "do it"}).status_code == 200
    (argv,) = spawned
    assert argv[argv.index("--goal") : argv.index("--goal") + 2] == ["--goal", "do it"]
    assert "--items" not in argv


def test_launch_writes_agent_specs_for_the_cli(client, monkeypatch):
    import orchestra.server as server

    spawned = []
    monkeypatch.setattr(server, "SPAWN", lambda argv: spawned.append(argv) or 1)
    specs = {"investigate": {"vendor": "codex", "effort": "xhigh"}}
    client.post("/api/runs", json={"repo": "/tmp/x", "goal": "g", "agent_specs": specs})
    (argv,) = spawned
    written = json.loads(Path(argv[argv.index("--agent-specs") + 1]).read_text())
    assert written == specs


def test_launch_rejects_an_unusable_agent_spec(client, monkeypatch):
    """Fail at the form, not five minutes into a run."""
    import orchestra.server as server

    monkeypatch.setattr(server, "SPAWN", lambda argv: 1)
    response = client.post(
        "/api/runs",
        json={"repo": "/tmp/x", "goal": "g", "agent_specs": {"investigate": {"vendor": "nope"}}},
    )
    assert response.status_code == 422


def test_launch_requires_goal_or_items(client, monkeypatch):
    import orchestra.server as server

    monkeypatch.setattr(server, "SPAWN", lambda argv: 1)
    assert client.post("/api/runs", json={"repo": "/tmp/x"}).status_code == 422


def test_resume_spawns_cli(client, monkeypatch):
    import orchestra.server as server

    spawned = []
    monkeypatch.setattr(server, "SPAWN", lambda argv: spawned.append(argv) or 1)
    response = client.post("/api/runs/r-1/resume", json={"item": "i-1", "decision": "retry"})
    assert response.status_code == 200
    (argv,) = spawned
    assert argv[:3] == ["orchestra", "resume", "r-1"]
    assert argv[argv.index("--item") : argv.index("--item") + 2] == ["--item", "i-1"]
    assert argv[argv.index("--decision") : argv.index("--decision") + 2] == ["--decision", "retry"]


def test_resume_rejects_a_decision_the_cli_would_refuse(client, monkeypatch):
    import orchestra.server as server

    monkeypatch.setattr(server, "SPAWN", lambda argv: 1)
    bad = client.post("/api/runs/r-1/resume", json={"item": "i-1", "decision": "yolo"})
    assert bad.status_code == 422


def test_resume_409s_while_a_pass_is_already_running(client, db_path, runs_root, monkeypatch):
    """Two concurrent passes duplicate agent calls and put two implementers in one
    worktree. /pending reads the parent thread's `results`, which only commit when a
    pass ends, so a stale-but-live pending row is on screen for the whole pass."""
    import os

    import orchestra.server as server

    spawned = []
    monkeypatch.setattr(server, "SPAWN", lambda argv: spawned.append(argv) or 1)
    _seed(db_path, runs_root)
    (runs_root / "r-1" / "run.pid").write_text(str(os.getpid()))
    blocked = client.post("/api/runs/r-1/resume", json={"item": "i-1", "decision": "approve"})
    assert blocked.status_code == 409
    assert spawned == []


def test_reset_spawns_the_cli(client, db_path, runs_root, monkeypatch):
    import orchestra.server as server

    spawned = []
    monkeypatch.setattr(server, "SPAWN", lambda argv: spawned.append(argv) or 1)
    _seed(db_path, runs_root)
    assert client.post("/api/runs/r-1/reset", json={"item": "i-1"}).status_code == 200
    (argv,) = spawned
    assert argv[:3] == ["orchestra", "reset", "r-1"]
    assert argv[argv.index("--item") : argv.index("--item") + 2] == ["--item", "i-1"]
    assert "--yes" in argv
    # Without this the CLI resets worktrees under its own default root, not this one.
    assert argv[argv.index("--runs-root") + 1] == str(runs_root.resolve())


def test_reset_without_an_item_covers_the_whole_run(client, db_path, runs_root, monkeypatch):
    import orchestra.server as server

    spawned = []
    monkeypatch.setattr(server, "SPAWN", lambda argv: spawned.append(argv) or 1)
    _seed(db_path, runs_root)
    assert client.post("/api/runs/r-1/reset").status_code == 200
    (argv,) = spawned
    assert argv == ["orchestra", "reset", "r-1", "--runs-root", str(runs_root.resolve()), "--yes"]


def test_reset_409s_while_the_run_is_alive(client, db_path, runs_root, monkeypatch):
    """Resetting a worktree under a running implementer is data loss."""
    import os

    import orchestra.server as server

    spawned = []
    monkeypatch.setattr(server, "SPAWN", lambda argv: spawned.append(argv) or 1)
    _seed(db_path, runs_root)
    (runs_root / "r-1" / "run.pid").write_text(str(os.getpid()))
    assert client.post("/api/runs/r-1/reset", json={"item": "i-1"}).status_code == 409
    assert spawned == []


def test_delete_run_spawns_the_cli(client, db_path, runs_root, monkeypatch):
    import orchestra.server as server

    spawned = []
    monkeypatch.setattr(server, "SPAWN", lambda argv: spawned.append(argv) or 1)
    _seed(db_path, runs_root)
    assert client.delete("/api/runs/r-1").status_code == 200
    (argv,) = spawned
    assert argv == ["orchestra", "rm", "r-1", "--runs-root", str(runs_root.resolve()), "--yes"]


def test_delete_run_can_keep_the_branch(client, db_path, runs_root, monkeypatch):
    import orchestra.server as server

    spawned = []
    monkeypatch.setattr(server, "SPAWN", lambda argv: spawned.append(argv) or 1)
    _seed(db_path, runs_root)
    assert client.delete("/api/runs/r-1", params={"keep_branch": True}).status_code == 200
    (argv,) = spawned
    assert "--keep-branch" in argv


def test_delete_409s_while_the_run_is_alive(client, db_path, runs_root, monkeypatch):
    import os

    import orchestra.server as server

    spawned = []
    monkeypatch.setattr(server, "SPAWN", lambda argv: spawned.append(argv) or 1)
    _seed(db_path, runs_root)
    (runs_root / "r-1" / "run.pid").write_text(str(os.getpid()))
    assert client.delete("/api/runs/r-1").status_code == 409
    assert spawned == []


def test_delete_logs_outside_the_run_directory(client, db_path, runs_root, monkeypatch):
    """`orchestra rm` removes runs/<id>/. A launch log written into that directory would
    recreate it, and list_runs would then show the deleted run as a permanent "starting"
    ghost. Real _spawn_detached here — creating the log dir is the behaviour under test.
    """
    _seed(db_path, runs_root)
    monkeypatch.setattr(
        "orchestra.server.subprocess.Popen", lambda *a, **kw: type("P", (), {"pid": 1})()
    )
    assert client.delete("/api/runs/r-2").status_code == 200
    assert not (runs_root / "r-2").exists()


def test_kill_writes_marker_and_signals(client, db_path, runs_root):
    import subprocess
    import sys

    _seed(db_path, runs_root)
    # start_new_session mirrors how runners actually spawn agents, which is what makes
    # signalling the whole group safe.
    victim = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
    )
    try:
        logs = runs_root / "r-1" / "i-1" / "logs"
        meta = json.loads((logs / "investigate.v1.meta.json").read_text())
        meta["pid"] = victim.pid
        (logs / "investigate.v1.meta.json").write_text(json.dumps(meta))

        response = client.post("/api/runs/r-1/items/i-1/kill")
        assert response.status_code == 200
        assert response.json()["killed"] == victim.pid
        marker = json.loads((runs_root / "r-1" / "i-1" / "control.json").read_text())
        assert marker["action"] == "interrupt"
        # Scoped to the invocation: an orphaned marker must not pause a later stage.
        assert marker["role"] == "investigate"
        assert marker["iteration"] == 1
        assert marker["pid"] == victim.pid
        assert victim.wait(timeout=10) != 0  # SIGTERM'd
    finally:
        if victim.poll() is None:
            victim.kill()


def test_kill_never_signals_a_group_it_does_not_own(client, db_path, runs_root):
    """A pid that is not a group leader shares its parent's group — here, the test
    runner's. Signalling that group would kill the server and every run with it, so the
    kill must degrade to the single process.
    """
    import os
    import subprocess
    import sys

    _seed(db_path, runs_root)
    # No start_new_session: this process sits in *our* process group.
    victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    assert os.getpgid(victim.pid) != victim.pid, "victim must not be a group leader"
    try:
        logs = runs_root / "r-1" / "i-1" / "logs"
        meta = json.loads((logs / "investigate.v1.meta.json").read_text())
        meta["pid"] = victim.pid
        (logs / "investigate.v1.meta.json").write_text(json.dumps(meta))

        assert client.post("/api/runs/r-1/items/i-1/kill").status_code == 200
        assert victim.wait(timeout=10) != 0  # the victim itself died…
        # …and we are still here, which is the whole assertion: killpg on a shared
        # group would have SIGTERM'd this test process too.
    finally:
        if victim.poll() is None:
            victim.kill()


def test_kill_409s_when_nothing_is_running(client, db_path, runs_root):
    _seed(db_path, runs_root)  # seeded meta has a dead pid → not running
    assert client.post("/api/runs/r-1/items/i-1/kill").status_code == 409


def test_kill_is_jailed_to_runs_root(client, db_path, runs_root):
    """An item id is a path segment; it must not be able to climb out."""
    _seed(db_path, runs_root)
    assert client.post("/api/runs/r-1/items/..%2F..%2Fetc/kill").status_code in (400, 404, 409)


# ---------------------------------------------------------------------------
# the page itself
# ---------------------------------------------------------------------------


def test_index_served(client):
    response = client.get("/")
    assert response.status_code == 200
    assert 'id="app"' in response.text


def test_static_assets_served(client):
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/app.css").status_code == 200


# ---------------------------------------------------------------------------
# the pipeline builder's two endpoints
# ---------------------------------------------------------------------------


def test_vocabulary_comes_from_the_schemas_not_a_second_copy(client):
    """The page holds no vendor list of its own, so this is the one that has to be right."""
    from typing import get_args

    from orchestra.schemas import BUILTIN_ROLES, Effort, Sandbox, Vendor

    body = client.get("/api/vocabulary").json()
    assert body["efforts"] == list(get_args(Effort))
    assert body["sandboxes"] == list(get_args(Sandbox))
    assert body["roles"] == list(BUILTIN_ROLES)
    # "stub" is a test runner; offering it in a launch form would be offering a no-op run.
    assert "stub" not in body["vendors"]
    assert set(body["vendors"]) == set(get_args(Vendor)) - {"stub"}
    assert body["default_pipeline"][0]["id"] == "investigate"
    assert {t["name"] for t in body["templates"]} >= {"standard", "quick", "tdd"}


def test_validate_reports_a_usable_pipeline_with_its_summary(client):
    body = client.post(
        "/api/pipeline/validate",
        json=[
            {
                "id": "build",
                "role": "implement",
                "writes": True,
                "agent": {"vendor": "claude", "sandbox": "workspace-write"},
            },
            {
                "id": "check",
                "role": "code_review",
                "reviews": "build",
                "agent": {"vendor": "codex"},
            },
        ],
    ).json()
    assert body["ok"] is True
    assert body["summary"] == "build(claude) → check(codex)⇄"


def test_validate_explains_a_broken_pipeline_rather_than_erroring(client):
    """It is called per keystroke: a 500 mid-edit would look like the server falling over."""
    response = client.post(
        "/api/pipeline/validate",
        json=[
            {"id": "early", "role": "code_review", "reviews": "late", "agent": {"vendor": "codex"}},
            {
                "id": "late",
                "role": "implement",
                "writes": True,
                "agent": {"vendor": "claude", "sandbox": "workspace-write"},
            },
        ],
    )
    assert response.status_code == 200
    assert response.json()["ok"] is False
    assert "runs after it" in response.json()["error"]


def test_validate_rejects_a_role_with_no_prompt_file(client):
    body = client.post(
        "/api/pipeline/validate",
        json=[{"id": "a", "role": "invented_role", "agent": {"vendor": "claude"}}],
    ).json()
    assert body["ok"] is False
    assert "no prompt file" in body["error"]


# ---------------------------------------------------------------------------
# launching with a pipeline
# ---------------------------------------------------------------------------


def test_launch_writes_the_pipeline_for_the_cli(client, monkeypatch):
    import orchestra.server as server

    spawned = []
    monkeypatch.setattr(server, "SPAWN", lambda argv: spawned.append(argv) or 1)
    pipeline = [
        {
            "id": "build",
            "role": "implement",
            "writes": True,
            "agent": {"vendor": "claude", "sandbox": "workspace-write"},
        },
        {
            "id": "check",
            "role": "code_review",
            "reviews": "build",
            "agent": {"vendor": "codex"},
            "instruction": "security only",
        },
    ]
    assert (
        client.post(
            "/api/runs", json={"repo": "/tmp/x", "goal": "g", "pipeline": pipeline}
        ).status_code
        == 200
    )
    (argv,) = spawned
    written = json.loads(Path(argv[argv.index("--pipeline") + 1]).read_text())
    assert [s["id"] for s in written] == ["build", "check"]
    assert written[1]["instruction"] == "security only"
    # Beside the artifacts it will produce, so the run records what it was told to do.
    assert Path(argv[argv.index("--pipeline") + 1]).name == "pipeline.json"


def test_launch_rejects_a_pipeline_that_could_not_run(client, monkeypatch):
    """The whole point of validating here: nothing is spawned."""
    import orchestra.server as server

    spawned = []
    monkeypatch.setattr(server, "SPAWN", lambda argv: spawned.append(argv) or 1)
    response = client.post(
        "/api/runs",
        json={
            "repo": "/tmp/x",
            "goal": "g",
            "pipeline": [
                {"id": "a", "role": "implement", "agent": {"vendor": "claude"}},
                {"id": "a", "role": "code_review", "reviews": "a", "agent": {"vendor": "codex"}},
            ],
        },
    )
    assert response.status_code == 422
    assert "duplicate stage id" in response.text
    assert spawned == []


def test_launch_rejects_a_broken_per_item_pipeline(client, monkeypatch):
    import orchestra.server as server

    spawned = []
    monkeypatch.setattr(server, "SPAWN", lambda argv: spawned.append(argv) or 1)
    response = client.post(
        "/api/runs",
        json={
            "repo": "/tmp/x",
            "items": [
                {"title": "fine"},
                {
                    "title": "broken",
                    "pipeline": [
                        {
                            "id": "r",
                            "role": "code_review",
                            "reviews": "gone",
                            "agent": {"vendor": "codex"},
                        }
                    ],
                },
            ],
        },
    )
    assert response.status_code == 422
    assert "not in this pipeline" in response.text
    assert spawned == []


def test_launch_still_works_with_staffing_alone(client, monkeypatch):
    """No pipeline at all: the CLI builds the default from agent_specs, as it always did."""
    import orchestra.server as server

    spawned = []
    monkeypatch.setattr(server, "SPAWN", lambda argv: spawned.append(argv) or 1)
    assert (
        client.post(
            "/api/runs",
            json={"repo": "/tmp/x", "goal": "g", "agent_specs": {"implement": {"vendor": "codex"}}},
        ).status_code
        == 200
    )
    (argv,) = spawned
    assert "--pipeline" not in argv


def test_the_kill_marker_names_the_stage_not_only_the_role(client, runs_root, db_path):
    """Two stages can share a role, so the role alone stopped identifying an invocation."""
    import subprocess
    import sys

    _seed(db_path, runs_root)
    victim = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
    )
    try:
        logs = runs_root / "r-1" / "i-1" / "logs"
        meta = json.loads((logs / "investigate.v1.meta.json").read_text())
        meta.update({"pid": victim.pid, "exit_code": None, "stage": "second_opinion"})
        (logs / "investigate.v1.meta.json").write_text(json.dumps(meta))

        body = client.post("/api/runs/r-1/items/i-1/kill").json()
        assert body["stage"] == "second_opinion"
        marker = json.loads((runs_root / "r-1" / "i-1" / "control.json").read_text())
        assert marker["stage"] == "second_opinion"
        # `role` is still written, for a marker read back by an older orchestra.
        assert marker["role"] == "investigate"
        assert victim.wait(timeout=10) != 0
    finally:
        if victim.poll() is None:
            victim.kill()


def test_the_favicon_is_a_204_rather_than_a_404(client):
    """One 404 per page load is five lines of noise in the log you read when something
    is actually wrong."""
    assert client.get("/favicon.ico").status_code == 204
