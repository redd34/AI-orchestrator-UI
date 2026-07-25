import pytest
from pydantic import ValidationError

from orchestra.schemas import AgentSpec, Verdict, WorkItem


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


def test_only_the_implement_role_gets_write_access_by_default():
    from orchestra.schemas import DEFAULT_AGENT_SPECS

    for role, cfg in DEFAULT_AGENT_SPECS.items():
        spec = AgentSpec(**cfg)
        if role == "implement":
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
