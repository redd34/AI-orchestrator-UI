from __future__ import annotations

import logging
import subprocess
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from orchestra.graph import (
    MASTER_INSTRUCTION,
    _child_input,
    build_run_graph,
    latest_results,
    parse_items_file,
)
from orchestra.runners.base import BaseRunner, RecordedCall, RunnerError, StubRunner
from orchestra.schemas import RunnerResult
from orchestra.store import Store
from orchestra.work_item import build_work_item_graph

APPROVE = {"approved": True, "confidence": "high", "rationale": "ok"}
REJECT = {
    "approved": False,
    "confidence": "high",
    "blocking": [{"what": "too thin", "where": "a.py:1", "why": "y"}],
    "rationale": "no",
}
REPORT = {"path": "o.md", "summary": "s", "confidence": "high"}

ROUND = [REPORT, APPROVE, REPORT, APPROVE]

STUB_SPECS = {
    role: {"vendor": "stub"}
    for role in ("investigate", "investigation_review", "implement", "code_review")
}

ITEM_A = {"item_id": "i1", "title": "A", "description": "da", "acceptance": []}
ITEM_B = {"item_id": "i2", "title": "B", "description": "db", "acceptance": []}


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=r, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.t"], cwd=r, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=r, check=True)
    (r / "a.txt").write_text("hello\n")
    subprocess.run(["git", "add", "-A"], cwd=r, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=r, check=True, capture_output=True)
    return r


class FailingRunner(BaseRunner):
    """Returns `ok=False`, the way a real runner reports an agent that fell over."""

    vendor = "stub"

    def __init__(self, error: str = "exit 1: boom"):
        self.error = error
        self.calls: list[RecordedCall] = []

    def build_argv(self, spec, bundle, cwd, tmpdir):
        raise RunnerError("FailingRunner does not spawn processes")

    def run(
        self, spec, bundle, cwd, *, expect_json=True, log_prefix=None, meta=None
    ) -> RunnerResult:
        self.calls.append(RecordedCall(spec=spec, bundle=bundle, cwd=Path(cwd)))
        return RunnerResult(ok=False, raw_stdout="", error=self.error, exit_code=1)


class ExplodingRunner(FailingRunner):
    def run(
        self, spec, bundle, cwd, *, expect_json=True, log_prefix=None, meta=None
    ) -> RunnerResult:
        raise OSError("the CLI died mid-call")


def _state(repo, tmp_path, **over):
    base = {
        "run_id": "r1",
        "start_at": "items",
        "items": [ITEM_A],
        "target_repo": str(repo),
        "base_ref": "main",
        "runs_root": str(tmp_path / "runs"),
        "agent_specs": STUB_SPECS,
        "prompt_overrides": {},
        "gates": [],
        "max_iterations": 3,
        "max_parallel": 1,
    }
    base.update(over)
    return base


def _build(responses, saver=None, store=None, runner=None):
    stub = runner if runner is not None else StubRunner(responses=responses)
    saver = saver or InMemorySaver()
    graph = build_run_graph(checkpointer=saver, runner_factory=lambda spec: stub, store=store)
    return graph, stub, saver


def _child_values(saver, run_id, item_id) -> dict:
    """Read the child thread the parent drove. The parent shares its checkpointer."""
    child = build_work_item_graph(checkpointer=saver)
    snap = child.get_state({"configurable": {"thread_id": f"{run_id}::{item_id}"}})
    return dict(snap.values or {})


def _cfg(thread_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id}}


# ---------------------------------------------------------------------------
# parse_items_file
# ---------------------------------------------------------------------------

REALISTIC = """\
# Work items

Some prose above the list which is not a work item at all.

## Retrieval

- Fix retrieval recall
  - recall@10 above 0.8 on the golden set
  - no regression in latency
- Add an eval harness

Notes: this paragraph is not an item either.

* Wire the dashboard
"""


def test_parse_items_file_reads_a_realistic_markdown_file(tmp_path):
    f = tmp_path / "WORK_ITEMS.md"
    f.write_text(REALISTIC)
    items = parse_items_file(f)
    assert [i["title"] for i in items] == [
        "Fix retrieval recall",
        "Add an eval harness",
        "Wire the dashboard",
    ]
    assert [i["item_id"] for i in items] == ["item-1", "item-2", "item-3"]
    assert items[0]["description"] == "Fix retrieval recall"
    assert items[0]["acceptance"] == [
        "recall@10 above 0.8 on the golden set",
        "no regression in latency",
    ]
    assert items[1]["acceptance"] == []


def test_parse_items_file_accepts_checkboxes_numbers_and_a_string_path(tmp_path):
    f = tmp_path / "items.md"
    f.write_text("- [ ] Unchecked item\n- [x] Checked item\n1. Numbered item\n")
    items = parse_items_file(str(f))
    assert [i["title"] for i in items] == ["Unchecked item", "Checked item", "Numbered item"]


def test_parse_items_file_on_a_file_with_no_bullets(tmp_path):
    f = tmp_path / "empty.md"
    f.write_text("# Heading\n\nJust prose.\n")
    assert parse_items_file(f) == []


# ---------------------------------------------------------------------------
# entry points
# ---------------------------------------------------------------------------


def test_items_entry_point_skips_the_master(repo, tmp_path):
    graph, stub, _ = _build(ROUND * 2)
    result = graph.invoke(
        _state(repo, tmp_path, items=[ITEM_A, ITEM_B]),
        _cfg("run-1"),
    )
    assert len(result["results"]) == 2
    assert all(r["status"] == "done" for r in result["results"])
    assert stub.call_count == 8
    assert not any(MASTER_INSTRUCTION in c.bundle.user for c in stub.calls)


def test_items_entry_point_reads_the_items_file(repo, tmp_path):
    f = tmp_path / "WORK_ITEMS.md"
    f.write_text("# Items\n\n- Only one thing\n")
    graph, stub, _ = _build(ROUND)
    state = _state(repo, tmp_path)
    del state["items"]
    state["items_file"] = str(f)
    result = graph.invoke(state, _cfg("run-file"))
    assert [r["item_id"] for r in result["results"]] == ["item-1"]
    assert result["results"][0]["title"] == "Only one thing"
    assert stub.call_count == 4


def test_goal_entry_point_calls_the_master_and_uses_its_items(repo, tmp_path):
    decomposed = {
        "items": [
            {"item_id": "m1", "title": "Split the parser", "description": "d", "acceptance": ["a"]}
        ]
    }
    graph, stub, saver = _build([decomposed, *ROUND])
    result = graph.invoke(
        _state(repo, tmp_path, start_at="goal", goal="make retrieval better", items=None),
        _cfg("run-goal"),
    )
    master_prompt = stub.calls[0].bundle.user
    assert MASTER_INSTRUCTION in master_prompt
    assert "make retrieval better" in master_prompt
    assert str(stub.calls[0].cwd) == str(repo)

    assert [i["title"] for i in result["items"]] == ["Split the parser"]
    assert [r["item_id"] for r in result["results"]] == ["m1"]
    assert result["results"][0]["status"] == "done"
    assert result["results"][0]["thread_id"] == "r1::m1"
    assert _child_values(saver, "r1", "m1")["item"]["acceptance"] == ["a"]
    assert stub.call_count == 5


def test_a_failed_master_call_yields_a_clean_empty_run(repo, tmp_path):
    graph, runner, _ = _build([], runner=FailingRunner())
    result = graph.invoke(
        _state(repo, tmp_path, start_at="goal", goal="do a thing", items=None),
        _cfg("run-goal-fail"),
    )
    assert result["items"] == []
    assert result["results"] == []
    assert len(runner.calls) == 1


def test_a_master_that_raises_yields_a_clean_empty_run(repo, tmp_path):
    graph, _, _ = _build([], runner=ExplodingRunner())
    result = graph.invoke(
        _state(repo, tmp_path, start_at="goal", goal="do a thing", items=None),
        _cfg("run-goal-raise"),
    )
    assert result["items"] == []
    assert result["results"] == []


def test_a_zero_item_run_ends_cleanly(repo, tmp_path):
    graph, stub, _ = _build(ROUND)
    result = graph.invoke(_state(repo, tmp_path, items=[]), _cfg("run-empty"))
    assert result["results"] == []
    assert stub.call_count == 0


def test_each_item_gets_its_own_thread_id(repo, tmp_path):
    graph, _, _ = _build(ROUND * 2)
    result = graph.invoke(_state(repo, tmp_path, items=[ITEM_A, ITEM_B]), _cfg("run-2"))
    assert [r["thread_id"] for r in result["results"]] == ["r1::i1", "r1::i2"]
    assert len({r["branch"] for r in result["results"]}) == 2


def test_max_parallel_is_reported_as_not_yet_honoured(repo, tmp_path, caplog):
    graph, _, _ = _build(ROUND * 2)
    with caplog.at_level(logging.INFO, logger="orchestra.graph"):
        graph.invoke(
            _state(repo, tmp_path, items=[ITEM_A, ITEM_B], max_parallel=2),
            _cfg("run-parallel"),
        )
    assert "max_parallel" in caplog.text
    assert "sequential" in caplog.text


# ---------------------------------------------------------------------------
# the items gate
# ---------------------------------------------------------------------------


def test_items_gate_pauses_before_any_child_runs(repo, tmp_path):
    graph, stub, _ = _build(ROUND)
    paused = graph.invoke(_state(repo, tmp_path, gates=["items"]), _cfg("run-gate"))
    payload = paused["__interrupt__"][0].value
    assert payload["kind"] == "gate"
    assert payload["gate"] == "items"
    assert set(payload["options"]) == {"approve", "edit", "abort"}
    assert [i["item_id"] for i in payload["items"]] == ["i1"]
    assert stub.call_count == 0
    assert paused.get("results", []) == []


def test_items_gate_approve_spawns_the_children(repo, tmp_path):
    graph, stub, _ = _build(ROUND)
    cfg = _cfg("run-gate-ok")
    graph.invoke(_state(repo, tmp_path, gates=["items"]), cfg)
    done = graph.invoke(Command(resume={"decision": "approve"}), cfg)
    assert [r["item_id"] for r in done["results"]] == ["i1"]
    assert done["results"][0]["status"] == "done"
    assert stub.call_count == 4


def test_items_gate_edit_replaces_the_item_list(repo, tmp_path):
    graph, stub, _ = _build(ROUND)
    cfg = _cfg("run-gate-edit")
    graph.invoke(_state(repo, tmp_path, gates=["items"]), cfg)
    edited = [{"item_id": "i9", "title": "Edited", "description": "d", "acceptance": []}]
    done = graph.invoke(Command(resume={"decision": "edit", "items": edited}), cfg)
    assert [i["item_id"] for i in done["items"]] == ["i9"]
    assert [r["item_id"] for r in done["results"]] == ["i9"]
    assert stub.calls[0].bundle.user.count("Edited") >= 1
    assert stub.call_count == 4


def test_items_gate_abort_spawns_nothing(repo, tmp_path):
    graph, stub, _ = _build(ROUND)
    cfg = _cfg("run-gate-abort")
    graph.invoke(_state(repo, tmp_path, gates=["items"]), cfg)
    done = graph.invoke(Command(resume={"decision": "abort"}), cfg)
    assert done["items"] == []
    assert done["results"] == []
    assert stub.call_count == 0


def test_items_gate_accepts_a_bare_string_resume(repo, tmp_path):
    graph, stub, _ = _build(ROUND)
    cfg = _cfg("run-gate-str")
    graph.invoke(_state(repo, tmp_path, gates=["items"]), cfg)
    done = graph.invoke(Command(resume="approve"), cfg)
    assert done["results"][0]["status"] == "done"
    assert stub.call_count == 4


def test_the_items_gate_does_not_re_fire_once_children_exist(repo, tmp_path):
    """A parent replay drives already-spawned children; re-approving the list is noise."""
    graph, stub, _ = _build(ROUND)
    cfg = _cfg("run-gate-once")
    graph.invoke(_state(repo, tmp_path, gates=["items"]), cfg)
    graph.invoke(Command(resume={"decision": "approve"}), cfg)
    again = graph.invoke({"resume_decisions": {}}, cfg)
    assert "__interrupt__" not in again
    assert stub.call_count == 4


# ---------------------------------------------------------------------------
# driving a paused child — the parent must resume it, never restart it
# ---------------------------------------------------------------------------


def test_a_paused_child_without_a_decision_stays_paused(repo, tmp_path):
    graph, stub, saver = _build(ROUND)
    cfg = _cfg("run-hold")
    first = graph.invoke(_state(repo, tmp_path, gates=["investigation"]), cfg)
    row = first["results"][0]
    assert row["status"] == "awaiting_gate"
    assert row["interrupt"]["gate"] == "investigation"
    assert row["interrupt"]["verdict"]["approved"] is True
    assert stub.call_count == 2

    # A replay with no decision must neither resume nor restart the child.
    again = graph.invoke({"resume_decisions": {}}, cfg)
    assert stub.call_count == 2
    assert again["results"][-1]["interrupt"]["gate"] == "investigation"
    assert _child_values(saver, "r1", "i1")["investigation_iteration"] == 1


def test_a_paused_child_is_resumed_not_restarted(repo, tmp_path):
    """Regression: re-invoking a paused thread with input restarts it from START.

    The child pauses at its investigation gate after two runner calls. Resuming it
    through the parent must cost exactly the two remaining calls and leave the
    iteration counters alone — a restart would replay the investigation instead.
    """
    graph, stub, saver = _build(ROUND)
    cfg = _cfg("run-resume")
    paused = graph.invoke(_state(repo, tmp_path, gates=["investigation"]), cfg)
    assert paused["results"][0]["status"] == "awaiting_gate"
    assert stub.call_count == 2
    artifacts_at_gate = list(_child_values(saver, "r1", "i1")["artifacts"])

    done = graph.invoke({"resume_decisions": {"i1": {"decision": "approve"}}}, cfg)
    row = done["results"][-1]
    assert row["status"] == "done"
    assert row["branch"] == "orchestra/r1/i1"
    assert row["interrupt"] is None
    assert stub.call_count == 4, "the child was restarted rather than resumed"

    values = _child_values(saver, "r1", "i1")
    assert values["investigation_iteration"] == 1
    assert values["implementation_iteration"] == 1
    assert values["status"] == "done"
    assert values["artifacts"][:2] == artifacts_at_gate
    assert len(values["artifacts"]) == 4


def test_both_child_gates_are_resumed_one_at_a_time(repo, tmp_path):
    graph, stub, _ = _build(ROUND)
    cfg = _cfg("run-two-gates")
    first = graph.invoke(_state(repo, tmp_path, gates=["investigation", "final"]), cfg)
    assert first["results"][0]["interrupt"]["gate"] == "investigation"

    second = graph.invoke({"resume_decisions": {"i1": {"decision": "approve"}}}, cfg)
    assert second["results"][-1]["interrupt"]["gate"] == "final"
    assert stub.call_count == 4

    third = graph.invoke({"resume_decisions": {"i1": {"decision": "approve"}}}, cfg)
    assert third["results"][-1]["status"] == "done"
    assert stub.call_count == 4


def test_a_decision_is_consumed_once_and_never_replayed(repo, tmp_path):
    """A stale decision must not auto-approve the next gate the child reaches."""
    graph, stub, _ = _build(ROUND)
    cfg = _cfg("run-consume")
    graph.invoke(_state(repo, tmp_path, gates=["investigation", "final"]), cfg)
    second = graph.invoke({"resume_decisions": {"i1": {"decision": "approve"}}}, cfg)
    assert second["resume_decisions"] == {}
    third = graph.invoke({}, cfg)
    assert third["results"][-1]["interrupt"]["gate"] == "final"
    assert stub.call_count == 4


def test_a_finished_child_is_not_re_invoked_on_a_parent_replay(repo, tmp_path):
    graph, stub, _ = _build(ROUND)
    cfg = _cfg("run-finished")
    graph.invoke(_state(repo, tmp_path), cfg)
    assert stub.call_count == 4
    again = graph.invoke({}, cfg)
    assert stub.call_count == 4
    assert again["results"][-1]["status"] == "done"
    assert len(again["results"]) == 2
    assert [r["item_id"] for r in latest_results(again)] == ["i1"]


def test_an_aborted_child_is_left_alone(repo, tmp_path):
    graph, stub, _ = _build(ROUND)
    cfg = _cfg("run-child-abort")
    graph.invoke(_state(repo, tmp_path, gates=["investigation"]), cfg)
    aborted = graph.invoke({"resume_decisions": {"i1": {"decision": "abort"}}}, cfg)
    assert aborted["results"][-1]["status"] == "aborted"
    again = graph.invoke({}, cfg)
    assert again["results"][-1]["status"] == "aborted"
    assert stub.call_count == 2


# ---------------------------------------------------------------------------
# a granted "more" must survive the parent replaying spawn_children
# ---------------------------------------------------------------------------


def test_child_input_never_clobbers_an_extended_max_iterations(repo, tmp_path):
    state = _state(repo, tmp_path, max_iterations=1)
    fresh = _child_input(state, ITEM_A, {})
    assert fresh["max_iterations"] == 1
    granted = _child_input(state, ITEM_A, {"max_iterations": 5})
    assert "max_iterations" not in granted


def test_a_more_grant_survives_a_later_parent_replay(repo, tmp_path):
    """Regression: re-invoking a child with the parent's `max_iterations` undoes a grant.

    The child exhausts its single iteration, the human grants two more, and then the
    child's own invocation dies mid-flight. The parent's next pass has to invoke that
    thread fresh — and must not hand it back the `max_iterations: 1` it started with,
    or the grant is silently revoked and the item is stuck at the same exhausted gate.
    """
    graph, stub, saver = _build([REPORT, REJECT])
    cfg = _cfg("run-more")
    paused = graph.invoke(_state(repo, tmp_path, max_iterations=1), cfg)
    assert paused["results"][0]["interrupt"]["kind"] == "loop_exhausted"
    assert paused["results"][0]["status"] == "blocked"
    assert stub.call_count == 2

    # The grant lands, the child investigates again, then its next call dies.
    stub.responses.append(REPORT)
    with pytest.raises(RunnerError):
        graph.invoke({"resume_decisions": {"i1": {"decision": "more", "extra": 2}}}, cfg)
    mid = _child_values(saver, "r1", "i1")
    assert mid["max_iterations"] == 3
    assert stub.call_count == 3

    stub.responses.extend([REPORT, APPROVE, REPORT, APPROVE])
    done = graph.invoke({}, cfg)
    values = _child_values(saver, "r1", "i1")
    assert values["max_iterations"] == 3, "the parent revoked the granted iterations"
    assert values["investigation_iteration"] == 3
    assert values["status"] == "done"
    assert done["results"][-1]["status"] == "done"


# ---------------------------------------------------------------------------
# one item's failure is not the run's
# ---------------------------------------------------------------------------


class PickyRunner(StubRunner):
    """Dies on the item it is told to hate, scripted for every other one."""

    def __init__(self, responses, boom: str):
        super().__init__(responses=responses)
        self.boom = boom

    def run(
        self, spec, bundle, cwd, *, expect_json=True, log_prefix=None, meta=None
    ) -> RunnerResult:
        if f"Work item: {self.boom}" in bundle.user:
            raise OSError("the CLI died")
        return super().run(spec, bundle, cwd, expect_json=expect_json)


def test_a_failing_item_is_recorded_and_the_next_item_still_runs(repo, tmp_path):
    runner = PickyRunner(ROUND, boom="A")
    graph, _, _ = _build([], runner=runner)
    result = graph.invoke(_state(repo, tmp_path, items=[ITEM_A, ITEM_B]), _cfg("run-fail"))
    first, second = result["results"]
    assert first["item_id"] == "i1"
    assert first["status"] == "failed"
    assert "the CLI died" in first["error"]
    assert second["item_id"] == "i2"
    assert second["status"] == "done"
    assert runner.call_count == 4


def test_a_runaway_child_loop_still_surfaces(repo, tmp_path):
    """StubRunner exhaustion means the graph looped further than the test scripted for."""
    graph, _, _ = _build([REPORT, REJECT])
    with pytest.raises(RunnerError):
        graph.invoke(_state(repo, tmp_path, max_iterations=3), _cfg("run-runaway"))


# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------


def test_registry_rows_appear_when_a_store_is_provided(repo, tmp_path):
    store = Store(tmp_path / "registry.db")
    graph, _, _ = _build(ROUND * 2, store=store)
    graph.invoke(
        _state(repo, tmp_path, items=[ITEM_A, ITEM_B], goal="ship it"),
        _cfg("run-store"),
    )
    run = store.get_run("r1")
    assert run is not None
    assert run["goal"] == "ship it"
    assert run["target_repo"] == str(repo)
    assert run["status"] == "done"

    rows = store.list_items("r1")
    assert [r["item_id"] for r in rows] == ["i1", "i2"]
    assert [r["thread_id"] for r in rows] == ["r1::i1", "r1::i2"]
    assert all(r["status"] == "done" for r in rows)
    assert all(r["branch"] == f"orchestra/r1/{r['item_id']}" for r in rows)


def test_a_paused_run_is_recorded_as_paused(repo, tmp_path):
    store = Store(tmp_path / "registry.db")
    graph, _, _ = _build(ROUND, store=store)
    graph.invoke(_state(repo, tmp_path, gates=["investigation"]), _cfg("run-store-paused"))
    assert store.get_run("r1")["status"] == "paused"
    assert store.list_items("r1")[0]["status"] == "awaiting_gate"


def test_no_store_means_no_registry_file(repo, tmp_path):
    graph, _, _ = _build(ROUND)
    graph.invoke(_state(repo, tmp_path), _cfg("run-nostore"))
    assert not (tmp_path / "registry.db").exists()


def test_goal_run_does_not_redecompose_on_resume(repo, tmp_path):
    """A second parent pass on a goal run must not call the master again (audit bug 1).

    The stub is scripted with a *second* decomposition so the buggy path records a real
    master call rather than dying on an exhausted stub — the assertion has to see the
    bug, not an exception that would also fire for unrelated reasons.
    """
    decompose = {"items": [{"item_id": "i1", "title": "T", "description": "d"}]}
    stub = StubRunner([decompose, REPORT, APPROVE, decompose])
    graph = build_run_graph(checkpointer=InMemorySaver(), runner_factory=lambda spec: stub)
    state = {
        "run_id": "r-goal",
        "start_at": "goal",
        "goal": "do the thing",
        "target_repo": str(repo),
        "base_ref": "main",
        "runs_root": str(tmp_path / "runs"),
        "agent_specs": STUB_SPECS,
        "gates": ["investigation"],  # the child pauses; no more stub responses consumed
        "max_iterations": 3,
    }
    cfg = {"configurable": {"thread_id": "r-goal"}}
    graph.invoke(state, cfg)
    assert stub.call_count == 3  # decompose, investigate, investigation_review

    # Second parent pass (what `orchestra resume` does). Must NOT re-decompose.
    graph.invoke({"resume_decisions": {"i1": {"decision": "abort"}}}, cfg)
    master_calls = [c for c in stub.calls if MASTER_INSTRUCTION in c.bundle.user]
    assert len(master_calls) == 1
    assert stub.call_count == 3  # the abort consumes nothing


def test_normalize_items_carries_skip_flag():
    from orchestra.graph import normalize_items

    items = normalize_items(
        [
            {"title": "hard thing"},
            {"title": "easy thing", "skip_investigation": True},
        ]
    )
    assert items[0]["skip_investigation"] is False
    assert items[1]["skip_investigation"] is True


def test_default_skip_applies_when_an_item_is_silent():
    from orchestra.graph import normalize_items

    items = normalize_items([{"title": "a"}], default_skip=True)
    assert items[0]["skip_investigation"] is True


def test_default_skip_is_false_by_default():
    from orchestra.graph import normalize_items

    assert normalize_items([{"title": "a"}])[0]["skip_investigation"] is False


def test_explicit_item_value_beats_the_run_default():
    from orchestra.graph import normalize_items

    # Skipping a whole run but investigating one item must stay expressible.
    items = normalize_items(
        [{"title": "a", "skip_investigation": False}, {"title": "b"}],
        default_skip=True,
    )
    assert items[0]["skip_investigation"] is False
    assert items[1]["skip_investigation"] is True


def test_explicit_true_survives_a_false_default():
    from orchestra.graph import normalize_items

    items = normalize_items([{"title": "a", "skip_investigation": True}], default_skip=False)
    assert items[0]["skip_investigation"] is True


def test_load_items_accepts_json_file(tmp_path, repo):
    import json

    items_file = tmp_path / "items.json"
    items_file.write_text(
        json.dumps([{"item_id": "e1", "title": "easy", "skip_investigation": True}])
    )
    stub = StubRunner([REPORT, APPROVE])  # implement + code_review only
    graph = build_run_graph(checkpointer=InMemorySaver(), runner_factory=lambda spec: stub)
    state = {
        "run_id": "r-json",
        "start_at": "items",
        "items_file": str(items_file),
        "target_repo": str(repo),
        "base_ref": "main",
        "runs_root": str(tmp_path / "runs"),
        "agent_specs": STUB_SPECS,
        "gates": [],
        "max_iterations": 3,
    }
    result = graph.invoke(state, {"configurable": {"thread_id": "r-json"}})
    rows = latest_results(result)
    assert rows[0]["status"] == "done"
    assert stub.call_count == 2  # investigate/investigation_review never ran


def test_a_crashed_item_is_not_re_driven_by_every_later_pass(repo, tmp_path):
    """A node that raises never commits its state update, so the child's iteration
    counter never advances and max_iterations can never fire. Without a backstop the
    item is re-driven — and re-paid for — on every later pass, forever."""
    from orchestra.graph import build_run_graph

    calls: list[str] = []

    class CrashOnSecondItem(BaseRunner):
        vendor = "stub"

        def build_argv(self, spec, bundle, cwd, tmpdir):
            raise RunnerError("no processes here")

        def run(self, spec, bundle, cwd, *, expect_json=True, log_prefix=None, meta=None):
            calls.append(str(cwd))
            if "i2" in str(cwd):
                raise OSError("disk on fire")
            return RunnerResult(ok=True, raw_stdout="{}", parsed=APPROVE)

    graph = build_run_graph(
        checkpointer=InMemorySaver(), runner_factory=lambda spec: CrashOnSecondItem()
    )
    state = {
        "run_id": "r-crash",
        "start_at": "items",
        "items": [ITEM_A, {"item_id": "i2", "title": "B", "description": "d", "acceptance": []}],
        "target_repo": str(repo),
        "base_ref": "main",
        "runs_root": str(tmp_path / "runs"),
        "agent_specs": STUB_SPECS,
        "gates": ["investigation"],
        "max_iterations": 3,
    }
    cfg = {"configurable": {"thread_id": "r-crash"}}
    graph.invoke(state, cfg)
    after_first = len([c for c in calls if "i2" in c])
    assert after_first >= 1

    # Two more passes answering the *other* item's gate. i2 must not be touched.
    for _ in range(2):
        graph.invoke({"resume_decisions": {"i1": {"decision": "abort"}}}, cfg)
    assert len([c for c in calls if "i2" in c]) == after_first, (
        "the crashed item was re-driven by a pass that was answering a different item"
    )

    rows = {row["item_id"]: row for row in latest_results(graph.get_state(cfg).values)}
    assert rows["i2"]["status"] == "failed"
    assert "disk on fire" in rows["i2"]["error"]


def test_a_decision_clears_a_failed_item_so_it_can_be_retried(repo, tmp_path):
    """Remembering a failure must not make it permanent — sending the item a decision
    is how a human says 'I fixed the cause, try again'."""
    from orchestra.graph import build_run_graph

    attempts: list[int] = []

    class FailsOnce(BaseRunner):
        vendor = "stub"

        def build_argv(self, spec, bundle, cwd, tmpdir):
            raise RunnerError("no processes here")

        def run(self, spec, bundle, cwd, *, expect_json=True, log_prefix=None, meta=None):
            attempts.append(1)
            if len(attempts) == 1:
                raise OSError("transient")
            return RunnerResult(ok=True, raw_stdout="{}", parsed=APPROVE)

    graph = build_run_graph(checkpointer=InMemorySaver(), runner_factory=lambda spec: FailsOnce())
    state = {
        "run_id": "r-retry",
        "start_at": "items",
        "items": [ITEM_A],
        "target_repo": str(repo),
        "base_ref": "main",
        "runs_root": str(tmp_path / "runs"),
        "agent_specs": STUB_SPECS,
        "gates": ["investigation"],
        "max_iterations": 3,
    }
    cfg = {"configurable": {"thread_id": "r-retry"}}
    graph.invoke(state, cfg)
    assert latest_results(graph.get_state(cfg).values)[0]["status"] == "failed"

    graph.invoke({"resume_decisions": {"i1": {"decision": "retry"}}}, cfg)
    assert latest_results(graph.get_state(cfg).values)[0]["status"] != "failed"


def test_run_status_distinguishes_the_ways_a_run_can_end():
    """`all([])` is True, so an empty run used to report success — and so did a run
    every item of which was aborted."""
    from orchestra.graph import _run_status

    def row(status, interrupt=None):
        return {"item_id": "i", "status": status, "interrupt": interrupt}

    assert _run_status([]) == "empty"
    assert _run_status([row("done")]) == "done"
    assert _run_status([row("aborted")]) == "aborted"
    assert _run_status([row("done"), row("aborted")]) == "done"
    assert _run_status([row("failed")]) == "failed"
    assert _run_status([row("done"), row("failed")]) == "failed"
    assert _run_status([row("implementing")]) == "blocked"
    assert _run_status([row("done", {"kind": "gate"})]) == "paused"
