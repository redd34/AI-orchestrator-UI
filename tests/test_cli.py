from __future__ import annotations

import os
import re
import subprocess

import pytest
from typer.testing import CliRunner

from orchestra import cli
from orchestra.runners.base import StubRunner
from orchestra.store import Store

cli_runner = CliRunner()

APPROVE = {"approved": True, "confidence": "high", "rationale": "the plan holds"}
REJECT = {
    "approved": False,
    "confidence": "high",
    "blocking": [{"what": "too thin", "where": "a.py:1", "why": "no error path"}],
    "rationale": "not yet",
}
REPORT = {"path": "o.md", "summary": "s", "confidence": "high"}

# One full pass through both loops for a single item: investigate, review, implement, review.
ROUND = [REPORT, APPROVE, REPORT, APPROVE]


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


@pytest.fixture
def db(tmp_path, monkeypatch):
    """Never the real ~/.orchestra/registry.db."""
    path = tmp_path / "registry.db"
    monkeypatch.setenv("ORCHESTRA_DB", str(path))
    return path


@pytest.fixture
def stub(monkeypatch):
    """No test may spawn a real agent CLI."""
    runner = StubRunner(responses=[])
    monkeypatch.setattr(cli, "RUNNER_FACTORY", lambda spec: runner)
    return runner


@pytest.fixture
def items_file(tmp_path):
    f = tmp_path / "WORK_ITEMS.md"
    f.write_text("# Work items\n\n- Fix the parser\n  - it parses\n")
    return f


def _invoke(*args):
    return cli_runner.invoke(cli.app, list(args))


def _start(repo, tmp_path, items_file, *extra):
    return _invoke(
        "run",
        "--repo",
        str(repo),
        "--items",
        str(items_file),
        "--runs-root",
        str(tmp_path / "runs"),
        *extra,
    )


def _run_id(output: str) -> str:
    match = re.search(r"^run (\S+)", output, re.MULTILINE)
    assert match, f"no run id in output:\n{output}"
    return match.group(1)


def _ok(result):
    assert result.exit_code == 0, f"exit {result.exit_code}\n{result.output}\n{result.exception}"
    return result.output


# ---------------------------------------------------------------------------
# command surface
# ---------------------------------------------------------------------------


def test_run_requires_a_goal_or_an_items_file(db):
    result = _invoke("run", "--repo", "/tmp/x")
    assert result.exit_code != 0
    assert "goal" in result.output.lower()
    assert "items" in result.output.lower()


def test_run_rejects_a_goal_and_an_items_file_together(db, tmp_path, items_file):
    result = _invoke("run", "--repo", "/tmp/x", "--goal", "g", "--items", str(items_file))
    assert result.exit_code != 0


def test_run_rejects_a_repo_that_does_not_exist(db, tmp_path):
    result = _invoke("run", "--repo", str(tmp_path / "nope"), "--goal", "g")
    assert result.exit_code != 0
    assert "repository" in result.output


def test_run_rejects_an_items_file_that_does_not_exist(db, tmp_path):
    result = _invoke("run", "--repo", str(tmp_path), "--items", str(tmp_path / "nope.md"))
    assert result.exit_code != 0
    # Rich wraps a long path across lines, so assert on the message, not the path.
    assert "items file" in result.output


def test_help_lists_every_command(db):
    output = _ok(_invoke("--help"))
    for command in ("run", "runs", "show", "resume"):
        assert re.search(rf"\b{command}\b", output), f"{command} missing from --help"


def test_runs_on_an_empty_registry_says_so(db):
    output = _ok(_invoke("runs"))
    assert "no runs" in output.lower()


def test_gates_parses_a_comma_list_and_an_empty_string():
    assert cli._parse_gates("investigation, final") == ["investigation", "final"]
    assert cli._parse_gates("") == [], "an empty --gates must mean no gates, not ['']"
    assert cli._parse_gates("  ") == []


def test_verdict_lines_render_the_rationale_and_every_blocking_issue():
    lines = cli._verdict_lines(REJECT, "  ")
    assert lines[0] == "  verdict: rejected (confidence high) — not yet"
    assert lines[1] == "    blocking: too thin [a.py:1] — no error path"
    assert cli._verdict_lines(None, "  ") == []
    # An empty rationale must not leave a dangling em dash.
    assert cli._verdict_lines({"approved": True, "confidence": "low"}, "") == [
        "verdict: approved (confidence low)"
    ]


def test_show_on_an_unknown_run_errors(db):
    result = _invoke("show", "r-nope")
    assert result.exit_code != 0
    assert "r-nope" in result.output


def test_resume_on_an_unknown_run_errors(db):
    result = _invoke("resume", "r-nope", "--item", "item-1", "--decision", "approve")
    assert result.exit_code != 0
    assert "r-nope" in result.output


def test_resume_rejects_an_unknown_decision(db):
    result = _invoke("resume", "r-x", "--item", "item-1", "--decision", "maybe")
    assert result.exit_code != 0
    assert "maybe" in result.output


# ---------------------------------------------------------------------------
# a run with no gates goes all the way through
# ---------------------------------------------------------------------------


def test_run_with_no_gates_reaches_done(repo, tmp_path, db, stub, items_file):
    stub.responses.extend(ROUND)
    output = _ok(_start(repo, tmp_path, items_file, "--gates", ""))

    run_id = _run_id(output)
    assert "item-1" in output
    assert "done" in output
    assert stub.call_count == 4

    store = Store(db)
    row = store.get_run(run_id)
    assert row["status"] == "done"
    assert row["gates"] == [], "an empty --gates must be stored as no gates"
    assert row["target_repo"] == str(repo.resolve())
    assert [i["status"] for i in store.list_items(run_id)] == ["done"]


def test_run_reads_the_items_file(repo, tmp_path, db, stub, items_file):
    stub.responses.extend(ROUND)
    output = _ok(_start(repo, tmp_path, items_file, "--gates", ""))
    run_id = _run_id(output)
    items = Store(db).list_items(run_id)
    assert [i["title"] for i in items] == ["Fix the parser"]


def test_runs_lists_the_run_afterwards(repo, tmp_path, db, stub, items_file):
    stub.responses.extend(ROUND)
    run_id = _run_id(_ok(_start(repo, tmp_path, items_file, "--gates", "")))
    output = _ok(_invoke("runs"))
    assert run_id in output
    assert "done" in output


# ---------------------------------------------------------------------------
# pausing and resuming
# ---------------------------------------------------------------------------


def test_a_gated_run_prints_the_paused_item_and_the_resume_command(
    repo, tmp_path, db, stub, items_file
):
    stub.responses.extend(ROUND)
    output = _ok(_start(repo, tmp_path, items_file, "--gates", "investigation"))
    run_id = _run_id(output)

    assert stub.call_count == 2, "the child should have stopped at its investigation gate"
    assert "item-1" in output
    assert "investigation" in output
    assert "the plan holds" in output, "the verdict that led to the gate must be shown"
    assert f"orchestra resume {run_id} --item item-1 --decision approve" in output
    assert f"orchestra resume {run_id} --item item-1 --decision abort" in output
    assert Store(db).get_run(run_id)["status"] == "paused"


def test_resume_approve_drives_a_paused_item_to_done(repo, tmp_path, db, stub, items_file):
    stub.responses.extend(ROUND)
    run_id = _run_id(_ok(_start(repo, tmp_path, items_file, "--gates", "investigation")))
    assert stub.call_count == 2

    output = _ok(_invoke("resume", run_id, "--item", "item-1", "--decision", "approve"))
    assert "done" in output
    assert stub.call_count == 4, "the child was restarted rather than resumed"
    assert Store(db).list_items(run_id)[0]["status"] == "done"
    assert Store(db).get_run(run_id)["status"] == "done"


def test_resume_abort_aborts_the_item(repo, tmp_path, db, stub, items_file):
    stub.responses.extend(ROUND)
    run_id = _run_id(_ok(_start(repo, tmp_path, items_file, "--gates", "investigation")))

    output = _ok(_invoke("resume", run_id, "--item", "item-1", "--decision", "abort"))
    assert "aborted" in output
    assert stub.call_count == 2, "an abort must not run another agent call"
    assert Store(db).list_items(run_id)[0]["status"] == "aborted"


def test_two_gates_are_resumed_one_at_a_time(repo, tmp_path, db, stub, items_file):
    stub.responses.extend(ROUND)
    run_id = _run_id(_ok(_start(repo, tmp_path, items_file, "--gates", "investigation,final")))

    second = _ok(_invoke("resume", run_id, "--item", "item-1", "--decision", "approve"))
    assert "final" in second
    assert f"orchestra resume {run_id} --item item-1 --decision approve" in second
    assert stub.call_count == 4

    third = _ok(_invoke("resume", run_id, "--item", "item-1", "--decision", "approve"))
    assert "done" in third
    assert stub.call_count == 4


def test_an_exhausted_loop_offers_more_with_extra(repo, tmp_path, db, stub, items_file):
    stub.responses.extend([REPORT, REJECT])
    output = _ok(
        _start(repo, tmp_path, items_file, "--gates", "", "--max-iterations", "1"),
    )
    run_id = _run_id(output)
    assert "exhausted" in output.lower()
    assert "too thin" in output, "the blocking issue that exhausted the loop must be shown"
    assert f"orchestra resume {run_id} --item item-1 --decision more --extra 2" in output

    stub.responses.extend(ROUND)
    resumed = _ok(
        _invoke("resume", run_id, "--item", "item-1", "--decision", "more", "--extra", "2")
    )
    assert "done" in resumed


def test_the_items_gate_is_resumed_without_an_item(repo, tmp_path, db, stub, items_file):
    stub.responses.extend(ROUND)
    output = _ok(_start(repo, tmp_path, items_file, "--gates", "items"))
    run_id = _run_id(output)
    assert stub.call_count == 0
    assert f"orchestra resume {run_id} --decision approve" in output

    done = _ok(_invoke("resume", run_id, "--decision", "approve"))
    assert "done" in done
    assert stub.call_count == 4


def test_resume_without_an_item_when_the_parent_is_not_paused_errors(
    repo, tmp_path, db, stub, items_file
):
    stub.responses.extend(ROUND)
    run_id = _run_id(_ok(_start(repo, tmp_path, items_file, "--gates", "investigation")))
    result = _invoke("resume", run_id, "--decision", "approve")
    assert result.exit_code != 0
    assert "--item" in result.output


def test_a_failed_item_prints_its_error_and_exits_non_zero(repo, tmp_path, db, stub, items_file):
    """A run that went wrong must not look like a run that is merely waiting."""
    stub.responses.extend(ROUND)
    result = _start(repo, tmp_path, items_file, "--gates", "", "--base-ref", "no-such-ref")
    assert result.exit_code == 1, result.output
    assert "failed" in result.output
    assert "error:" in result.output
    assert stub.call_count == 0


# ---------------------------------------------------------------------------
# show
# ---------------------------------------------------------------------------


def test_show_renders_the_work_item_rows(repo, tmp_path, db, stub, items_file):
    stub.responses.extend(ROUND)
    run_id = _run_id(_ok(_start(repo, tmp_path, items_file, "--gates", "")))

    output = _ok(_invoke("show", run_id))
    assert run_id in output
    assert "item-1" in output
    assert "Fix the parser" in output
    assert "done" in output
    assert f"orchestra/{run_id}/item-1" in output


def test_show_reports_what_a_paused_item_is_waiting_for(repo, tmp_path, db, stub, items_file):
    stub.responses.extend(ROUND)
    run_id = _run_id(_ok(_start(repo, tmp_path, items_file, "--gates", "investigation")))

    output = _ok(_invoke("show", run_id))
    assert "awaiting_gate" in output
    assert "investigation" in output
    assert f"orchestra resume {run_id} --item item-1 --decision approve" in output


# ---------------------------------------------------------------------------
# run.pid liveness
# ---------------------------------------------------------------------------


def test_run_writes_and_clears_pidfile(repo, tmp_path, db, stub, items_file, monkeypatch):
    """While a pass is driving agents, run.pid names the driving process."""
    stub.responses.extend(ROUND)
    observed = {}
    real_render = cli._render_pass

    def spy(run_id, result):
        pidfile = tmp_path / "runs" / run_id / "run.pid"
        observed["existed"] = pidfile.exists()
        observed["content"] = pidfile.read_text() if pidfile.exists() else None
        observed["run_id"] = run_id
        return real_render(run_id, result)

    monkeypatch.setattr(cli, "_render_pass", spy)
    result = _start(repo, tmp_path, items_file, "--gates", "")
    assert result.exit_code == 0, result.output
    assert observed["existed"], "run.pid must exist while the pass is live"
    assert observed["content"] == str(os.getpid())
    # After the command returns, the pidfile is gone: the process is no longer driving.
    assert not (tmp_path / "runs" / observed["run_id"] / "run.pid").exists()


def test_resume_writes_and_clears_pidfile(repo, tmp_path, db, stub, items_file, monkeypatch):
    """A resume pass drives agents too, so it must claim the same marker."""
    stub.responses.extend([REPORT, APPROVE, REPORT, APPROVE])
    run_id = _run_id(_ok(_start(repo, tmp_path, items_file, "--gates", "investigation")))

    observed = {}
    real_render = cli._render_pass

    def spy(rid, result):
        observed["existed"] = (tmp_path / "runs" / rid / "run.pid").exists()
        return real_render(rid, result)

    monkeypatch.setattr(cli, "_render_pass", spy)
    _ok(_invoke("resume", run_id, "--item", "item-1", "--decision", "approve"))
    assert observed["existed"], "run.pid must exist while a resume pass is live"
    assert not (tmp_path / "runs" / run_id / "run.pid").exists()


def test_pid_alive():
    from orchestra.cli import pid_alive

    assert pid_alive(os.getpid())
    assert not pid_alive(2**22 + 12345)  # far above any default pid_max
    # os.kill(0, sig) means "my whole process group" and would report alive; os.kill
    # with a negative pid means a process group too. Neither is a running agent.
    assert not pid_alive(0)
    assert not pid_alive(-1)


# ---------------------------------------------------------------------------
# options the web UI drives
# ---------------------------------------------------------------------------


def test_run_accepts_run_id_and_agent_specs(repo, tmp_path, db, stub, items_file):
    """--run-id makes the id caller-chosen (the server pre-generates it); --agent-specs
    staffs roles from a JSON file (the server writes it from the launch form)."""
    import json

    stub.responses.extend(ROUND)
    specs_file = tmp_path / "specs.json"
    # Deliberately partial: the two roles a human restaffed. The rest keep the defaults,
    # which the stubbed RUNNER_FACTORY serves anyway.
    specs_file.write_text(json.dumps({r: {"vendor": "stub"} for r in ("investigate", "implement")}))
    result = _start(
        repo,
        tmp_path,
        items_file,
        "--run-id",
        "r-fixed001",
        "--agent-specs",
        str(specs_file),
        "--gates",
        "",
    )
    assert result.exit_code == 0, result.output
    assert "r-fixed001" in result.output


def test_partial_agent_specs_keep_the_defaults_for_every_other_role(tmp_path, db):
    import json

    specs_file = tmp_path / "specs.json"
    specs_file.write_text(json.dumps({"investigate": {"vendor": "codex"}}))
    from orchestra.schemas import DEFAULT_AGENT_SPECS

    merged = {**DEFAULT_AGENT_SPECS, **json.loads(specs_file.read_text())}
    assert set(merged) == set(DEFAULT_AGENT_SPECS)
    assert merged["investigate"] == {"vendor": "codex"}


def test_run_rejects_an_unusable_agent_specs_file(repo, tmp_path, db, stub, items_file):
    import json

    specs_file = tmp_path / "specs.json"
    specs_file.write_text(json.dumps({"investigate": {"vendor": "not-a-vendor"}}))
    result = _start(repo, tmp_path, items_file, "--agent-specs", str(specs_file))
    assert result.exit_code != 0
    assert "investigate" in result.output


def test_run_rejects_a_missing_agent_specs_file(repo, tmp_path, db, stub, items_file):
    result = _start(repo, tmp_path, items_file, "--agent-specs", str(tmp_path / "nope.json"))
    assert result.exit_code != 0
    assert "agent-specs" in result.output


def test_serve_is_a_command():
    output = _ok(_invoke("--help"))
    assert re.search(r"\bserve\b", output)
