"""The shipped pipeline templates.

A template is a pipeline like any other, so shipping one that cannot run is exactly the
mistake `pipeline.validate` exists to catch — and the only place that would surface is a
user's launch form. These tests are that check.
"""

from __future__ import annotations

import pytest

from orchestra import pipeline as pipe
from orchestra.templates import TEMPLATES, catalogue, template


@pytest.mark.parametrize("name", sorted(TEMPLATES))
def test_every_template_is_a_pipeline_that_could_run(name):
    stages = pipe.validate(template(name), check_prompts=True)
    assert stages, name


@pytest.mark.parametrize("name", sorted(TEMPLATES))
def test_every_template_explains_itself(name):
    entry = TEMPLATES[name]
    assert entry["title"].strip()
    assert entry["description"].strip()


def test_an_unknown_template_names_the_ones_that_exist():
    with pytest.raises(pipe.PipelineError, match="standard"):
        template("no-such-template")


def test_standard_is_the_default_pipeline():
    """The template list has to include the shape the project already had, or picking a
    template is a one-way door out of it."""
    assert template("standard") == [
        stage.model_dump() for stage in pipe.parse(pipe.default_pipeline())
    ]


def test_every_reviewer_is_a_different_vendor_from_what_it_reviews():
    """DECISIONS #2: the independence is the argument for a multi-vendor pipeline at all.

    A shipped template that has Claude review Claude's own diff would quietly undo that,
    and it is the kind of thing that gets introduced by editing one stage's staffing.
    """
    for name in TEMPLATES:
        stages = {s.id: s for s in pipe.parse(template(name))}
        for stage in stages.values():
            if not stage.reviews:
                continue
            reviewed = stages[stage.reviews]
            assert stage.agent.vendor != reviewed.agent.vendor, (
                f"{name}: {stage.id} ({stage.agent.vendor}) reviews "
                f"{reviewed.id}, which is also {reviewed.agent.vendor}"
            )


def test_every_writing_stage_can_actually_write():
    for name in TEMPLATES:
        for stage in pipe.parse(template(name)):
            if stage.writes:
                assert stage.agent.sandbox != "read-only", f"{name}: {stage.id}"


def test_the_tdd_template_asks_its_two_writers_for_different_things():
    """The template that exists to demonstrate the feature has to demonstrate it."""
    stages = {s.id: s for s in pipe.parse(template("tdd"))}
    write, make = stages["write_tests"], stages["implement"]
    assert write.role == make.role == "implement"
    assert write.instruction and make.instruction
    assert write.instruction != make.instruction
    # The reviewer judges the implementation, so a rejection re-runs that and not the tests.
    assert stages["code_review"].reviews == "implement"


def test_the_catalogue_carries_what_a_launch_form_needs():
    rows = catalogue()
    assert {row["name"] for row in rows} == set(TEMPLATES)
    for row in rows:
        assert row["title"] and row["description"] and row["stages"]


def test_the_catalogue_hands_out_copies():
    """The UI edits what it is given; a shared list would edit the template itself."""
    first = catalogue()[0]["stages"]
    first[0]["id"] = "mutated"
    assert catalogue()[0]["stages"][0]["id"] != "mutated"
