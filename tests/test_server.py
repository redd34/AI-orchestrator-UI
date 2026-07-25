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
