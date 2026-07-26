"""How deeply the next `code_review` thinks.

Depth *is* `AgentSpec.effort` — no parallel concept, because effort is the knob both
vendors already understand. The ladder is `low → medium → default`, where `default` is
`None` and means "pass no level at all": the vendor CLI and the `code-review` skill use
their own built-in defaults, and its timeout is the longest one (see `resolve_timeout`).

`high`, `xhigh` and `max` are deliberately unreachable from here. This logic exists to
stop a one-line fix buying the same review as a thousand-line change; it is a cap, not a
licence to spend more than the operator staffed.

Two signals, and deliberately only two. Rejection count and prior-verdict confidence are
not used: depth follows the change, not the loop — a change that is small on its third
round is still small.
"""

from __future__ import annotations

import re

from orchestra.schemas import DEPTH_LADDER, Effort

# What the implementer writes in local/dev_notes.md to ask for a deeper review. Matched
# loosely (whitespace, case) because an agent will not reproduce it byte for byte, but
# still anchored to the comment syntax so the phrase "depth: low" in prose is not a vote.
DEPTH_MARKER = "<!-- depth: {level} -->"
_MARKER = re.compile(r"<!--\s*depth\s*:\s*([a-z]+)\s*-->", re.IGNORECASE)

# Changed lines below which a review drops a rung. Boundaries are inclusive at the top of
# each band: <50 is low, 50–500 is medium, >500 is the default rung.
SMALL_DIFF = 50
LARGE_DIFF = 500

# Spelling of the top rung in a marker. `None` has no natural written form, and an agent
# told to write "default" produces something a human reading the notes can also follow.
_DEFAULT_WORD = "default"


def changed_lines(diff: str) -> int:
    """Added plus removed lines in a unified diff.

    `---`/`+++` open every file section, so counting them would inflate a one-line change
    by three — enough to push the smallest diffs into the next band.
    """
    return sum(
        1
        for line in diff.splitlines()
        if (line.startswith(("+", "-")) and not line.startswith(("+++", "---")))
    )


def _rung(level: Effort | None | str) -> int | None:
    """The ladder index of a written level, or None if it is not on the ladder."""
    if isinstance(level, str):
        level = level.strip().lower()
        if level == _DEFAULT_WORD:
            return len(DEPTH_LADDER) - 1
    try:
        return DEPTH_LADDER.index(level)  # type: ignore[arg-type]
    except ValueError:
        return None


def marker_rung(notes: str) -> int | None:
    """The highest rung the implementer asked for, or None if it asked for nothing.

    Highest, not last: several rounds each leave a marker behind, and a later round
    naming a lower rung must not undo an earlier request for more scrutiny.

    A marker naming a rung off the ladder — `xhigh`, or a word an agent invented — is
    ignored rather than honoured, or the implementer could escalate straight past the
    ceiling the operator set.
    """
    rungs = [r for m in _MARKER.findall(notes or "") if (r := _rung(m)) is not None]
    return max(rungs) if rungs else None


def choose_depth(
    diff: str,
    *,
    notes: str = "",
    ceiling: Effort | None = None,
) -> Effort | None:
    """The effort the next `code_review` runs at.

    Size sets the level; the implementer's marker may **raise** it, never lower it; the
    ceiling clamps the result. That ordering is the whole design: the agent under review
    can ask for more scrutiny and never less, and the operator's budget still wins.

    `ceiling` is the effort the role was staffed at. One above the ladder — a role left at
    `xhigh` — is treated as the top rung, which keeps the invariant that nothing here ever
    names `high`, `xhigh` or `max`.
    """
    count = changed_lines(diff)
    rung = 0 if count < SMALL_DIFF else 1 if count <= LARGE_DIFF else 2

    asked = marker_rung(notes)
    if asked is not None:
        rung = max(rung, asked)

    cap = _rung(ceiling)
    rung = min(rung, len(DEPTH_LADDER) - 1 if cap is None else cap)
    return DEPTH_LADDER[rung]
