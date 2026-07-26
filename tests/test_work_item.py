from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from orchestra.runners.base import BaseRunner, RecordedCall, RunnerError, StubRunner
from orchestra.runners.claude_code import ClaudeRunner
from orchestra.runners.codex import CodexRunner
from orchestra.runners.cursor import CursorRunner
from orchestra.schemas import AgentSpec, RunnerResult
from orchestra.store import Store
from orchestra.work_item import RUNNERS, _default_runner_factory, build_work_item_graph

APPROVE = {"approved": True, "confidence": "high", "rationale": "ok"}
REJECT = {
    "approved": False,
    "confidence": "high",
    "blocking": [{"what": "cites a line that does not exist", "where": "a.py:1", "why": "y"}],
    "rationale": "no",
}
REPORT = {"path": "out.md", "summary": "did the thing", "confidence": "high"}

# Each role's rendered task section carries a phrase no other role's does, so a
# RecordedCall can be attributed to a role without the runner being told which it is.
_ROLE_MARKERS = {
    "investigate": "Report your investigation as markdown",
    "investigation_review": "Read the investigation at",
    "implement": "Approved investigation (implement this)",
    "code_review": "Diff under review:",
}


def role_of(call: RecordedCall) -> str:
    roles = [role for role, marker in _ROLE_MARKERS.items() if marker in call.bundle.user]
    assert len(roles) == 1, f"ambiguous prompt, matched {roles}"
    return roles[0]


class ScriptedRunner(BaseRunner):
    """StubRunner always succeeds; this one can also return `ok=False` results."""

    vendor = "stub"

    def __init__(self, results: list):
        self.results = list(results)
        self.calls: list[RecordedCall] = []

    @property
    def call_count(self) -> int:
        return len(self.calls)

    def build_argv(self, spec, bundle, cwd, tmpdir):
        raise RunnerError("ScriptedRunner does not spawn processes")

    def run(
        self, spec, bundle, cwd, *, expect_json=True, log_prefix=None, meta=None
    ) -> RunnerResult:
        if not self.results:
            raise RunnerError("ScriptedRunner exhausted — the graph looped further than scripted")
        self.calls.append(RecordedCall(spec=spec, bundle=bundle, cwd=Path(cwd)))
        nxt = self.results.pop(0)
        if isinstance(nxt, RunnerResult):
            return nxt
        return RunnerResult(ok=True, raw_stdout=json.dumps(nxt), parsed=nxt)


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


def _state(repo, tmp_path, **over):
    base = {
        "run_id": "r1",
        "item": {"item_id": "i1", "title": "T", "description": "d", "acceptance": []},
        "target_repo": str(repo),
        "base_ref": "main",
        "runs_root": str(tmp_path / "runs"),
        "agent_specs": {
            r: {"vendor": "stub"}
            for r in ("investigate", "investigation_review", "implement", "code_review")
        },
        "prompt_overrides": {},
        "gates": [],
        "max_iterations": 3,
    }
    base.update(over)
    return base


def _graph(responses, store=None):
    stub = StubRunner(responses=responses)
    graph = build_work_item_graph(
        checkpointer=InMemorySaver(), runner_factory=lambda spec: stub, store=store
    )
    return graph, stub


def _item_dir(tmp_path):
    return tmp_path / "runs" / "r1" / "i1"


def _paths(result):
    return [a["path"] for a in result["artifacts"]]


def _names(result):
    return [Path(p).name for p in _paths(result)]


# ---------------------------------------------------------------------------
# runner selection
# ---------------------------------------------------------------------------


def test_runners_map_covers_the_implemented_vendors_only():
    assert dict(RUNNERS) == {
        "claude": ClaudeRunner,
        "codex": CodexRunner,
        "cursor": CursorRunner,
    }


def test_default_runner_factory_builds_the_matching_runner():
    assert isinstance(_default_runner_factory(AgentSpec(vendor="claude")), ClaudeRunner)
    assert isinstance(_default_runner_factory(AgentSpec(vendor="codex")), CodexRunner)


def test_default_runner_factory_builds_the_cursor_runner():
    assert isinstance(_default_runner_factory(AgentSpec(vendor="cursor")), CursorRunner)


def test_default_runner_factory_rejects_an_unimplemented_vendor():
    # model_construct skips validation: Vendor has no unimplemented member left, so the
    # only way to reach the factory's error path is to bypass the Literal.
    with pytest.raises(ValueError, match="nope"):
        _default_runner_factory(AgentSpec.model_construct(vendor="nope"))


# ---------------------------------------------------------------------------
# happy path
# ---------------------------------------------------------------------------


def test_happy_path_runs_both_loops_once(repo, tmp_path):
    graph, stub = _graph([REPORT, APPROVE, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t1"}}
    result = graph.invoke(_state(repo, tmp_path), cfg)
    assert result["status"] == "done"
    assert result["phase"] == "done"
    assert result["investigation_iteration"] == 1
    assert result["implementation_iteration"] == 1
    assert stub.call_count == 4


def test_happy_path_calls_each_role_once_in_order(repo, tmp_path):
    graph, stub = _graph([REPORT, APPROVE, REPORT, APPROVE])
    graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "t1b"}})
    assert [role_of(c) for c in stub.calls] == [
        "investigate",
        "investigation_review",
        "implement",
        "code_review",
    ]


def test_agents_run_inside_the_worktree_not_the_target_repo(repo, tmp_path):
    graph, stub = _graph([REPORT, APPROVE, REPORT, APPROVE])
    result = graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "t1c"}})
    assert result["branch"] == "orchestra/r1/i1"
    assert all(str(c.cwd) == result["worktree_path"] for c in stub.calls)
    assert Path(result["worktree_path"], "a.txt").read_text() == "hello\n"


def test_happy_path_writes_versioned_artifacts(repo, tmp_path):
    graph, _ = _graph([REPORT, APPROVE, REPORT, APPROVE])
    result = graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "t1d"}})
    assert _names(result) == [
        "investigation.v1.md",
        "review.v1.json",
        "diff.v1.patch",
        "code_review.v1.json",
    ]
    # The two verdict files and the diff are written by the graph itself.
    d = _item_dir(tmp_path)
    assert json.loads((d / "review.v1.json").read_text())["approved"] is True
    assert json.loads((d / "code_review.v1.json").read_text())["approved"] is True
    assert (d / "diff.v1.patch").exists()


def test_first_round_prompts_carry_no_prior_verdict(repo, tmp_path):
    graph, stub = _graph([REPORT, APPROVE, REPORT, APPROVE])
    graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "t1e"}})
    # An approving verdict must never be replayed to the next role as a rejection.
    assert "rejected your previous" not in stub.calls[2].bundle.user
    assert "previously raised these blocking items" not in stub.calls[3].bundle.user


# ---------------------------------------------------------------------------
# investigation loop
# ---------------------------------------------------------------------------


def test_rejected_investigation_loops_then_converges(repo, tmp_path):
    graph, stub = _graph([REPORT, REJECT, REPORT, APPROVE, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t2"}}
    result = graph.invoke(_state(repo, tmp_path), cfg)
    assert result["investigation_iteration"] == 2
    assert result["implementation_iteration"] == 1
    assert result["status"] == "done"
    assert [role_of(c) for c in stub.calls] == [
        "investigate",
        "investigation_review",
        "investigate",
        "investigation_review",
        "implement",
        "code_review",
    ]


def test_second_investigation_prompt_replays_the_blocking_items(repo, tmp_path):
    graph, stub = _graph([REPORT, REJECT, REPORT, APPROVE, REPORT, APPROVE])
    graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "t2b"}})
    retry = stub.calls[2].bundle.user
    assert "cites a line that does not exist" in retry
    assert "Iteration: 2" in retry


def test_implementation_reads_the_approved_investigation_version(repo, tmp_path):
    graph, stub = _graph([REPORT, REJECT, REPORT, APPROVE, REPORT, APPROVE])
    graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "t2c"}})
    implement_prompt = stub.calls[4].bundle.user
    code_review_prompt = stub.calls[5].bundle.user
    assert "investigation.v2.md" in implement_prompt
    assert "investigation.v1.md" not in implement_prompt
    assert "investigation.v2.md" in code_review_prompt
    assert "diff.v1.patch" in code_review_prompt


def test_artifacts_accumulate_across_iterations(repo, tmp_path):
    graph, _ = _graph([REPORT, REJECT, REPORT, APPROVE, REPORT, APPROVE])
    result = graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "t2d"}})
    assert _names(result) == [
        "investigation.v1.md",
        "review.v1.json",
        "investigation.v2.md",
        "review.v2.json",
        "diff.v1.patch",
        "code_review.v1.json",
    ]
    d = _item_dir(tmp_path)
    assert json.loads((d / "review.v1.json").read_text())["approved"] is False
    assert json.loads((d / "review.v2.json").read_text())["approved"] is True


# ---------------------------------------------------------------------------
# implementation loop
# ---------------------------------------------------------------------------


def test_rejected_implementation_loops_then_converges(repo, tmp_path):
    graph, stub = _graph([REPORT, APPROVE, REPORT, REJECT, REPORT, APPROVE])
    result = graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "t3a"}})
    assert result["implementation_iteration"] == 2
    assert result["investigation_iteration"] == 1
    assert result["status"] == "done"
    assert [role_of(c) for c in stub.calls][-2:] == ["implement", "code_review"]
    assert _names(result)[-4:] == [
        "diff.v1.patch",
        "code_review.v1.json",
        "diff.v2.patch",
        "code_review.v2.json",
    ]
    assert "cites a line that does not exist" in stub.calls[4].bundle.user


class WritingRunner(ScriptedRunner):
    """Leaves an uncommitted file in the worktree when asked to implement."""

    def run(
        self, spec, bundle, cwd, *, expect_json=True, log_prefix=None, meta=None
    ) -> RunnerResult:
        if _ROLE_MARKERS["implement"] in bundle.user:
            Path(cwd, "new_file.py").write_text("print('x')\n")
        return super().run(spec, bundle, cwd, expect_json=expect_json)


def test_diff_is_captured_from_the_worktree(repo, tmp_path):
    runner = WritingRunner([REPORT, APPROVE, REPORT, APPROVE])
    graph = build_work_item_graph(checkpointer=InMemorySaver(), runner_factory=lambda spec: runner)
    graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "t3b"}})
    diff = _item_dir(tmp_path).joinpath("diff.v1.patch").read_text()
    assert "new_file.py" in diff
    assert "print('x')" in diff


# ---------------------------------------------------------------------------
# runner failures never kill the run
# ---------------------------------------------------------------------------


def test_failed_reviewer_call_becomes_a_blocking_verdict(repo, tmp_path):
    failure = RunnerResult(ok=False, raw_stdout="", error="exit 1: boom", exit_code=1)
    runner = ScriptedRunner([REPORT, failure, REPORT, APPROVE, REPORT, APPROVE])
    graph = build_work_item_graph(checkpointer=InMemorySaver(), runner_factory=lambda spec: runner)
    result = graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "t4a"}})
    assert result["status"] == "done"
    assert result["investigation_iteration"] == 2
    first_verdict = json.loads(_item_dir(tmp_path).joinpath("review.v1.json").read_text())
    assert first_verdict["approved"] is False
    assert "boom" in json.dumps(first_verdict)
    assert result["artifacts"][1]["ok"] is False


def test_unparseable_verdict_becomes_a_blocking_verdict(repo, tmp_path):
    nonsense = RunnerResult(ok=True, raw_stdout="{}", parsed={"totally": "wrong"})
    runner = ScriptedRunner([REPORT, nonsense, REPORT, APPROVE, REPORT, APPROVE])
    graph = build_work_item_graph(checkpointer=InMemorySaver(), runner_factory=lambda spec: runner)
    result = graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "t4b"}})
    assert result["status"] == "done"
    assert result["investigation_iteration"] == 2


# ---------------------------------------------------------------------------
# loop exhaustion
# ---------------------------------------------------------------------------


def test_loop_exhaustion_interrupts_instead_of_proceeding(repo, tmp_path):
    graph, stub = _graph([REPORT, REJECT] * 3)
    cfg = {"configurable": {"thread_id": "t5a"}}
    result = graph.invoke(_state(repo, tmp_path, max_iterations=3), cfg)
    assert "__interrupt__" in result
    payload = result["__interrupt__"][0].value
    assert payload["kind"] == "loop_exhausted"
    assert payload["phase"] == "investigation"
    assert payload["iterations"] == 3
    assert set(payload["options"]) == {"accept", "more", "abort"}
    assert result["status"] == "blocked"
    assert stub.call_count == 6


def test_implementation_exhaustion_interrupts(repo, tmp_path):
    graph, _ = _graph([REPORT, APPROVE] + [REPORT, REJECT] * 2)
    cfg = {"configurable": {"thread_id": "t5b"}}
    result = graph.invoke(_state(repo, tmp_path, max_iterations=2), cfg)
    payload = result["__interrupt__"][0].value
    assert payload["kind"] == "loop_exhausted"
    assert payload["phase"] == "implementation"
    assert payload["iterations"] == 2


def test_more_at_an_exhausted_loop_grants_further_iterations(repo, tmp_path):
    graph, stub = _graph([REPORT, REJECT, REPORT, APPROVE, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t5c"}}
    paused = graph.invoke(_state(repo, tmp_path, max_iterations=1), cfg)
    assert paused["__interrupt__"][0].value["kind"] == "loop_exhausted"
    assert stub.call_count == 2

    done = graph.invoke(Command(resume={"decision": "more", "extra": 2}), cfg)
    assert done["max_iterations"] == 3
    assert done["investigation_iteration"] == 2
    assert done["status"] == "done"
    assert stub.call_count == 6


def test_accept_at_an_exhausted_loop_proceeds_to_implementation(repo, tmp_path):
    graph, stub = _graph([REPORT, REJECT, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t5d"}}
    graph.invoke(_state(repo, tmp_path, max_iterations=1), cfg)
    done = graph.invoke(Command(resume={"decision": "accept"}), cfg)
    assert done["status"] == "done"
    assert done["investigation_iteration"] == 1
    assert done["implementation_iteration"] == 1
    assert [role_of(c) for c in stub.calls][-2:] == ["implement", "code_review"]


def test_abort_at_an_exhausted_loop_ends_the_item(repo, tmp_path):
    graph, stub = _graph([REPORT, REJECT])
    cfg = {"configurable": {"thread_id": "t5e"}}
    graph.invoke(_state(repo, tmp_path, max_iterations=1), cfg)
    result = graph.invoke(Command(resume={"decision": "abort"}), cfg)
    assert result["status"] == "aborted"
    assert stub.call_count == 2


# ---------------------------------------------------------------------------
# gates
# ---------------------------------------------------------------------------


def test_investigation_gate_pauses_and_resumes(repo, tmp_path):
    graph, stub = _graph([REPORT, APPROVE, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t6a"}}
    paused = graph.invoke(_state(repo, tmp_path, gates=["investigation"]), cfg)
    assert "__interrupt__" in paused
    payload = paused["__interrupt__"][0].value
    assert payload["kind"] == "gate"
    assert payload["gate"] == "investigation"
    assert payload["verdict"]["approved"] is True
    assert len(payload["artifacts"]) == 2
    assert paused["status"] == "awaiting_gate"
    assert stub.call_count == 2

    done = graph.invoke(Command(resume={"decision": "approve"}), cfg)
    assert done["status"] == "done"
    assert stub.call_count == 4


def test_final_gate_pauses_and_resumes(repo, tmp_path):
    graph, stub = _graph([REPORT, APPROVE, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t6b"}}
    paused = graph.invoke(_state(repo, tmp_path, gates=["final"]), cfg)
    payload = paused["__interrupt__"][0].value
    assert payload["gate"] == "final"
    assert payload["branch"] == "orchestra/r1/i1"
    assert stub.call_count == 4

    done = graph.invoke(Command(resume={"decision": "approve"}), cfg)
    assert done["status"] == "done"
    assert done["phase"] == "done"
    assert stub.call_count == 4


def test_both_gates_pause_in_sequence(repo, tmp_path):
    graph, stub = _graph([REPORT, APPROVE, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t6c"}}
    first = graph.invoke(_state(repo, tmp_path, gates=["investigation", "final"]), cfg)
    assert first["__interrupt__"][0].value["gate"] == "investigation"
    second = graph.invoke(Command(resume={"decision": "approve"}), cfg)
    assert second["__interrupt__"][0].value["gate"] == "final"
    assert stub.call_count == 4
    done = graph.invoke(Command(resume={"decision": "approve"}), cfg)
    assert done["status"] == "done"
    assert stub.call_count == 4


def test_gate_abort_stops_the_item(repo, tmp_path):
    graph, stub = _graph([REPORT, APPROVE, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t6d"}}
    graph.invoke(_state(repo, tmp_path, gates=["investigation"]), cfg)
    result = graph.invoke(Command(resume={"decision": "abort"}), cfg)
    assert result["status"] == "aborted"
    assert stub.call_count == 2


def test_final_gate_abort_stops_the_item(repo, tmp_path):
    graph, _ = _graph([REPORT, APPROVE, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t6e"}}
    graph.invoke(_state(repo, tmp_path, gates=["final"]), cfg)
    result = graph.invoke(Command(resume={"decision": "abort"}), cfg)
    assert result["status"] == "aborted"
    assert result["phase"] != "done"


# ---------------------------------------------------------------------------
# resume must not double-execute
# ---------------------------------------------------------------------------


def test_resuming_a_gate_reruns_only_the_gate_node(repo, tmp_path):
    graph, stub = _graph([REPORT, APPROVE, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t7a"}}
    paused = graph.invoke(_state(repo, tmp_path, gates=["investigation"]), cfg)
    assert stub.call_count == 2
    before = list(paused["artifacts"])

    done = graph.invoke(Command(resume={"decision": "approve"}), cfg)
    # Two more calls, not five: setup/investigate/investigation_review did not re-run.
    assert stub.call_count == 4
    assert done["artifacts"][:2] == before
    assert len(done["artifacts"]) == 4
    assert len(_names(done)) == len(set(_names(done)))
    assert done["investigation_iteration"] == 1


def test_reinvoking_at_a_gate_replays_setup_worktree_harmlessly(repo, tmp_path):
    """The parent graph re-invokes a child thread with its initial input on replay.

    LangGraph then restarts the child from START, so `setup_worktree` genuinely re-runs.
    It must not reset the counters, lose the verdict, or disturb the worktree — and the
    graph must land back on the same gate rather than re-running the investigation.
    """
    graph, stub = _graph([REPORT, APPROVE, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t7b"}}
    initial = _state(repo, tmp_path, gates=["investigation"])
    paused = graph.invoke(initial, cfg)
    assert stub.call_count == 2

    # An agent's in-progress work lives in the worktree; re-running setup must keep it.
    sentinel = Path(paused["worktree_path"], "agent_work.txt")
    sentinel.write_text("half-finished\n")

    again = graph.invoke(initial, cfg)
    assert stub.call_count == 2, "setup_worktree replay re-ran the investigation"
    assert again["__interrupt__"][0].value["gate"] == "investigation"
    assert again["investigation_iteration"] == 1
    assert again["last_verdict"]["approved"] is True
    assert again["artifacts"] == paused["artifacts"]
    assert sentinel.read_text() == "half-finished\n"

    done = graph.invoke(Command(resume={"decision": "approve"}), cfg)
    assert done["status"] == "done"
    assert stub.call_count == 4
    assert len(done["artifacts"]) == 4


def test_reinvoking_a_finished_item_does_nothing(repo, tmp_path):
    graph, stub = _graph([REPORT, APPROVE, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t7c"}}
    initial = _state(repo, tmp_path)
    done = graph.invoke(initial, cfg)
    again = graph.invoke(initial, cfg)
    assert stub.call_count == 4
    assert again["status"] == "done"
    assert again["artifacts"] == done["artifacts"]


def test_reinvoking_at_an_exhausted_loop_returns_to_the_same_interrupt(repo, tmp_path):
    graph, stub = _graph([REPORT, REJECT])
    cfg = {"configurable": {"thread_id": "t7d"}}
    initial = _state(repo, tmp_path, max_iterations=1)
    graph.invoke(initial, cfg)
    again = graph.invoke(initial, cfg)
    assert stub.call_count == 2
    assert again["__interrupt__"][0].value["kind"] == "loop_exhausted"


# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------


def test_no_store_means_no_registry_writes(repo, tmp_path):
    graph, _ = _graph([REPORT, APPROVE, REPORT, APPROVE])
    graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "t8a"}})
    # Nothing to assert but that it ran without a store; the other tests cover behaviour.
    assert not (tmp_path / "registry.db").exists()


def test_store_receives_one_upserted_row_per_item(repo, tmp_path):
    store = Store(tmp_path / "registry.db")
    graph, _ = _graph([REPORT, APPROVE, REPORT, APPROVE], store=store)
    cfg = {"configurable": {"thread_id": "t8b"}}
    result = graph.invoke(_state(repo, tmp_path), cfg)

    rows = store.list_items("r1")
    assert len(rows) == 1
    row = rows[0]
    assert row["item_id"] == "i1"
    assert row["thread_id"] == "t8b"
    assert row["title"] == "T"
    assert row["description"] == "d"
    assert row["status"] == "done"
    assert row["phase"] == "done"
    assert row["iteration"] == 1
    assert row["branch"] == "orchestra/r1/i1"
    assert row["worktree_path"] == result["worktree_path"]
    assert [a["path"] for a in row["artifacts"]] == _paths(result)
    assert row["last_verdict"]["approved"] is True


def test_store_tracks_the_item_through_a_gate_without_duplicating_it(repo, tmp_path):
    store = Store(tmp_path / "registry.db")
    graph, _ = _graph([REPORT, APPROVE, REPORT, APPROVE], store=store)
    cfg = {"configurable": {"thread_id": "t8c"}}
    graph.invoke(_state(repo, tmp_path, gates=["investigation"]), cfg)

    paused_row = store.list_items("r1")[0]
    assert paused_row["status"] == "awaiting_gate"
    assert paused_row["phase"] == "investigation"

    graph.invoke(Command(resume={"decision": "abort"}), cfg)
    rows = store.list_items("r1")
    assert len(rows) == 1
    assert rows[0]["status"] == "aborted"


def test_orchestrator_writes_producer_reports_to_disk(repo, tmp_path):
    """The producer's stdout IS the artifact — the agent never writes it.

    Regression: `investigate` runs read-only (`--permission-mode plan` for Claude,
    `--sandbox read-only` for Codex), which forbids file creation. The prompt used to tell
    it to write investigation.vN.md itself, so the file never appeared and the reviewer
    rejected every round for a missing investigation until the loop exhausted. Caught by a
    real end-to-end run, not by any unit test — hence this one.
    """
    runner = ScriptedRunner(
        [
            RunnerResult(ok=True, raw_stdout="# Problem\ngreet() has no docstring.\n"),
            APPROVE,
            RunnerResult(ok=True, raw_stdout="Added the docstring.\n"),
            APPROVE,
        ]
    )
    graph = build_work_item_graph(checkpointer=InMemorySaver(), runner_factory=lambda _s: runner)
    graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "artifacts"}})

    item_dir = tmp_path / "runs" / "r1" / "i1"
    investigation = item_dir / "investigation.v1.md"
    implementation = item_dir / "implementation.v1.md"

    assert investigation.exists(), "the orchestrator must persist the investigation itself"
    assert "greet() has no docstring" in investigation.read_text()
    assert implementation.exists()
    assert "Added the docstring." in implementation.read_text()


def test_producers_are_not_asked_for_json(repo, tmp_path):
    """Producers emit prose; requiring JSON of them would fail every read-only role."""
    seen = []

    class Recorder(ScriptedRunner):
        def run(self, spec, bundle, cwd, *, expect_json=True, log_prefix=None, meta=None):
            seen.append(expect_json)
            return super().run(spec, bundle, cwd, expect_json=expect_json)

    runner = Recorder(
        [
            RunnerResult(ok=True, raw_stdout="report"),
            APPROVE,
            RunnerResult(ok=True, raw_stdout="report"),
            APPROVE,
        ]
    )
    graph = build_work_item_graph(checkpointer=InMemorySaver(), runner_factory=lambda _s: runner)
    graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "expectjson"}})

    # investigate, investigation_review, implement, code_review
    assert seen == [False, True, False, True]


# ---------------------------------------------------------------------------
# kill seam: a deliberately killed agent pauses with retry / skip / abort
# ---------------------------------------------------------------------------


def _control_file(tmp_path, run_id="r1", item_id="i1"):
    d = tmp_path / "runs" / run_id / item_id
    d.mkdir(parents=True, exist_ok=True)
    return d / "control.json"


KILLED = {"__error__": "terminated by user"}


def test_killed_investigate_pauses_with_retry_skip_abort(repo, tmp_path):
    """A deliberate kill (control marker + failed call) pauses instead of looping."""
    _control_file(tmp_path).write_text('{"action": "interrupt"}')
    graph, stub = _graph([KILLED, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t-kill"}}
    result = graph.invoke(_state(repo, tmp_path, gates=["investigation"]), cfg)

    pending = result["__interrupt__"][0].value
    assert pending["kind"] == "killed"
    assert pending["phase"] == "investigation"
    assert pending["options"] == ["retry", "skip", "abort"]
    assert not _control_file(tmp_path).exists(), "the marker must be consumed"

    # retry runs investigate again and the loop proceeds normally
    graph.invoke(Command(resume={"decision": "retry"}), cfg)
    values = graph.get_state(cfg).values
    assert values["investigation_iteration"] == 2
    assert values["interrupted"] is False
    assert stub.call_count == 3


def test_ordinary_failure_without_marker_still_just_loops(repo, tmp_path):
    """No marker → a failed call stays a rejecting-verdict iteration (Decision 10)."""
    graph, stub = _graph([REPORT, {"__error__": "codex fell over"}, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t-fail"}}
    result = graph.invoke(_state(repo, tmp_path, gates=["investigation"]), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate"  # not "killed"
    values = graph.get_state(cfg).values
    assert values["investigation_iteration"] == 2  # it looped, it did not pause
    assert not values.get("interrupted")


def test_marker_survives_successful_calls(repo, tmp_path):
    """Only a *failed* call consumes the marker, so a kill lands on the stage it hit."""
    _control_file(tmp_path).write_text('{"action": "interrupt"}')
    graph, _ = _graph([REPORT, APPROVE, KILLED])
    cfg = {"configurable": {"thread_id": "t-survive"}}
    graph.invoke(_state(repo, tmp_path), cfg)  # gates=[] → investigation flows to implement
    pending = graph.get_state(cfg).tasks[0].interrupts[0].value
    assert pending["kind"] == "killed"
    assert pending["phase"] == "implementation"


def test_killed_implement_skip_advances(repo, tmp_path):
    _control_file(tmp_path).write_text('{"action": "interrupt"}')
    graph, _ = _graph([REPORT, APPROVE, KILLED])
    cfg = {"configurable": {"thread_id": "t-skip"}}
    graph.invoke(_state(repo, tmp_path), cfg)
    graph.invoke(Command(resume={"decision": "skip"}), cfg)
    values = graph.get_state(cfg).values
    assert values["status"] == "done"  # gates=[] → skip goes straight to finalize
    assert values["interrupted"] is False


def test_killed_abort_ends_the_item(repo, tmp_path):
    _control_file(tmp_path).write_text('{"action": "interrupt"}')
    graph, _ = _graph([KILLED])
    cfg = {"configurable": {"thread_id": "t-abort"}}
    graph.invoke(_state(repo, tmp_path), cfg)
    graph.invoke(Command(resume={"decision": "abort"}), cfg)
    assert graph.get_state(cfg).values["status"] == "aborted"


def test_killed_skip_at_investigation_honours_the_gate(repo, tmp_path):
    """skip must not smuggle an unreviewed investigation past a configured gate."""
    _control_file(tmp_path).write_text('{"action": "interrupt"}')
    graph, _ = _graph([KILLED])
    cfg = {"configurable": {"thread_id": "t-skipgate"}}
    graph.invoke(_state(repo, tmp_path, gates=["investigation"]), cfg)
    graph.invoke(Command(resume={"decision": "skip"}), cfg)
    pending = graph.get_state(cfg).tasks[0].interrupts[0].value
    assert pending["kind"] == "gate" and pending["gate"] == "investigation"


def test_reinvoking_a_killed_thread_returns_to_the_pause(repo, tmp_path):
    """L2: re-invoking with input restarts from START — it must not re-run the agent."""
    _control_file(tmp_path).write_text('{"action": "interrupt"}')
    graph, stub = _graph([KILLED])
    cfg = {"configurable": {"thread_id": "t-reentry"}}
    state = _state(repo, tmp_path)
    graph.invoke(state, cfg)
    result = graph.invoke(state, cfg)  # what a parent pass does to a non-paused child
    assert result["__interrupt__"][0].value["kind"] == "killed"
    assert stub.call_count == 1, "the killed stage must not be replayed silently"


def test_skip_investigation_goes_straight_to_implement(repo, tmp_path):
    graph, _ = _graph([REPORT, APPROVE])  # implement, code_review — nothing else
    state = _state(repo, tmp_path)
    state["item"]["skip_investigation"] = True
    cfg = {"configurable": {"thread_id": "t-skipinv"}}
    graph.invoke(state, cfg)
    values = graph.get_state(cfg).values
    assert values["status"] == "done"
    assert values.get("investigation_iteration", 0) == 0
    assert values["implementation_iteration"] == 1


def test_skip_investigation_rerun_does_not_restart_implementation(repo, tmp_path):
    """L2: re-invoking a skipping item mid-implementation must not send it back to v1."""
    graph, stub = _graph([REPORT, REJECT, REPORT, APPROVE])
    state = _state(repo, tmp_path, max_iterations=1)
    state["item"]["skip_investigation"] = True
    cfg = {"configurable": {"thread_id": "t-skipinv-rerun"}}
    graph.invoke(state, cfg)  # implement v1, rejected, iterations spent → pause
    pending = graph.get_state(cfg).tasks[0].interrupts[0].value
    assert pending["kind"] == "loop_exhausted"

    graph.invoke(state, cfg)  # a parent pass re-invoking from START
    values = graph.get_state(cfg).values
    assert values["implementation_iteration"] == 1, "the implementation was replayed"
    assert stub.call_count == 2


def test_orphaned_marker_does_not_hijack_a_later_failure(repo, tmp_path):
    """A kill whose agent finished first leaves a marker behind. It must not turn some
    later, unrelated timeout into a deliberate-kill pause."""
    _control_file(tmp_path).write_text(
        json.dumps({"action": "interrupt", "role": "investigate", "iteration": 1})
    )
    # investigate v1 succeeds (the kill lost the race), then code_review times out.
    graph, _ = _graph([REPORT, APPROVE, REPORT, {"__error__": "timeout after 1200s"}])
    cfg = {"configurable": {"thread_id": "t-orphan"}}
    result = graph.invoke(_state(repo, tmp_path, max_iterations=1), cfg)
    pending = result["__interrupt__"][0].value
    assert pending["kind"] == "loop_exhausted", "an ordinary timeout was reported as a kill"
    assert pending["phase"] == "implementation"


def test_marker_naming_this_invocation_still_pauses(repo, tmp_path):
    """The scoping must not break the case it exists for."""
    _control_file(tmp_path).write_text(
        json.dumps({"action": "interrupt", "role": "investigate", "iteration": 1})
    )
    graph, _ = _graph([KILLED])
    cfg = {"configurable": {"thread_id": "t-scoped"}}
    result = graph.invoke(_state(repo, tmp_path), cfg)
    assert result["__interrupt__"][0].value["kind"] == "killed"


def test_finalize_commits_the_work_onto_the_branch(repo, tmp_path):
    """Otherwise the branch tip is still base_ref, `git merge` is a no-op, and
    `orchestra rm` destroys the change while claiming the branch preserves it."""

    class WritesCode(BaseRunner):
        """Unlike StubRunner, this one edits the worktree — as a real agent does."""

        vendor = "stub"

        def __init__(self, responses):
            self.responses = list(responses)

        def build_argv(self, spec, bundle, cwd, tmpdir):
            raise RunnerError("no processes here")

        def run(self, spec, bundle, cwd, *, expect_json=True, log_prefix=None, meta=None):
            (Path(cwd) / "feature.py").write_text("def feature():\n    return 1\n")
            payload = self.responses.pop(0)
            return RunnerResult(ok=True, raw_stdout=json.dumps(payload), parsed=payload)

    runner = WritesCode([REPORT, APPROVE, REPORT, APPROVE])
    graph = build_work_item_graph(checkpointer=InMemorySaver(), runner_factory=lambda spec: runner)
    cfg = {"configurable": {"thread_id": "t-commit"}}
    graph.invoke(_state(repo, tmp_path), cfg)
    values = graph.get_state(cfg).values
    assert values["status"] == "done"

    wt = Path(values["worktree_path"])
    assert not subprocess.run(
        ["git", "status", "--porcelain"], cwd=wt, capture_output=True, text=True
    ).stdout.strip(), "finalize left the agent's work uncommitted"
    subject = subprocess.run(
        ["git", "log", "-1", "--format=%s"], cwd=wt, capture_output=True, text=True
    ).stdout.strip()
    assert "i1" in subject
    names = subprocess.run(
        ["git", "show", "--name-only", "--format=", "HEAD"], cwd=wt, capture_output=True, text=True
    ).stdout.split()
    assert "feature.py" in names, "the change is not on the branch"


# ---------------------------------------------------------------------------
# the notes channel
# ---------------------------------------------------------------------------


def _notes_file(tmp_path):
    return _item_dir(tmp_path) / "worktree" / "local" / "dev_notes.md"


def test_the_notes_file_exists_before_the_first_implement_call(repo, tmp_path):
    """The orchestrator creates it so neither agent has to handle "does it exist yet"."""
    seen: list[bool] = []

    class Watcher(BaseRunner):
        vendor = "stub"

        def build_argv(self, spec, bundle, cwd, tmpdir):
            raise RunnerError("no processes")

        def run(self, spec, bundle, cwd, *, expect_json=True, log_prefix=None, meta=None):
            if "Approved investigation (implement this)" in bundle.user:
                seen.append(_notes_file(tmp_path).exists())
            payload = APPROVE if expect_json else REPORT
            return RunnerResult(ok=True, raw_stdout=json.dumps(payload), parsed=payload)

    graph = build_work_item_graph(
        checkpointer=InMemorySaver(), runner_factory=lambda spec: Watcher()
    )
    graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "t-notes-exists"}})
    assert seen == [True], "implement was called before the notes file existed"
    assert _notes_file(tmp_path).read_text().startswith("# Dev notes")


def test_both_loop_roles_are_told_where_the_notes_live(repo, tmp_path):
    """The channel is worthless if only one end knows the path."""
    graph, stub = _graph([REPORT, APPROVE, REPORT, APPROVE])
    graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "t-notes-ctx"}})
    expected = str(_notes_file(tmp_path))
    for role in ("implement", "code_review"):
        (call,) = [c for c in stub.calls if role_of(c) == role]
        assert expected in call.bundle.user, f"{role} was not given the notes path"


def test_the_notes_file_survives_a_rejection_round(repo, tmp_path):
    """Both voices accumulate across the loop. A create that did not check first would
    erase the exchange at the top of every round — the one thing the channel is for."""
    scripted = [REPORT, APPROVE, REPORT, REJECT, REPORT, APPROVE]

    class Scribbler(BaseRunner):
        """Stands in for the agents: writes a note the first time it implements."""

        vendor = "stub"

        def build_argv(self, spec, bundle, cwd, tmpdir):
            raise RunnerError("no processes")

        def run(self, spec, bundle, cwd, *, expect_json=True, log_prefix=None, meta=None):
            payload = scripted.pop(0)
            if "Approved investigation (implement this)" in bundle.user:
                notes = _notes_file(tmp_path)
                notes.write_text(notes.read_text() + "\n- unsure about the retry path\n")
            return RunnerResult(ok=True, raw_stdout=json.dumps(payload), parsed=payload)

    graph = build_work_item_graph(
        checkpointer=InMemorySaver(), runner_factory=lambda spec: Scribbler()
    )
    graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "t-notes-survives"}})
    assert not scripted, "the loop did not reach its second implementation round"
    assert _notes_file(tmp_path).read_text().count("unsure about the retry path") == 2


# ---------------------------------------------------------------------------
# review depth
# ---------------------------------------------------------------------------


def _review_effort(stub) -> object:
    (call,) = [c for c in stub.calls if role_of(c) == "code_review"]
    return call.spec.effort


def test_a_small_diff_gets_a_shallow_review(repo, tmp_path):
    """The point of the whole exercise: a one-line fix must not buy the same review as a
    thousand-line change."""
    graph, stub = _graph([REPORT, APPROVE, REPORT, APPROVE])
    graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "t-depth-small"}})
    assert _review_effort(stub) == "low"


def test_a_large_diff_gets_the_default_rung(repo, tmp_path):
    scripted = [REPORT, APPROVE, REPORT, APPROVE]

    class Bulky(BaseRunner):
        vendor = "stub"

        def build_argv(self, spec, bundle, cwd, tmpdir):
            raise RunnerError("no processes")

        def __init__(self):
            self.calls = []

        def run(self, spec, bundle, cwd, *, expect_json=True, log_prefix=None, meta=None):
            self.calls.append(RecordedCall(spec=spec, bundle=bundle, cwd=Path(cwd)))
            if "Approved investigation (implement this)" in bundle.user:
                (Path(cwd) / "big.py").write_text("".join(f"x = {i}\n" for i in range(600)))
            payload = scripted.pop(0)
            return RunnerResult(ok=True, raw_stdout=json.dumps(payload), parsed=payload)

    runner = Bulky()
    graph = build_work_item_graph(checkpointer=InMemorySaver(), runner_factory=lambda spec: runner)
    graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "t-depth-big"}})
    assert _review_effort(runner) is None


def test_the_implementers_marker_raises_the_depth(repo, tmp_path):
    scripted = [REPORT, APPROVE, REPORT, APPROVE]

    class Marker(BaseRunner):
        vendor = "stub"

        def build_argv(self, spec, bundle, cwd, tmpdir):
            raise RunnerError("no processes")

        def __init__(self):
            self.calls = []

        def run(self, spec, bundle, cwd, *, expect_json=True, log_prefix=None, meta=None):
            self.calls.append(RecordedCall(spec=spec, bundle=bundle, cwd=Path(cwd)))
            if "Approved investigation (implement this)" in bundle.user:
                notes = _notes_file(tmp_path)
                notes.write_text(notes.read_text() + "\n<!-- depth: medium -->\n")
            payload = scripted.pop(0)
            return RunnerResult(ok=True, raw_stdout=json.dumps(payload), parsed=payload)

    runner = Marker()
    graph = build_work_item_graph(checkpointer=InMemorySaver(), runner_factory=lambda spec: runner)
    graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "t-depth-marker"}})
    assert _review_effort(runner) == "medium"


def test_the_staffed_effort_is_the_ceiling(repo, tmp_path):
    """A tiny diff still cannot buy *more* than the operator staffed, and a role staffed
    at "low" is not raised to medium by a marker."""
    graph, stub = _graph([REPORT, APPROVE, REPORT, APPROVE])
    state = _state(repo, tmp_path)
    state["agent_specs"]["code_review"] = {"vendor": "stub", "effort": "low"}
    graph.invoke(state, {"configurable": {"thread_id": "t-depth-ceiling"}})
    assert _review_effort(stub) == "low"


def test_depth_does_not_touch_the_other_roles(repo, tmp_path):
    """The ladder applies to code_review only — the investigation loop keeps its staffing."""
    graph, stub = _graph([REPORT, APPROVE, REPORT, APPROVE])
    state = _state(repo, tmp_path)
    for role in ("investigate", "investigation_review", "implement"):
        state["agent_specs"][role] = {"vendor": "stub", "effort": "high"}
    graph.invoke(state, {"configurable": {"thread_id": "t-depth-others"}})
    for role in ("investigate", "investigation_review", "implement"):
        (call,) = [c for c in stub.calls if role_of(c) == role]
        assert call.spec.effort == "high", role
