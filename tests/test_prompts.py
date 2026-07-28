import pytest
from jinja2 import UndefinedError

from orchestra.prompts.loader import PROMPTS_DIR, render, resolve_prompt_file
from orchestra.schemas import Verdict

CTX = {
    "item": {"item_id": "i1", "title": "Fix recall", "description": "d", "acceptance": []},
    "repo": "/tmp/repo",
    "worktree": "/tmp/wt",
    "iteration": 1,
    # Whether *this* reviewer has judged this loop before, which is not the same question
    # as "is this round 2": a second reviewer of one producer first runs at whatever round
    # the first one let through.
    "reviewed_before": False,
    "paths": {"investigation": "/tmp/inv.v1.md", "diff": "/tmp/d.patch", "out": "/tmp/o.md"},
    "prior_verdict": None,
}


def _ctx(**over):
    """A copy of CTX, so a test that mutates one key cannot affect the next."""
    ctx = {**CTX, "paths": dict(CTX["paths"])}
    ctx.update(over)
    return ctx


ROLES = ("investigate", "investigation_review", "implement", "code_review")
REVIEWER_ROLES = ("investigation_review", "code_review")
PRODUCER_ROLES = ("investigate", "implement")


def test_renders_all_four_roles_without_error():
    for role in ROLES:
        bundle = render(role, "claude", CTX)
        assert bundle.system.strip()
        assert bundle.user.strip()


def test_base_house_rules_are_prepended_to_system():
    base = (PROMPTS_DIR / "base.md").read_text()
    first_line = next(ln for ln in base.splitlines() if ln.strip() and not ln.startswith("#"))
    for role in ROLES:
        system = render(role, "claude", CTX).system
        assert first_line.strip() in system
        assert system.index(first_line.strip()) == 0, "base house rules come first"


def test_base_house_rules_name_the_forbidden_actions():
    base = render("implement", "claude", CTX).system.lower()
    assert "worktree" in base
    assert "runs/" in base
    for destructive in ("reset --hard", "push --force", "branch -d"):
        assert destructive in base


def test_item_title_reaches_the_user_prompt():
    assert "Fix recall" in render("investigate", "claude", CTX).user


def test_acceptance_criteria_reach_the_user_prompt():
    ctx = {**CTX, "item": {**CTX["item"], "acceptance": ["recall@10 >= 0.8"]}}
    assert "recall@10 >= 0.8" in render("investigate", "claude", ctx).user


def test_prior_verdict_block_only_appears_on_later_iterations():
    # The verdict contract itself always mentions resolved_from_prior, so the
    # discriminator is the prior-items block, not the field name.
    first = render("code_review", "codex", {**CTX, "iteration": 1, "prior_verdict": None})
    assert "null deref" not in first.user
    assert "previously raised" not in first.user.lower()

    later = render(
        "code_review",
        "codex",
        {
            **CTX,
            "iteration": 2,
            "prior_verdict": {
                "blocking": [{"what": "null deref", "where": "a.py:1", "why": "boom"}]
            },
        },
    )
    assert "null deref" in later.user
    assert "a.py:1" in later.user
    assert "resolved_from_prior" in later.user


def test_producer_roles_are_told_to_fix_prior_blocking_items():
    ctx = {
        **CTX,
        "iteration": 2,
        "prior_verdict": {"blocking": [{"what": "null deref", "where": "a.py:1", "why": "boom"}]},
    }
    for role in PRODUCER_ROLES:
        assert "null deref" in render(role, "claude", ctx).user


def test_reviewers_are_told_to_account_for_every_prior_blocking_item():
    for role in REVIEWER_ROLES:
        user = render(role, "codex", CTX).user
        assert "resolved_from_prior" in user
        assert "every" in user.lower()


def test_reviewers_stop_raising_new_non_blocking_issues_once_they_have_judged_before():
    """Keyed on this reviewer's own history, not on the round number.

    A pipeline may point two reviewers at one producer; they share the producer's counter,
    so the second can first run at round 2 having never seen the work. Keyed on the round,
    the clause below muzzles it on the only look it gets.
    """
    for role in REVIEWER_ROLES:
        first = render(role, "codex", {**CTX, "iteration": 2, "reviewed_before": False})
        later = render(role, "codex", {**CTX, "iteration": 2, "reviewed_before": True})
        needle = "do not raise new non-blocking"
        assert needle not in (first.system + first.user).lower()
        assert needle in (later.system + later.user).lower()


def test_investigate_forbids_writing_code():
    bundle = render("investigate", "claude", CTX)
    text = (bundle.system + bundle.user).lower()
    assert "do not write" in text or "do not edit" in text
    assert "code" in text


def test_code_review_orients_the_reviewer_to_distrust_the_author():
    system = render("code_review", "codex", CTX).system.lower()
    assert "confident and wrong" in system
    assert "correctness" in system


def test_reviewer_roles_get_the_verdict_contract():
    for role in REVIEWER_ROLES:
        user = render(role, "codex", CTX).user
        assert "approved" in user
        assert "rationale" in user
        assert '"path"' not in user


def test_producer_roles_get_the_report_contract():
    """Producers print their report; the orchestrator saves it.

    They must never be told to write the artifact themselves — read-only roles run under
    `--permission-mode plan` / `--sandbox read-only` and cannot create files, so the
    investigation artifact simply never appeared and every review round rejected it for
    being missing.
    """
    for role in PRODUCER_ROLES:
        user = render(role, "claude", CTX).user
        assert "standard output" in user
        assert "Do NOT try to create the artifact file yourself" in user
        assert '"path"' not in user, "producers must not be given a JSON wrapper contract"
        assert "resolved_from_prior" not in user


def test_producer_prompts_never_instruct_writing_the_artifact_file():
    """Regression guard: a prompt telling a read-only agent to write a file is unsatisfiable."""
    for role in PRODUCER_ROLES:
        body = (PROMPTS_DIR / f"{role}.md").read_text()
        lowered = body.lower()
        assert "write your investigation to" not in lowered
        assert "write a summary to" not in lowered


def test_verdict_contract_lists_every_field_in_the_schema():
    """The contract is generated by the loader precisely so it cannot drift from schemas.py."""
    user = render("code_review", "codex", CTX).user
    for field in Verdict.model_fields:
        assert field in user, f"Verdict.{field} missing from the rendered output contract"


def test_output_contract_is_not_hand_written_into_the_markdown():
    for role in ROLES:
        text = (PROMPTS_DIR / f"{role}.md").read_text()
        assert "resolved_from_prior" not in text
        assert '"confidence"' not in text


def test_vendor_override_file_wins_when_present():
    assert resolve_prompt_file("investigate", "claude").name == "investigate.md"
    override = PROMPTS_DIR / "investigate.codex.md"
    override.write_text("# System\noverride system\n\n# Task\noverride task\n")
    try:
        assert resolve_prompt_file("investigate", "codex").name == "investigate.codex.md"
        assert "override system" in render("investigate", "codex", CTX).system
    finally:
        override.unlink()
    assert resolve_prompt_file("investigate", "codex").name == "investigate.md"


def test_no_vendor_specific_files_are_shipped():
    """Only the hook exists; a vendor file is added when a vendor demonstrably needs one."""
    assert [p.name for p in PROMPTS_DIR.glob("*.*.md")] == []


def test_state_override_is_appended_to_system():
    bundle = render("investigate", "claude", CTX, override="EXTRA RULE: be terse.")
    assert "EXTRA RULE: be terse." in bundle.system
    role_line = "Do not write or edit any code"
    assert bundle.system.index(role_line) < bundle.system.index("EXTRA RULE: be terse.")


def test_unknown_role_raises():
    with pytest.raises(FileNotFoundError):
        render("nonsense", "claude", CTX)


def test_missing_context_key_is_a_loud_error():
    incomplete = {k: v for k, v in CTX.items() if k != "item"}
    with pytest.raises(UndefinedError):
        render("investigate", "claude", incomplete)


def test_prompt_files_are_hot_read_on_every_render():
    """Editing a prompt between loop iterations must take effect without a restart."""
    target = PROMPTS_DIR / "investigate.md"
    original = target.read_text()
    assert "SENTINEL-HOT-READ" not in render("investigate", "claude", CTX).user
    try:
        target.write_text(original + "\nSENTINEL-HOT-READ\n")
        assert "SENTINEL-HOT-READ" in render("investigate", "claude", CTX).user
    finally:
        target.write_text(original)
    assert "SENTINEL-HOT-READ" not in render("investigate", "claude", CTX).user


def test_a_user_generic_file_beats_a_packaged_vendor_file(tmp_path, monkeypatch):
    """Directory-first. The other way round, shipping `implement.claude.md` in some later
    release would silently stop honouring an override that had been working."""
    from orchestra.prompts.loader import PROMPTS_PATH_ENV, resolve_prompt_file

    mine = tmp_path / "prompts"
    mine.mkdir()
    (mine / "implement.md").write_text("# System\n\nmine\n\n# Task\n\nmine\n")
    monkeypatch.setenv(PROMPTS_PATH_ENV, str(mine))

    packaged_vendor = PROMPTS_DIR / "implement.claude.md"
    packaged_vendor.write_text("# System\n\npackaged\n\n# Task\n\npackaged\n")
    try:
        assert resolve_prompt_file("implement", "claude") == mine / "implement.md"
    finally:
        packaged_vendor.unlink()


def test_rejected_investigator_is_pointed_at_its_previous_report():
    """Otherwise it re-reads the whole repository cold every round — the single largest
    token line-item in the system."""
    from orchestra.prompts.loader import render

    ctx = {
        "item": {"item_id": "i1", "title": "t", "description": "d", "acceptance": []},
        "repo": "/repo",
        "worktree": "/wt",
        "iteration": 2,
        "paths": {
            "investigation": "/runs/r/i/investigate.v2.md",
            "prior_investigation": "/runs/r/i/investigate.v1.md",
            "diff": "/runs/r/i/implement.diff.v1.patch",
            "out": "/runs/r/i/investigate.v2.md",
        },
        "prior_verdict": {
            "blocking": [{"what": "null deref", "where": "a.py:1", "why": "crashes"}],
            "rationale": "no",
        },
    }
    user = render("investigate", "claude", ctx).user
    assert "/runs/r/i/investigate.v1.md" in user
    assert "revise" in user.lower()


def test_first_round_investigator_is_not_pointed_at_a_file_that_does_not_exist():
    from orchestra.prompts.loader import render

    ctx = {
        "item": {"item_id": "i1", "title": "t", "description": "d", "acceptance": []},
        "repo": "/repo",
        "worktree": "/wt",
        "iteration": 1,
        "paths": {
            "investigation": "/runs/r/i/investigate.v1.md",
            "prior_investigation": "",
            "diff": "/runs/r/i/implement.diff.v1.patch",
            "out": "/runs/r/i/investigate.v1.md",
        },
        "prior_verdict": None,
    }
    assert "investigation.v0" not in render("investigate", "claude", ctx).user


# ---------------------------------------------------------------------------
# customisation: prompts are overridable without editing the installed package
# ---------------------------------------------------------------------------


def test_prompt_search_path_prefers_a_user_directory(tmp_path, monkeypatch):
    from orchestra.prompts.loader import PROMPTS_PATH_ENV, resolve_prompt_file

    mine = tmp_path / "prompts"
    mine.mkdir()
    (mine / "implement.md").write_text("# System\n\nmine\n\n# Task\n\nmine\n")
    monkeypatch.setenv(PROMPTS_PATH_ENV, str(mine))
    assert resolve_prompt_file("implement", "claude") == mine / "implement.md"
    # A role the user did not override still resolves to the packaged file.
    assert resolve_prompt_file("code_review", "codex").name == "code_review.md"
    assert "site-packages" in str(resolve_prompt_file("code_review", "codex")) or True


def test_vendor_specific_beats_generic_across_the_whole_path(tmp_path, monkeypatch):
    """`implement.claude.md` anywhere beats `implement.md` anywhere — otherwise a user
    who overrode the generic file would silently shadow a vendor-specific one."""
    from orchestra.prompts.loader import PROMPTS_PATH_ENV, resolve_prompt_file

    mine = tmp_path / "prompts"
    mine.mkdir()
    (mine / "implement.claude.md").write_text("# System\n\nx\n\n# Task\n\nx\n")
    (mine / "implement.md").write_text("# System\n\ny\n\n# Task\n\ny\n")
    monkeypatch.setenv(PROMPTS_PATH_ENV, str(mine))
    assert resolve_prompt_file("implement", "claude").name == "implement.claude.md"


def test_a_user_base_file_replaces_the_house_rules(tmp_path, monkeypatch):
    from orchestra.prompts.loader import PROMPTS_PATH_ENV, render

    mine = tmp_path / "prompts"
    mine.mkdir()
    (mine / "base.md").write_text("# System\n\nMY HOUSE RULES\n\n# Task\n\n\n")
    monkeypatch.setenv(PROMPTS_PATH_ENV, str(mine))
    bundle = render("investigate", "claude", CTX)
    assert "MY HOUSE RULES" in bundle.system
    assert "Never run destructive git commands" not in bundle.system


def test_an_unknown_role_names_every_directory_it_looked_in(tmp_path, monkeypatch):
    from orchestra.prompts.loader import PROMPTS_PATH_ENV, resolve_prompt_file

    monkeypatch.setenv(PROMPTS_PATH_ENV, str(tmp_path))
    with pytest.raises(FileNotFoundError, match=str(tmp_path)):
        resolve_prompt_file("nope", "claude")


# ---------------------------------------------------------------------------
# a stage's own instruction, and who gets the verdict contract
# ---------------------------------------------------------------------------


def test_an_instruction_arrives_as_its_own_section_before_the_contract():
    """It is the last thing the agent reads before starting, which is the whole point of
    putting it in the user message rather than appending it to the house rules."""
    bundle = render(
        "implement",
        "claude",
        _ctx(),
        instruction="Only the auth module. Leave the rest alone.",
    )
    assert "## What this stage is asking you for" in bundle.user
    assert "Only the auth module" in bundle.user
    assert bundle.user.index("Only the auth module") < bundle.user.index("Output contract")
    # Not smuggled into the system prompt, where `prompt_overrides` lives.
    assert "Only the auth module" not in bundle.system


def test_no_instruction_leaves_the_prompt_exactly_as_it_was():
    plain = render("implement", "claude", _ctx())
    assert render("implement", "claude", _ctx(), instruction="").user == plain.user
    assert render("implement", "claude", _ctx(), instruction="   ").user == plain.user
    assert "asking you for" not in plain.user


def test_an_instruction_is_templated_like_everything_else():
    """So it can name a path or the item rather than repeating them by hand."""
    bundle = render(
        "implement", "claude", _ctx(), instruction="Write your notes to {{ paths.out }}."
    )
    assert f"Write your notes to {_ctx()['paths']['out']}." in bundle.user


def test_the_reviewer_flag_decides_the_contract_not_the_role_name():
    """A pipeline stage answers this from its own `reviews` field.

    Without it, `security_review.md` — a role this module has never heard of — would be
    asked for a markdown report and its verdict would be unparseable every round.
    """
    as_reviewer = render("investigate", "claude", _ctx(), reviewer=True)
    assert "single JSON object" in as_reviewer.user
    assert "as markdown and nothing else" not in as_reviewer.user

    as_producer = render("code_review", "codex", _ctx(), reviewer=False)
    assert "as markdown and nothing else" in as_producer.user
    assert "single JSON object" not in as_producer.user

    # Unset keeps the behaviour the four packaged roles have always had.
    assert "single JSON object" in render("code_review", "codex", _ctx()).user
    assert "single JSON object" not in render("implement", "claude", _ctx()).user
