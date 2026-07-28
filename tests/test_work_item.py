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
    # Unconditional in the prompt: the "Approved investigation" line is inside an
    # {% if %}, so a pipeline with no investigate stage would not match it.
    "implement": "Worktree (edit files here)",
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
        "investigate.v1.md",
        "investigation_review.v1.json",
        "implement.diff.v1.patch",
        "code_review.v1.json",
    ]
    # The two verdict files and the diff are written by the graph itself.
    d = _item_dir(tmp_path)
    assert json.loads((d / "investigation_review.v1.json").read_text())["approved"] is True
    assert json.loads((d / "code_review.v1.json").read_text())["approved"] is True
    assert (d / "implement.diff.v1.patch").exists()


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
    assert "Round: 2" in retry


def test_implementation_reads_the_approved_investigation_version(repo, tmp_path):
    graph, stub = _graph([REPORT, REJECT, REPORT, APPROVE, REPORT, APPROVE])
    graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "t2c"}})
    implement_prompt = stub.calls[4].bundle.user
    code_review_prompt = stub.calls[5].bundle.user
    assert "investigate.v2.md" in implement_prompt
    assert "investigate.v1.md" not in implement_prompt
    assert "investigate.v2.md" in code_review_prompt
    assert "implement.diff.v1.patch" in code_review_prompt


def test_artifacts_accumulate_across_iterations(repo, tmp_path):
    graph, _ = _graph([REPORT, REJECT, REPORT, APPROVE, REPORT, APPROVE])
    result = graph.invoke(_state(repo, tmp_path), {"configurable": {"thread_id": "t2d"}})
    assert _names(result) == [
        "investigate.v1.md",
        "investigation_review.v1.json",
        "investigate.v2.md",
        "investigation_review.v2.json",
        "implement.diff.v1.patch",
        "code_review.v1.json",
    ]
    d = _item_dir(tmp_path)
    assert json.loads((d / "investigation_review.v1.json").read_text())["approved"] is False
    assert json.loads((d / "investigation_review.v2.json").read_text())["approved"] is True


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
        "implement.diff.v1.patch",
        "code_review.v1.json",
        "implement.diff.v2.patch",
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
    diff = _item_dir(tmp_path).joinpath("implement.diff.v1.patch").read_text()
    assert "new_file.py" in diff
    assert "print('x')" in diff


# ---------------------------------------------------------------------------
# runner failures never kill the run
# ---------------------------------------------------------------------------


def test_a_failed_review_call_pauses_rather_than_sending_the_producer_back(repo, tmp_path):
    """Nothing reviews a reviewer, so nothing can turn its failure into feedback.

    The rejecting verdict this used to synthesise says "reviewer did not return a usable
    verdict" — which reaches the producer as a blocking item to fix, so a full producer
    round is spent re-deriving work nobody found fault with. Decision 10 still holds where
    a reviewer *can* absorb a failure; here there is no absorber, so the item asks.
    """
    failure = RunnerResult(ok=False, raw_stdout="", error="exit 1: boom", exit_code=1)
    runner = ScriptedRunner([REPORT, failure, APPROVE, REPORT, APPROVE])
    graph = build_work_item_graph(checkpointer=InMemorySaver(), runner_factory=lambda spec: runner)
    cfg = {"configurable": {"thread_id": "t4a"}}
    paused = graph.invoke(_state(repo, tmp_path), cfg)

    payload = paused["__interrupt__"][0].value
    assert payload["kind"] == "killed"
    assert payload["reason"] == "failed"
    assert payload["stage"] == "investigation_review"

    # Retry re-runs the *reviewer*, not the investigator: the report it never judged is
    # still on disk and is still the current one.
    done = graph.invoke(Command(resume={"decision": "retry"}), cfg)
    assert done["status"] == "done"
    assert done["investigation_iteration"] == 1
    assert [role_of(c) for c in runner.calls] == [
        "investigate",
        "investigation_review",
        "investigation_review",
        "implement",
        "code_review",
    ]


def test_a_failed_review_call_is_not_remembered_as_that_reviewers_own_verdict(repo, tmp_path):
    """The synthetic verdict must not become the prior the retry has to account for."""
    failure = RunnerResult(ok=False, raw_stdout="", error="exit 1: boom", exit_code=1)
    runner = ScriptedRunner([REPORT, failure, APPROVE, REPORT, APPROVE])
    graph = build_work_item_graph(checkpointer=InMemorySaver(), runner_factory=lambda spec: runner)
    cfg = {"configurable": {"thread_id": "t4a2"}}
    graph.invoke(_state(repo, tmp_path), cfg)
    graph.invoke(Command(resume={"decision": "retry"}), cfg)
    retry = runner.calls[2].bundle.user
    assert "did not return a usable verdict" not in retry
    assert "previously raised these blocking items" not in retry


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
    # The grant is recorded against the loop it was made for, not by raising the run's
    # own `max_iterations` — which the parent re-sends, and would therefore revoke.
    assert done["extra_iterations"] == {"investigate": 2}
    assert done["max_iterations"] == 1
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


def test_accepting_an_exhausted_investigation_hands_no_rejection_to_the_implementer(repo, tmp_path):
    """A verdict belongs to the loop that produced it and must not walk into the next one.

    "Accept anyway" leaves the investigation's rejection as the newest verdict in state, so
    a single `last_verdict` slot opens the implementer's prompt with "a code reviewer
    rejected your previous attempt" — naming blocking items about a plan, for an
    implementation that has not happened yet.
    """
    graph, stub = _graph([REPORT, REJECT, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t5d2"}}
    graph.invoke(_state(repo, tmp_path, max_iterations=1), cfg)
    graph.invoke(Command(resume={"decision": "accept"}), cfg)
    implement_prompt = stub.calls[2].bundle.user
    assert role_of(stub.calls[2]) == "implement"
    assert "rejected your previous attempt" not in implement_prompt
    assert "cites a line that does not exist" not in implement_prompt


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
    investigation = item_dir / "investigate.v1.md"
    implementation = item_dir / "implement.v1.md"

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
    """No marker → a failed call a reviewer can absorb stays an iteration (Decision 10)."""
    graph, stub = _graph([{"__error__": "claude fell over"}, REJECT, REPORT, APPROVE])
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
    # investigate v1 succeeds (the kill lost the race), then code_review times out. That
    # timeout pauses either way — nothing reviews a reviewer — so what the marker must not
    # do is change *why*: a stale kill dressing up an unrelated timeout as deliberate is
    # what sends the human looking for a kill they never made.
    graph, _ = _graph([REPORT, APPROVE, REPORT, {"__error__": "timeout after 1200s"}])
    cfg = {"configurable": {"thread_id": "t-orphan"}}
    result = graph.invoke(_state(repo, tmp_path, max_iterations=1), cfg)
    pending = result["__interrupt__"][0].value
    assert pending["reason"] == "failed", "an ordinary timeout was reported as a kill"
    assert pending["phase"] == "implementation"
    assert not _control_file(tmp_path).exists(), "a stale marker is removed, not left lying"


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
# custom pipelines: the order, the staffing and the per-stage ask are yours
# ---------------------------------------------------------------------------

STUB = {"vendor": "stub"}
STUB_WRITE = {"vendor": "stub", "sandbox": "workspace-write"}


def _tdd_pipeline():
    """Two implementation stages with different briefs, one reviewer of the second.

    The shape that motivated pipelines: one prompt role, asked twice for different parts
    of the job, with the loop belonging to the second stage alone.
    """
    return [
        {
            "id": "write_tests",
            "role": "implement",
            "agent": STUB_WRITE,
            "writes": True,
            "instruction": "Write ONLY the failing tests. No production code.",
        },
        {
            "id": "make_them_pass",
            "role": "implement",
            "agent": STUB_WRITE,
            "writes": True,
            "instruction": "The tests are the specification. Do not edit them.",
        },
        {
            "id": "code_review",
            "role": "code_review",
            "agent": STUB,
            "reviews": "make_them_pass",
        },
    ]


def test_a_custom_pipeline_runs_its_stages_in_order(repo, tmp_path):
    graph, stub = _graph([REPORT, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t-pipe-order"}}
    result = graph.invoke(_state(repo, tmp_path, pipeline=_tdd_pipeline()), cfg)

    assert result["status"] == "done"
    assert stub.call_count == 3
    assert _names(result) == [
        "write_tests.diff.v1.patch",
        "make_them_pass.diff.v1.patch",
        "code_review.v1.json",
    ]
    # Artifacts are named after the stage, and both writers produced their own report and
    # their own diff — the same role twice, kept apart.
    d = _item_dir(tmp_path)
    for name in ("write_tests.v1.md", "make_them_pass.v1.md", "code_review.v1.json"):
        assert (d / name).exists(), name


def test_each_stages_instruction_reaches_only_that_stages_prompt(repo, tmp_path):
    """The per-stage ask is the feature: one role, two different jobs."""
    graph, stub = _graph([REPORT, REPORT, APPROVE])
    graph.invoke(
        _state(repo, tmp_path, pipeline=_tdd_pipeline()),
        {"configurable": {"thread_id": "t-pipe-instruction"}},
    )
    first, second, review = (call.bundle.user for call in stub.calls)
    assert "Write ONLY the failing tests" in first
    assert "Do not edit them" not in first
    assert "Do not edit them" in second
    assert "Write ONLY the failing tests" not in second
    assert "Write ONLY the failing tests" not in review
    # It arrives as its own labelled section rather than merged into the role's prose, and
    # before the output contract, which is the last thing an agent reads.
    assert "## What this stage is asking you for" in first
    assert first.index("asking you for") < first.index("Output contract")


def test_a_rejection_returns_to_the_stage_the_reviewer_names(repo, tmp_path):
    """Not to the previous stage: `write_tests` must not re-run when the fix is rejected."""
    graph, stub = _graph([REPORT, REPORT, REJECT, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t-pipe-loop"}}
    result = graph.invoke(_state(repo, tmp_path, pipeline=_tdd_pipeline()), cfg)

    assert result["status"] == "done"
    assert result["iterations"] == {"write_tests": 1, "make_them_pass": 2}
    assert _names(result) == [
        "write_tests.diff.v1.patch",
        "make_them_pass.diff.v1.patch",
        "code_review.v1.json",
        "make_them_pass.diff.v2.patch",
        "code_review.v2.json",
    ]


def test_two_reviewers_of_one_producer_both_get_a_veto(repo, tmp_path):
    """Each reviews the same diff with its own brief; either one sends it back."""
    pipeline = [
        {"id": "build", "role": "implement", "agent": STUB_WRITE, "writes": True},
        {
            "id": "correctness",
            "role": "code_review",
            "agent": STUB,
            "reviews": "build",
            "instruction": "Correctness and tests only.",
        },
        {
            "id": "security",
            "role": "code_review",
            "agent": STUB,
            "reviews": "build",
            "instruction": "Security only.",
        },
    ]
    # The security reviewer rejects what correctness approved, so the whole loop re-runs.
    graph, stub = _graph([REPORT, APPROVE, REJECT, REPORT, APPROVE, APPROVE])
    cfg = {"configurable": {"thread_id": "t-pipe-two-reviewers"}}
    result = graph.invoke(_state(repo, tmp_path, pipeline=pipeline), cfg)

    assert result["status"] == "done"
    assert stub.call_count == 6
    assert _names(result) == [
        "build.diff.v1.patch",
        "correctness.v1.json",
        "security.v1.json",
        "build.diff.v2.patch",
        "correctness.v2.json",
        "security.v2.json",
    ]
    # Both reviewers share the producer's counter, so v2 of each pairs with build v2.
    assert result["iterations"] == {"build": 2}


TWO_REVIEWERS = [
    {"id": "build", "role": "implement", "agent": STUB_WRITE, "writes": True},
    {"id": "correctness", "role": "code_review", "agent": STUB, "reviews": "build"},
    {"id": "security", "role": "code_review", "agent": STUB, "reviews": "build"},
]

REJECT_SECURITY = {
    "approved": False,
    "confidence": "high",
    "blocking": [{"what": "logs the bearer token", "where": "auth.py:9", "why": "leak"}],
    "rationale": "no",
}


def test_a_reviewer_answers_its_own_prior_verdict_not_another_reviewers(repo, tmp_path):
    """Two reviewers share a round; they must not share a blocking list.

    `resolved_from_prior` demands an entry for every prior blocking item by name, so
    handing the correctness reviewer the security reviewer's findings makes it account for
    issues it never raised — and, being outside its brief, cannot judge.
    """
    graph, stub = _graph([REPORT, APPROVE, REJECT_SECURITY, REPORT, APPROVE, APPROVE])
    result = graph.invoke(
        _state(repo, tmp_path, pipeline=TWO_REVIEWERS),
        {"configurable": {"thread_id": "t-verdict-owner"}},
    )
    assert result["status"] == "done"
    build_v2, correctness_v2, security_v2 = (c.bundle.user for c in stub.calls[3:6])

    # The producer answers the reviewer that actually sent it back.
    assert "logs the bearer token" in build_v2
    # The other reviewer approved last round and raised nothing; it is handed nothing.
    assert "logs the bearer token" not in correctness_v2
    assert "previously raised these blocking items" not in correctness_v2
    # The reviewer that did raise it accounts for it.
    assert "logs the bearer token" in security_v2


def test_a_reviewers_first_look_is_not_framed_as_a_re_review(repo, tmp_path):
    """A second reviewer can first run at iteration 2, having never seen the work.

    The re-review clause muzzles a reviewer — no new non-blocking issues, no new blocking
    issue unless the revision introduced it — so keying it on the loop's iteration number
    silences the security pass on the only round it ever gets to look.
    """
    graph, stub = _graph([REPORT, REJECT, REPORT, APPROVE, APPROVE])
    graph.invoke(
        _state(repo, tmp_path, pipeline=TWO_REVIEWERS),
        {"configurable": {"thread_id": "t-first-look"}},
    )
    correctness_v2, security_v2 = (c.bundle.user for c in stub.calls[3:5])
    assert "This is a re-review" in correctness_v2, "it judged v1 and is judging v2"
    assert "This is a re-review" not in security_v2, "it has never seen this work"


def test_a_stage_gate_fires_only_when_the_run_lists_its_name(repo, tmp_path):
    """One pipeline, two runs: the gate name is on the stage, the decision to honour it
    is the run's. That is what stops a gated pipeline needing a second, ungated copy."""
    pipeline = [
        {"id": "build", "role": "implement", "agent": STUB_WRITE, "writes": True},
        {"id": "check", "role": "code_review", "agent": STUB, "reviews": "build", "gate": "final"},
    ]
    graph, _ = _graph([REPORT, APPROVE])
    ungated = graph.invoke(
        _state(repo, tmp_path, pipeline=pipeline, gates=[]),
        {"configurable": {"thread_id": "t-pipe-ungated"}},
    )
    assert ungated["status"] == "done"
    assert "__interrupt__" not in ungated

    graph, _ = _graph([REPORT, APPROVE])
    gated = graph.invoke(
        _state(repo, tmp_path, pipeline=pipeline, gates=["final"]),
        {"configurable": {"thread_id": "t-pipe-gated"}},
    )
    payload = gated["__interrupt__"][0].value
    assert payload["gate"] == "final"
    assert payload["stage"] == "check"
    assert gated["status"] == "awaiting_gate"


def test_an_exhausted_custom_loop_grants_more_to_that_loop_only(repo, tmp_path):
    pipeline = _tdd_pipeline()
    graph, _ = _graph([REPORT, REPORT, REJECT, REPORT, REJECT, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t-pipe-exhausted"}}
    paused = graph.invoke(_state(repo, tmp_path, pipeline=pipeline, max_iterations=1), cfg)
    payload = paused["__interrupt__"][0].value
    assert payload["kind"] == "loop_exhausted"
    assert payload["stage"] == "code_review"
    assert payload["reviews"] == "make_them_pass"

    done = graph.invoke(Command(resume={"decision": "more", "extra": 2}), cfg)
    # Granted to the loop that ran out, keyed by its producer — not to the run at large.
    assert done["extra_iterations"] == {"make_them_pass": 2}
    assert done["status"] == "done"
    assert done["iterations"] == {"write_tests": 1, "make_them_pass": 3}


def test_accept_at_an_exhausted_custom_loop_clears_the_whole_loop(repo, tmp_path):
    """Past the reviewer, not merely past the stage that was running: otherwise the item
    lands straight back in the reviewer it was just released from."""
    pipeline = [
        {"id": "build", "role": "implement", "agent": STUB_WRITE, "writes": True},
        {"id": "first", "role": "code_review", "agent": STUB, "reviews": "build"},
        {"id": "second", "role": "code_review", "agent": STUB, "reviews": "build"},
    ]
    graph, stub = _graph([REPORT, REJECT])
    cfg = {"configurable": {"thread_id": "t-pipe-accept"}}
    graph.invoke(_state(repo, tmp_path, pipeline=pipeline, max_iterations=1), cfg)
    done = graph.invoke(Command(resume={"decision": "accept"}), cfg)
    assert done["status"] == "done"
    # `second` never ran: accepting overrode the loop, and the second reviewer belongs to it.
    assert stub.call_count == 2


def test_a_killed_stage_retries_the_same_stage(repo, tmp_path):
    pipeline = _tdd_pipeline()
    boom = RunnerResult(ok=False, raw_stdout="", error="killed")
    runner = ScriptedRunner([REPORT, boom, REPORT, APPROVE])
    graph = build_work_item_graph(checkpointer=InMemorySaver(), runner_factory=lambda spec: runner)
    cfg = {"configurable": {"thread_id": "t-pipe-killed"}}
    # The marker names the stage, which is how a kill is told from a timeout.
    item_dir = _item_dir(tmp_path)
    item_dir.mkdir(parents=True, exist_ok=True)
    (item_dir / "control.json").write_text(
        json.dumps({"action": "interrupt", "stage": "make_them_pass", "iteration": 1})
    )
    paused = graph.invoke(_state(repo, tmp_path, pipeline=pipeline), cfg)
    payload = paused["__interrupt__"][0].value
    assert payload["kind"] == "killed"
    assert payload["stage"] == "make_them_pass"

    done = graph.invoke(Command(resume={"decision": "retry"}), cfg)
    assert done["status"] == "done"
    assert runner.call_count == 4


def test_a_marker_naming_a_different_stage_is_ignored(repo, tmp_path):
    """Two stages can share a role, so the marker is scoped to the stage id."""
    boom = RunnerResult(ok=False, raw_stdout="", error="timed out")
    # The failed writer still advances to its reviewer, which rejects the report that was
    # never written — one ordinary round of the loop, exactly as a timeout has always cost.
    runner = ScriptedRunner([REPORT, boom, REJECT, REPORT, APPROVE])
    graph = build_work_item_graph(checkpointer=InMemorySaver(), runner_factory=lambda spec: runner)
    item_dir = _item_dir(tmp_path)
    item_dir.mkdir(parents=True, exist_ok=True)
    (item_dir / "control.json").write_text(
        json.dumps({"action": "interrupt", "stage": "write_tests", "iteration": 1})
    )
    result = graph.invoke(
        _state(repo, tmp_path, pipeline=_tdd_pipeline()),
        {"configurable": {"thread_id": "t-pipe-wrong-marker"}},
    )
    # The failure was `make_them_pass`; the marker aimed at `write_tests`, so this is an
    # ordinary failed call — one more round of the loop, no pause.
    assert "__interrupt__" not in result
    assert result["status"] == "done"


def test_a_pipeline_may_name_a_role_that_ships_no_reviewer_contract(repo, tmp_path):
    """`reviews` decides the output contract, not a hardcoded list of review roles.

    A stage using the `investigate` prompt to review something is odd but legal, and it
    must be asked for a Verdict — otherwise the loader's guess about the role name decides
    the contract and a custom review stage silently gets the report one.
    """
    pipeline = [
        {"id": "build", "role": "implement", "agent": STUB_WRITE, "writes": True},
        {"id": "second_opinion", "role": "investigate", "agent": STUB, "reviews": "build"},
    ]
    graph, stub = _graph([REPORT, APPROVE])
    result = graph.invoke(
        _state(repo, tmp_path, pipeline=pipeline),
        {"configurable": {"thread_id": "t-pipe-contract"}},
    )
    assert result["status"] == "done"
    assert "single JSON object" in stub.calls[1].bundle.user
    assert (_item_dir(tmp_path) / "second_opinion.v1.json").exists()


def test_a_pipeline_is_resolved_once_and_survives_a_replay(repo, tmp_path):
    """The cursor indexes the list the item started with, so the list must not change."""
    pipeline = _tdd_pipeline()
    graph, _ = _graph([REPORT, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t-pipe-sticky"}}
    state = _state(repo, tmp_path, pipeline=pipeline, gates=[])
    graph.invoke(state, cfg)
    stored = graph.get_state(cfg).values["pipeline"]
    assert [s["id"] for s in stored] == ["write_tests", "make_them_pass", "code_review"]


def test_a_thread_with_no_pipeline_rebuilds_the_default(repo, tmp_path):
    """A run checkpointed before pipelines existed still says what it was doing.

    Its `agent_specs` and the item's `skip_investigation` are enough to rebuild the
    pipeline it was on, which is what lets it resume rather than fail at the first node.
    """
    graph, stub = _graph([REPORT, APPROVE])
    state = _state(repo, tmp_path)
    state["item"]["skip_investigation"] = True
    result = graph.invoke(state, {"configurable": {"thread_id": "t-pipe-legacy"}})
    assert [s["id"] for s in result["pipeline"]] == ["implement", "code_review"]
    assert [role_of(c) for c in stub.calls] == ["implement", "code_review"]


def test_a_failed_producer_nothing_reviews_pauses_instead_of_reporting_done(repo, tmp_path):
    """The reviewer is what normally absorbs a failed call, by turning it into a rejecting
    verdict. A pipeline whose producer has no reviewer has nothing to do that, and without
    this the item advances on an artifact reading "(no output — runner error: …)", reaches
    finalize, and reports `done`. A `done` that isn't is the class of bug `_run_status`
    exists to prevent."""
    pipeline = [
        {"id": "build", "role": "implement", "agent": STUB_WRITE, "writes": True},
    ]
    boom = RunnerResult(ok=False, raw_stdout="", error="the CLI exploded")
    runner = ScriptedRunner([boom, REPORT])
    graph = build_work_item_graph(checkpointer=InMemorySaver(), runner_factory=lambda spec: runner)
    cfg = {"configurable": {"thread_id": "t-pipe-unreviewed"}}
    paused = graph.invoke(_state(repo, tmp_path, pipeline=pipeline), cfg)

    payload = paused["__interrupt__"][0].value
    assert payload["kind"] == "killed"
    # Distinguished from a deliberate kill, because the question is the same but the
    # explanation is not.
    assert payload["reason"] == "failed"
    assert payload["stage"] == "build"
    assert paused["status"] != "done"

    done = graph.invoke(Command(resume={"decision": "retry"}), cfg)
    assert done["status"] == "done"
    assert done.get("interrupted_reason") is None
    assert runner.call_count == 2


def test_a_failed_producer_that_is_reviewed_still_just_costs_a_round(repo, tmp_path):
    """The pre-existing behaviour, unchanged: the reviewer rejects the missing report."""
    boom = RunnerResult(ok=False, raw_stdout="", error="the CLI exploded")
    runner = ScriptedRunner([boom, REJECT, REPORT, APPROVE, REPORT, APPROVE])
    graph = build_work_item_graph(checkpointer=InMemorySaver(), runner_factory=lambda spec: runner)
    result = graph.invoke(
        _state(repo, tmp_path), {"configurable": {"thread_id": "t-pipe-reviewed-failure"}}
    )
    assert "__interrupt__" not in result
    assert result["status"] == "done"
