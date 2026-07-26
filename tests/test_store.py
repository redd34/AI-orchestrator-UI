from __future__ import annotations

from pathlib import Path

import pytest

from orchestra.store import DEFAULT_DB, Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "registry.db")
    s.init_schema()
    return s


def test_default_db_points_at_user_home():
    assert Path.home() / ".orchestra" / "registry.db" == DEFAULT_DB


def test_init_schema_is_idempotent(tmp_path):
    s = Store(tmp_path / "nested" / "registry.db")
    s.init_schema()
    s.init_schema()
    assert s.list_runs() == []


def test_get_run_missing_returns_none(store):
    assert store.get_run("nope") is None


def test_upsert_run_is_idempotent(store):
    for _ in range(3):
        store.upsert_run(
            run_id="r1", goal="fix recall", target_repo="/tmp/x", base_ref="main", status="running"
        )
    run = store.get_run("r1")
    assert run["goal"] == "fix recall"
    assert len(store.list_runs()) == 1


def test_upsert_run_updates_values_in_place(store):
    store.upsert_run(run_id="r1", goal="g", target_repo="/tmp/x", base_ref="main", status="running")
    store.upsert_run(
        run_id="r1", goal="g2", target_repo="/tmp/x", base_ref="main", status="done", max_parallel=5
    )
    runs = store.list_runs()
    assert len(runs) == 1
    assert runs[0]["goal"] == "g2"
    assert runs[0]["status"] == "done"
    assert runs[0]["max_parallel"] == 5


def test_upsert_item_is_idempotent(store):
    store.upsert_run(run_id="r1", goal="g", target_repo="/tmp/x", base_ref="main", status="running")
    for _ in range(3):
        store.upsert_item(
            item_id="i1",
            run_id="r1",
            thread_id="t1",
            title="T",
            status="queued",
            phase="investigation",
            iteration=0,
        )
    assert len(store.list_items("r1")) == 1


def test_upsert_item_updates_in_place(store):
    store.upsert_run(run_id="r1", goal="g", target_repo="/tmp/x", base_ref="main", status="running")
    store.upsert_item(
        item_id="i1",
        run_id="r1",
        thread_id="t1",
        title="T",
        status="queued",
        phase="investigation",
        iteration=0,
    )
    store.upsert_item(
        item_id="i1",
        run_id="r1",
        thread_id="t1",
        title="T",
        status="implementing",
        phase="implementation",
        iteration=2,
    )

    items = store.list_items("r1")
    assert len(items) == 1
    assert items[0]["status"] == "implementing"
    assert items[0]["iteration"] == 2


def test_same_item_id_in_two_runs_is_two_rows(store):
    for rid in ("r1", "r2"):
        store.upsert_run(
            run_id=rid, goal="g", target_repo="/tmp/x", base_ref="main", status="running"
        )
        store.upsert_item(
            item_id="shared", run_id=rid, thread_id="t", title="T", status="queued", iteration=0
        )
    assert len(store.list_items("r1")) == 1
    assert len(store.list_items("r2")) == 1


def test_list_items_scopes_to_run(store):
    for rid in ("r1", "r2"):
        store.upsert_run(
            run_id=rid, goal="g", target_repo="/tmp/x", base_ref="main", status="running"
        )
        store.upsert_item(
            item_id=f"{rid}-i1",
            run_id=rid,
            thread_id="t",
            title="T",
            status="queued",
            phase="investigation",
            iteration=0,
        )
    assert len(store.list_items("r1")) == 1
    assert len(store.list_items("unknown-run")) == 0


def test_json_fields_round_trip(store):
    store.upsert_run(
        run_id="r1",
        goal="g",
        target_repo="/tmp/x",
        base_ref="main",
        status="running",
        gates=["investigation", "final"],
        agent_specs={"implement": {"vendor": "claude"}},
    )
    run = store.get_run("r1")
    assert run["gates"] == ["investigation", "final"]
    assert run["agent_specs"]["implement"]["vendor"] == "claude"
    assert run["agent_specs"] == {"implement": {"vendor": "claude"}}


def test_item_json_fields_round_trip(store):
    store.upsert_run(run_id="r1", goal="g", target_repo="/tmp/x", base_ref="main", status="running")
    artifacts = [
        {"kind": "report", "path": "runs/r1/i1/report.md", "ok": True},
        {"kind": "diff", "path": "runs/r1/i1/diff.patch", "ok": False},
    ]
    verdict = {"decision": "revise", "issues": ["missing test"], "score": 3}
    store.upsert_item(
        item_id="i1",
        run_id="r1",
        thread_id="t1",
        title="T",
        status="implementing",
        artifacts=artifacts,
        last_verdict=verdict,
    )
    item = store.list_items("r1")[0]
    assert item["artifacts"] == artifacts
    assert item["last_verdict"] == verdict
    assert isinstance(item["artifacts"][0], dict)


def test_empty_json_containers_round_trip(store):
    store.upsert_run(
        run_id="r1",
        goal="g",
        target_repo="/tmp/x",
        base_ref="main",
        status="running",
        gates=[],
        agent_specs={},
    )
    run = store.get_run("r1")
    assert run["gates"] == []
    assert run["agent_specs"] == {}


def test_json_fields_are_replaced_not_merged(store):
    store.upsert_run(
        run_id="r1",
        goal="g",
        target_repo="/tmp/x",
        base_ref="main",
        status="running",
        gates=["investigation", "final"],
    )
    store.upsert_run(run_id="r1", gates=["final"])
    assert store.get_run("r1")["gates"] == ["final"]


def test_created_at_survives_later_upserts(store):
    store.upsert_run(run_id="r1", goal="g", target_repo="/tmp/x", base_ref="main", status="running")
    first = store.get_run("r1")
    assert first["created_at"] == first["updated_at"]

    store.upsert_run(run_id="r1", status="done")
    second = store.get_run("r1")

    assert second["created_at"] == first["created_at"]
    assert second["updated_at"] > first["updated_at"]


def test_item_created_at_survives_later_upserts(store):
    store.upsert_run(run_id="r1", goal="g", target_repo="/tmp/x", base_ref="main", status="running")
    store.upsert_item(item_id="i1", run_id="r1", status="queued", iteration=0)
    first = store.list_items("r1")[0]

    store.upsert_item(item_id="i1", run_id="r1", status="done", iteration=3)
    second = store.list_items("r1")[0]

    assert second["created_at"] == first["created_at"]
    assert second["updated_at"] > first["updated_at"]


def test_partial_upsert_preserves_unmentioned_columns(store):
    """Nodes update one column at a time (status, then verdict); the rest must survive."""
    store.upsert_run(run_id="r1", goal="g", target_repo="/tmp/x", base_ref="main", status="running")
    store.upsert_item(
        item_id="i1",
        run_id="r1",
        thread_id="t1",
        title="T",
        description="D",
        status="queued",
        phase="investigation",
        iteration=0,
        worktree_path="/wt/i1",
        branch="orchestra/i1",
        last_checkpoint_id="ck-1",
    )
    store.upsert_item(item_id="i1", run_id="r1", status="done")

    item = store.list_items("r1")[0]
    assert item["status"] == "done"
    assert item["title"] == "T"
    assert item["description"] == "D"
    assert item["worktree_path"] == "/wt/i1"
    assert item["branch"] == "orchestra/i1"
    assert item["last_checkpoint_id"] == "ck-1"
    assert item["phase"] == "investigation"

    store.upsert_run(run_id="r1", status="done")
    run = store.get_run("r1")
    assert run["status"] == "done"
    assert run["goal"] == "g"
    assert run["target_repo"] == "/tmp/x"
    assert run["base_ref"] == "main"


def test_all_declared_columns_exist(store):
    store.upsert_run(run_id="r1", goal="g", target_repo="/tmp/x", base_ref="main", status="running")
    store.upsert_item(item_id="i1", run_id="r1", status="queued")

    assert set(store.get_run("r1")) == {
        "run_id",
        "created_at",
        "updated_at",
        "goal",
        "target_repo",
        "base_ref",
        "status",
        "gates",
        "agent_specs",
        "pipeline",
        "max_parallel",
    }
    assert set(store.list_items("r1")[0]) == {
        "item_id",
        "run_id",
        "thread_id",
        "title",
        "description",
        "status",
        "phase",
        "stage",
        "pipeline",
        "iteration",
        "worktree_path",
        "branch",
        "artifacts",
        "last_verdict",
        "last_checkpoint_id",
        "created_at",
        "updated_at",
    }


def test_work_items_indexed_by_run_id(store):
    with store._connect() as conn:
        rows = conn.execute("PRAGMA index_list('work_items')").fetchall()
        names = [r["name"] for r in rows]
        indexed = {
            tuple(c["name"] for c in conn.execute(f"PRAGMA index_info('{n}')").fetchall())
            for n in names
        }
    assert ("run_id",) in indexed


def test_delete_run_removes_the_run_and_its_items(store):
    store.upsert_run(run_id="r1", goal="g", target_repo="/tmp/x", base_ref="main", status="done")
    store.upsert_item(item_id="i1", run_id="r1", status="done")
    store.upsert_item(item_id="i2", run_id="r1", status="done")

    assert store.delete_run("r1") == 2

    assert store.get_run("r1") is None
    assert store.list_items("r1") == []
    assert store.list_runs() == []


def test_delete_run_leaves_other_runs_alone(store):
    for rid in ("r1", "r2"):
        store.upsert_run(run_id=rid, goal="g", target_repo="/tmp/x", base_ref="main", status="done")
        store.upsert_item(item_id="shared", run_id=rid, status="done")

    store.delete_run("r1")

    assert store.get_run("r2") is not None
    assert [i["item_id"] for i in store.list_items("r2")] == ["shared"]


def test_delete_run_on_an_unknown_run_is_a_no_op(store):
    assert store.delete_run("nope") == 0


def test_delete_run_removes_orphan_items_with_no_run_row(store):
    """Partial state: a crashed run can leave item rows behind without a run row."""
    store.upsert_item(item_id="i1", run_id="r1", status="running")
    assert store.delete_run("r1") == 1
    assert store.list_items("r1") == []


def test_store_reopens_existing_database(tmp_path):
    db = tmp_path / "registry.db"
    first = Store(db)
    first.init_schema()
    first.upsert_run(
        run_id="r1", goal="g", target_repo="/tmp/x", base_ref="main", status="running", gates=["a"]
    )

    second = Store(str(db))
    second.init_schema()
    assert second.get_run("r1")["gates"] == ["a"]
    assert len(second.list_runs()) == 1
