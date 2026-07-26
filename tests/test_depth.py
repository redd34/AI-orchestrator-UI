"""Review depth: how deeply the next code_review thinks.

Depth *is* `AgentSpec.effort`, on a three-rung ladder — low → medium → default, where
`default` is `None` and means "pass no level at all". `high`, `xhigh` and `max` are never
produced here: this logic may cap a review, never escalate one past what was staffed.
"""

from __future__ import annotations

import pytest

from orchestra.depth import DEPTH_MARKER, changed_lines, choose_depth, marker_rung


def _diff(lines: int) -> str:
    body = "".join(f"+line {i}\n" for i in range(lines))
    return "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n" + body


# --- counting --------------------------------------------------------------


def test_diff_headers_are_not_counted_as_changed_lines():
    """`---` and `+++` open every file section; counting them would inflate a one-line
    change by three and push small diffs into the next band."""
    assert changed_lines(_diff(4)) == 4


def test_removed_lines_count_too():
    diff = "--- a/a.py\n+++ b/a.py\n@@\n-gone\n-also gone\n+new\n"
    assert changed_lines(diff) == 3


def test_an_empty_diff_counts_zero():
    assert changed_lines("") == 0


# --- the size bands --------------------------------------------------------


@pytest.mark.parametrize(
    ("lines", "expected"),
    [(0, "low"), (1, "low"), (49, "low"), (50, "medium"), (500, "medium"), (501, None)],
)
def test_size_bands(lines, expected):
    assert choose_depth(_diff(lines)) == expected


# --- the implementer's marker ----------------------------------------------


def test_the_marker_raises_a_level():
    notes = f"## implement v1\nsubtle concurrency\n{DEPTH_MARKER.format(level='medium')}\n"
    assert choose_depth(_diff(10)) == "low"
    assert choose_depth(_diff(10), notes=notes) == "medium"


def test_the_marker_can_raise_all_the_way_to_default():
    assert choose_depth(_diff(10), notes="<!-- depth: default -->") is None


def test_the_marker_can_never_lower_a_level():
    """The agent under review can ask for more scrutiny and never less. Without this an
    implementer could mark its own work trivial and shrink its own review."""
    assert choose_depth(_diff(600)) is None
    assert choose_depth(_diff(600), notes="<!-- depth: low -->") is None
    assert choose_depth(_diff(200), notes="<!-- depth: low -->") == "medium"


def test_a_marker_naming_a_rung_off_the_ladder_is_ignored():
    """`high`/`xhigh`/`max` are not on the ladder, and an implementer must not be able to
    escalate its review past the ceiling by naming one."""
    for level in ("high", "xhigh", "max", "thorough", ""):
        assert choose_depth(_diff(10), notes=f"<!-- depth: {level} -->") == "low"


def test_the_marker_is_matched_loosely_but_not_in_prose():
    assert choose_depth(_diff(10), notes="<!--depth:medium-->") == "medium"
    assert choose_depth(_diff(10), notes="<!--   DEPTH:  Medium   -->") == "medium"
    assert choose_depth(_diff(10), notes="I would like depth: medium please") == "low"


def test_the_highest_marker_wins_when_several_rounds_have_left_one():
    notes = "## implement v1\n<!-- depth: default -->\n## implement v2\n<!-- depth: low -->\n"
    assert choose_depth(_diff(10), notes=notes) is None


# --- the ceiling -----------------------------------------------------------


def test_the_ceiling_clamps_a_computed_level():
    assert choose_depth(_diff(600), ceiling="low") == "low"
    assert choose_depth(_diff(600), ceiling="medium") == "medium"


def test_the_ceiling_clamps_the_marker_too():
    """Otherwise the marker is an escape hatch out of the operator's own budget."""
    assert choose_depth(_diff(10), notes="<!-- depth: default -->", ceiling="low") == "low"


def test_the_ceiling_never_raises_a_level():
    assert choose_depth(_diff(10), ceiling=None) == "low"
    assert choose_depth(_diff(10), ceiling="medium") == "low"


def test_a_ceiling_above_the_ladder_is_the_top_of_the_ladder():
    """A role staffed at xhigh has a ceiling this logic cannot express. Treating it as the
    top rung keeps the invariant that depth selection never *names* high/xhigh/max."""
    for ceiling in ("high", "xhigh", "max"):
        assert choose_depth(_diff(600), ceiling=ceiling) is None
        assert choose_depth(_diff(10), ceiling=ceiling) == "low"


def test_no_input_ever_produces_a_rung_off_the_ladder():
    for lines in (0, 49, 50, 500, 501):
        for notes in ("", "<!-- depth: max -->", "<!-- depth: default -->"):
            for ceiling in (None, "low", "medium", "high", "xhigh", "max"):
                assert choose_depth(_diff(lines), notes=notes, ceiling=ceiling) in {
                    "low",
                    "medium",
                    None,
                }


def test_the_shipped_notes_heading_is_not_itself_a_depth_request():
    """The heading is inside the file the parser reads, so an example marker in it would
    be indistinguishable from a real one — and would silently raise every review."""
    from orchestra.workspace import NOTES_HEADING

    assert marker_rung(NOTES_HEADING) is None
