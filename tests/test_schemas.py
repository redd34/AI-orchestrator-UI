import pytest
from pydantic import ValidationError

from orchestra.schemas import DEFAULT_AGENT_SPECS, AgentSpec, Verdict, WorkItem


def test_verdict_advances_only_when_approved_and_unblocked():
    clean = Verdict(approved=True, confidence="high", rationale="ok")
    assert clean.advances is True

    blocked = Verdict(
        approved=True,
        confidence="high",
        blocking=[{"what": "null deref", "where": "a.py:12", "why": "crashes"}],
        rationale="not really ok",
    )
    assert blocked.advances is False, "blocking issues must override an approved flag"

    rejected = Verdict(approved=False, confidence="low", rationale="no")
    assert rejected.advances is False


def test_agent_spec_defaults_to_read_only():
    spec = AgentSpec(vendor="codex")
    assert spec.sandbox == "read-only"
    assert spec.effort == "high"
    # None, so BaseRunner falls through to the effort table: an explicit default here
    # is truthy and made EFFORT_TIMEOUTS unreachable.
    assert spec.timeout_s is None


def test_agent_spec_rejects_unknown_vendor():
    with pytest.raises(ValidationError):
        AgentSpec(vendor="gpt-in-a-trenchcoat")


def test_work_item_requires_id_and_title():
    item = WorkItem(item_id="item-1", title="Fix recall", description="…")
    assert item.acceptance == []
    with pytest.raises(ValidationError):
        WorkItem(title="no id", description="…")


def test_default_agent_specs_are_valid_and_pair_vendors_for_independence():
    """Reviewers must be a different vendor from the agent they review."""
    from orchestra.schemas import DEFAULT_AGENT_SPECS

    specs = {role: AgentSpec(**cfg) for role, cfg in DEFAULT_AGENT_SPECS.items()}
    assert specs["investigate"].vendor != specs["investigation_review"].vendor
    assert specs["implement"].vendor != specs["code_review"].vendor


def test_only_the_implementation_loop_gets_write_access_by_default():
    """`implement` writes code; `code_review` writes only its half of the notes channel.

    Was "only implement": the notes-channel spec moved code_review to workspace-write so
    the two agents in the loop can talk, and recorded that a prompt — not a sandbox — is
    what keeps the reviewer off the code it is judging.
    """
    writers = {"implement", "code_review"}
    for role, cfg in DEFAULT_AGENT_SPECS.items():
        spec = AgentSpec(**cfg)
        if role in writers:
            assert spec.sandbox == "workspace-write"
        else:
            assert spec.sandbox == "read-only", f"{role} should not have write access"


def test_work_item_skip_investigation_defaults_false():
    from orchestra.schemas import WorkItem

    item = WorkItem(item_id="i", title="t", description="d")
    assert item.skip_investigation is False
    assert WorkItem(
        item_id="i", title="t", description="d", skip_investigation=True
    ).skip_investigation


def test_effort_may_be_none_for_the_vendor_default_rung():
    """`default` is a real rung on the depth ladder: pass no level and let the vendor
    CLI use its own. The field still defaults to "high" for everything else."""
    assert AgentSpec(vendor="codex", effort=None).effort is None
    assert AgentSpec(vendor="codex").effort == "high"


def test_shipped_reviewers_are_staffed_at_the_default_rung():
    """Reviewers cap at `default`; the producer roles deliberately stay at "high"."""
    assert DEFAULT_AGENT_SPECS["investigation_review"]["effort"] is None
    assert DEFAULT_AGENT_SPECS["code_review"]["effort"] is None
    assert DEFAULT_AGENT_SPECS["investigate"]["effort"] == "high"
    assert DEFAULT_AGENT_SPECS["implement"]["effort"] == "high"
