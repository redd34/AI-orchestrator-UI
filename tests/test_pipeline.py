"""The pipeline layer, tested without a graph.

`pipeline.py` is pure on purpose: every question about *shape* — which stage runs next,
what its artifact is called, whose counter it reads, whether the whole thing can run at
all — is a question about a list, and answering those here rather than through a compiled
graph is what keeps them cheap enough to be exhaustive.
"""

from __future__ import annotations

import pytest

from orchestra import pipeline as pipe
from orchestra.schemas import DEFAULT_AGENT_SPECS, Stage


def _stage(stage_id, **over):
    base = {
        "id": stage_id,
        "role": "investigate",
        "agent": {"vendor": "stub"},
    }
    base.update(over)
    return base


# ---------------------------------------------------------------------------
# the default pipeline is the old hardcoded graph, expressed as data
# ---------------------------------------------------------------------------


def test_default_pipeline_is_the_classic_four_stages_in_order():
    stages = pipe.parse(pipe.default_pipeline())
    assert [s.id for s in stages] == [
        "investigate",
        "investigation_review",
        "implement",
        "code_review",
    ]
    by_id = {s.id: s for s in stages}
    assert by_id["investigation_review"].reviews == "investigate"
    assert by_id["code_review"].reviews == "implement"
    assert by_id["investigation_review"].gate == "investigation"
    assert by_id["code_review"].gate == "final"
    assert by_id["implement"].writes is True
    assert by_id["investigate"].writes is False


def test_default_pipeline_staffs_from_agent_specs():
    stages = {
        s.id: s for s in pipe.parse(pipe.default_pipeline({"code_review": {"vendor": "cursor"}}))
    }
    assert stages["code_review"].agent.vendor == "cursor"
    # Unstaffed roles keep the built-in defaults rather than becoming unstaffed.
    assert stages["investigate"].agent.vendor == DEFAULT_AGENT_SPECS["investigate"]["vendor"]


def test_skip_investigation_drops_both_investigation_stages():
    stages = pipe.parse(pipe.default_pipeline(skip_investigation=True))
    assert [s.id for s in stages] == ["implement", "code_review"]


def test_a_staffed_implementer_still_gets_a_sandbox_that_can_write():
    """Staffing a role replaces its whole spec, so the launch form sends no sandbox.

    A read-only implementer cannot create a file at all: it produces an empty diff and a
    reviewer that rejects every round for work that never happened.
    """
    stages = {
        s.id: s for s in pipe.parse(pipe.default_pipeline({"implement": {"vendor": "codex"}}))
    }
    assert stages["implement"].agent.sandbox == "workspace-write"


def test_an_authored_writer_that_cannot_write_is_rejected_instead():
    """The other half of the rule above: there the sandbox is a field you set."""
    with pytest.raises(pipe.PipelineError, match="read-only"):
        pipe.validate([_stage("build", role="implement", writes=True)])


# ---------------------------------------------------------------------------
# validation: every rule is a mistake that would otherwise cost an agent call
# ---------------------------------------------------------------------------


def test_an_empty_pipeline_is_rejected():
    with pytest.raises(pipe.PipelineError, match="non-empty"):
        pipe.validate([])


def test_a_duplicate_stage_id_is_rejected():
    with pytest.raises(pipe.PipelineError, match="duplicate stage id 'a'"):
        pipe.validate([_stage("a"), _stage("a")])


def test_a_reviewer_pointed_at_a_missing_stage_is_rejected():
    with pytest.raises(pipe.PipelineError, match="not in this pipeline"):
        pipe.validate([_stage("a"), _stage("b", reviews="nope")])


def test_a_reviewer_pointed_forwards_is_rejected():
    """It would send work back to a stage that has not run — and never converge."""
    with pytest.raises(pipe.PipelineError, match="runs after it"):
        pipe.validate([_stage("early", reviews="late"), _stage("late")])


def test_a_reviewer_of_a_reviewer_is_rejected():
    with pytest.raises(pipe.PipelineError, match="itself a reviewer"):
        pipe.validate(
            [_stage("a"), _stage("b", reviews="a"), _stage("c", reviews="b")],
        )


def test_a_stage_cannot_review_itself():
    with pytest.raises(pipe.PipelineError, match="reviews itself"):
        pipe.validate([_stage("a", reviews="a")])


def test_every_valid_pipeline_has_a_producer():
    """The reason `validate` needs no explicit "at least one producer" rule.

    A reviewer's target must exist, run earlier, not be itself and not be a reviewer — so
    the first stage of anything that passes is a producer. This pins the reasoning; a
    separate check for it would be an unreachable branch.
    """
    for broken in (
        [_stage("a", reviews="a")],
        [_stage("a", reviews="b"), _stage("b")],
        [_stage("a", reviews="missing")],
    ):
        with pytest.raises(pipe.PipelineError):
            pipe.validate(broken)
    for good in ([_stage("a")], pipe.default_pipeline()):
        assert any(not s.is_review for s in pipe.validate(good))


def test_a_stage_id_that_would_escape_the_item_directory_is_rejected():
    """The id becomes a filename component (`<id>.v3.md`)."""
    with pytest.raises(pipe.PipelineError, match="must start alphanumeric"):
        pipe.validate([_stage("../../etc/passwd")])


def test_a_role_with_no_prompt_file_is_rejected_when_asked():
    with pytest.raises(pipe.PipelineError, match="no prompt file"):
        pipe.validate([_stage("a", role="nonexistent_role")], check_prompts=True)
    # ...and not otherwise: the shape rules are usable without a prompt directory.
    pipe.validate([_stage("a", role="nonexistent_role")])


def test_two_reviewers_of_one_producer_are_allowed():
    stages = pipe.validate(
        [
            _stage(
                "build",
                role="implement",
                writes=True,
                agent={"vendor": "stub", "sandbox": "workspace-write"},
            ),
            _stage("correctness", role="code_review", reviews="build"),
            _stage("security", role="code_review", reviews="build"),
        ]
    )
    assert [s.id for s in stages] == ["build", "correctness", "security"]


def test_the_error_names_the_stage_not_its_index():
    """A pipeline is edited by stage id, so that is what has to be in the message."""
    with pytest.raises(pipe.PipelineError, match="stage 'broken'"):
        pipe.validate([{"id": "broken", "role": "investigate", "agent": {"vendor": "nope"}}])


# ---------------------------------------------------------------------------
# resolution: item wins, then run, then the default
# ---------------------------------------------------------------------------


def test_an_items_own_pipeline_beats_the_runs():
    mine = [_stage("only")]
    theirs = [_stage("theirs")]
    resolved = pipe.resolve(item={"item_id": "i", "pipeline": mine}, run_pipeline=theirs)
    assert [s["id"] for s in resolved] == ["only"]


def test_the_runs_pipeline_is_used_when_the_item_has_none():
    theirs = [_stage("theirs")]
    resolved = pipe.resolve(item={"item_id": "i"}, run_pipeline=theirs)
    assert [s["id"] for s in resolved] == ["theirs"]


def test_no_pipeline_anywhere_falls_back_to_the_default():
    resolved = pipe.resolve(item={"item_id": "i"}, agent_specs={"implement": {"vendor": "cursor"}})
    assert [s["id"] for s in resolved] == [
        "investigate",
        "investigation_review",
        "implement",
        "code_review",
    ]
    assert resolved[2]["agent"]["vendor"] == "cursor"


def test_skip_investigation_still_works_through_resolution():
    resolved = pipe.resolve(item={"item_id": "i", "skip_investigation": True})
    assert [s["id"] for s in resolved] == ["implement", "code_review"]


# ---------------------------------------------------------------------------
# counters, names and loop boundaries
# ---------------------------------------------------------------------------


def test_a_reviewer_shares_the_counter_of_the_stage_it_reviews():
    """That sharing is what pairs `implement.v2.md` with `code_review.v2.json`."""
    producer = Stage(
        **_stage(
            "build",
            role="implement",
            writes=True,
            agent={"vendor": "stub", "sandbox": "workspace-write"},
        )
    )
    reviewer = Stage(**_stage("check", role="code_review", reviews="build"))
    assert pipe.counter_key(producer) == "build"
    assert pipe.counter_key(reviewer) == "build"

    iterations = {"build": 1}
    # The producer running again *is* a new round; the reviewer judges the round that just
    # happened, so it does not advance the count.
    assert pipe.iteration_for(producer, iterations) == 2
    assert pipe.iteration_for(reviewer, iterations) == 1


def test_artifacts_are_named_after_the_stage_not_the_role():
    """Two stages can share a role, and a shared name would overwrite one with the other."""
    a = Stage(**_stage("correctness", role="code_review", reviews="x"))
    b = Stage(**_stage("security", role="code_review", reviews="x"))
    assert pipe.artifact_name(a, 2) == "correctness.v2.json"
    assert pipe.artifact_name(b, 2) == "security.v2.json"
    producer = Stage(**_stage("build", role="implement"))
    assert pipe.artifact_name(producer, 1) == "build.v1.md"
    assert pipe.diff_name(producer, 1) == "build.diff.v1.patch"
    assert pipe.log_prefix(producer, 3) == "build.v3"


def test_loop_end_clears_every_reviewer_of_the_producer():
    """ "Accept anyway" and "skip" mean past the whole loop.

    Past only the running stage drops the item back into the reviewer it just escaped,
    reviewing an artifact that was never rewritten.
    """
    stages = pipe.validate(
        [
            _stage("plan"),
            _stage("r1", role="investigation_review", reviews="plan"),
            _stage("r2", role="investigation_review", reviews="plan"),
            _stage(
                "build",
                role="implement",
                writes=True,
                agent={"vendor": "stub", "sandbox": "workspace-write"},
            ),
        ]
    )
    assert pipe.loop_end(stages, "plan") == 3
    assert pipe.loop_end(stages, "build") == 4
    assert pipe.loop_end(stages, "not-here") == 4


def test_next_index_stops_at_the_end_rather_than_running_off_it():
    stages = pipe.validate([_stage("a")])
    assert pipe.next_index(stages, 0) == 1
    assert pipe.next_index(stages, 1) == 1


def test_a_stages_own_max_iterations_wins_over_the_runs():
    stage = Stage(**_stage("a", max_iterations=7))
    assert pipe.max_iterations_for(stage, 3) == 7
    assert pipe.max_iterations_for(Stage(**_stage("b")), 3) == 3
    # No run value either: the built-in default rather than zero rounds.
    assert pipe.max_iterations_for(Stage(**_stage("c")), None) == 3


def test_the_recursion_limit_grows_with_the_pipeline():
    """LangGraph's default 25 super-steps fits four stages at three rounds only just.

    A longer pipeline would die with GraphRecursionError — recorded as a *failed* item —
    instead of pausing at the exhausted-loop gate that exists to ask about it.
    """
    four = pipe.parse(pipe.default_pipeline())
    assert pipe.recursion_limit(four, 3) > 25
    eight = pipe.parse([_stage(f"s{n}") for n in range(8)])
    assert pipe.recursion_limit(eight, 5) > pipe.recursion_limit(four, 3)
    # A per-stage grant counts too, or the stage that asked for more rounds is the one
    # that runs out of steps.
    greedy = pipe.parse([_stage("a", max_iterations=40)])
    assert pipe.recursion_limit(greedy, 1) > pipe.recursion_limit(four, 1)


def test_phase_is_derived_from_the_role_and_defaults_to_implementation():
    assert pipe.phase_of(Stage(**_stage("a", role="investigate"))) == "investigation"
    assert pipe.phase_of(Stage(**_stage("b", role="investigation_review"))) == "investigation"
    assert pipe.phase_of(Stage(**_stage("c", role="code_review"))) == "implementation"
    assert pipe.phase_of(Stage(**_stage("d", role="anything_else"))) == "implementation"


def test_summary_reads_as_the_pipeline_it_describes():
    assert pipe.summary(pipe.parse(pipe.default_pipeline(skip_investigation=True))) == (
        "implement(claude) → code_review(codex)⇄"
    )
