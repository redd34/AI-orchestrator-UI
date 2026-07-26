"""Ready-made pipelines, and the vocabulary the launch form offers.

These are starting points, not a menu: every one of them is a plain list of stages that
the UI drops into its builder for you to reorder, restaff and re-word. They exist because
the interesting thing about a pipeline is the *shape* — two reviewers with different
briefs, tests written before the implementation, a plan with no implementation at all —
and none of that is discoverable from an empty form.

Where the vendors sit is deliberate. A reviewer is a different vendor from the producer it
reviews, because that independence is the whole argument for a multi-vendor pipeline
(DECISIONS #2): Codex reads Claude's diff cold rather than reading Claude's summary of it.
Change the staffing freely — just keep the reviewer someone else.
"""

from __future__ import annotations

from typing import Any

from orchestra.pipeline import PipelineError, default_pipeline, validate

CLAUDE: dict[str, Any] = {"vendor": "claude", "effort": "high", "sandbox": "read-only"}
CLAUDE_WRITE: dict[str, Any] = {"vendor": "claude", "effort": "high", "sandbox": "workspace-write"}
CODEX: dict[str, Any] = {
    "vendor": "codex",
    "model": "gpt-5.6-sol",
    "effort": "xhigh",
    "sandbox": "read-only",
}
CODEX_WRITE: dict[str, Any] = {
    "vendor": "codex",
    "model": "gpt-5.6-sol",
    "effort": "high",
    "sandbox": "workspace-write",
}
CURSOR: dict[str, Any] = {"vendor": "cursor", "effort": "high", "sandbox": "read-only"}
CURSOR_WRITE: dict[str, Any] = {"vendor": "cursor", "effort": "high", "sandbox": "workspace-write"}


TEMPLATES: dict[str, dict[str, Any]] = {
    "standard": {
        "title": "Standard — plan, review, build, review",
        "description": (
            "The default. Claude plans and builds, Codex reviews both, with a human gate "
            "after the plan and before the branch is kept."
        ),
        "stages": default_pipeline(),
    },
    "quick": {
        "title": "Quick fix — build and review",
        "description": (
            "No investigation. For work small enough that a plan would cost more than it "
            "saves: a typo, a version bump, a one-line guard."
        ),
        "stages": default_pipeline(skip_investigation=True),
    },
    "plan-only": {
        "title": "Plan only — investigate and review, write no code",
        "description": (
            "Stops after an approved plan. Use it to decide whether the work is worth "
            "doing before paying for the implementation."
        ),
        "stages": [
            {"id": "investigate", "role": "investigate", "agent": CLAUDE},
            {
                "id": "investigation_review",
                "role": "investigation_review",
                "agent": CODEX,
                "reviews": "investigate",
                "gate": "final",
            },
        ],
    },
    "tdd": {
        "title": "Test first — write failing tests, then make them pass",
        "description": (
            "Two implementation stages with different briefs. The first writes tests that "
            "fail; the second is told not to touch them. It is the clearest example of "
            "asking one vendor for a specific part of the job."
        ),
        "stages": [
            {"id": "investigate", "role": "investigate", "agent": CLAUDE},
            {
                "id": "investigation_review",
                "role": "investigation_review",
                "agent": CODEX,
                "reviews": "investigate",
                "gate": "investigation",
            },
            {
                "id": "write_tests",
                "role": "implement",
                "agent": CLAUDE_WRITE,
                "writes": True,
                "instruction": (
                    "Write ONLY the tests, from the approved plan's Tests section. No "
                    "production code, no stubs beyond what the tests must import. Run them "
                    "and report the failure output verbatim — a test that passes now is a "
                    "test that proves nothing, and saying so is more useful than fixing it."
                ),
            },
            {
                "id": "implement",
                "role": "implement",
                "agent": CLAUDE_WRITE,
                "writes": True,
                "instruction": (
                    "The failing tests are already written and are the specification. Make "
                    "them pass with the smallest correct change. Do not edit, weaken or "
                    "delete a test — if one is genuinely wrong, leave it and say so."
                ),
            },
            {
                "id": "code_review",
                "role": "code_review",
                "agent": CODEX,
                "reviews": "implement",
                "gate": "final",
            },
        ],
    },
    "two-reviewers": {
        "title": "Two reviewers — correctness, then security",
        "description": (
            "One implementation, reviewed twice by different vendors with different briefs. "
            "Either can send the work back; each rejection re-runs the implementation. The "
            "security pass is staffed with Cursor, whose runner flags are unverified — swap "
            "it to codex if that bites."
        ),
        "stages": [
            {"id": "investigate", "role": "investigate", "agent": CLAUDE},
            {
                "id": "investigation_review",
                "role": "investigation_review",
                "agent": CODEX,
                "reviews": "investigate",
                "gate": "investigation",
            },
            {"id": "implement", "role": "implement", "agent": CLAUDE_WRITE, "writes": True},
            {
                "id": "correctness_review",
                "role": "code_review",
                "agent": CODEX,
                "reviews": "implement",
                "instruction": (
                    "Correctness and tests only. Trace one real call path end to end. "
                    "Leave style, naming and structure to the next reviewer — do not "
                    "block on them."
                ),
            },
            {
                "id": "security_review",
                "role": "code_review",
                "agent": CURSOR,
                "reviews": "implement",
                "gate": "final",
                "instruction": (
                    "Security and data handling only: injection, path traversal, secrets "
                    "reaching a log, authorisation checks that moved, unvalidated input "
                    "crossing a trust boundary. Block only on something exploitable, and "
                    "say how it would be exploited."
                ),
            },
        ],
    },
    "codex-builds": {
        "title": "Codex builds, Claude reviews",
        "description": (
            "The standard pipeline with the vendors swapped, for work where you want the "
            "other model's instincts on the implementation."
        ),
        "stages": [
            {"id": "investigate", "role": "investigate", "agent": CODEX},
            {
                "id": "investigation_review",
                "role": "investigation_review",
                "agent": CLAUDE,
                "reviews": "investigate",
                "gate": "investigation",
            },
            {"id": "implement", "role": "implement", "agent": CODEX_WRITE, "writes": True},
            {
                "id": "code_review",
                "role": "code_review",
                "agent": CLAUDE,
                "reviews": "implement",
                "gate": "final",
            },
        ],
    },
    "cursor-builds": {
        "title": "Cursor builds, Claude and Codex review",
        "description": (
            "Cursor implements against an approved plan. Its runner's flags have never "
            "been verified against a real cursor-agent binary — expect to fix them."
        ),
        "stages": [
            {"id": "investigate", "role": "investigate", "agent": CLAUDE},
            {
                "id": "investigation_review",
                "role": "investigation_review",
                "agent": CODEX,
                "reviews": "investigate",
                "gate": "investigation",
            },
            {"id": "implement", "role": "implement", "agent": CURSOR_WRITE, "writes": True},
            {
                "id": "code_review",
                "role": "code_review",
                "agent": CODEX,
                "reviews": "implement",
                "gate": "final",
            },
        ],
    },
}


def template(name: str) -> list[dict]:
    """One template's stages, validated. Raises `PipelineError` on an unknown name.

    Validated on the way out rather than at import: a template is a pipeline like any
    other, and shipping one that cannot run is exactly the mistake `validate` exists to
    catch. `tests/test_templates.py` runs this over every name.
    """
    entry = TEMPLATES.get(name)
    if entry is None:
        raise PipelineError(f"unknown pipeline template {name!r}; try one of {sorted(TEMPLATES)}")
    return [stage.model_dump() for stage in validate(entry["stages"])]


def catalogue() -> list[dict]:
    """Every template, in a shape the launch form can render directly."""
    return [
        {
            "name": name,
            "title": entry["title"],
            "description": entry["description"],
            "stages": template(name),
        }
        for name, entry in TEMPLATES.items()
    ]
