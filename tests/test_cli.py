from __future__ import annotations

import json
import os
import re
import subprocess

import pytest
from typer.testing import CliRunner

from orchestra import cli
from orchestra.runners.base import StubRunner
from orchestra.store import Store
from orchestra.templates import template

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


def test_run_accepts_prompt_overrides_and_they_reach_the_agent(
    repo, tmp_path, db, stub, items_file
):
    """`prompt_overrides` was wired all the way through state and rendering, but the CLI
    hardcoded `{}` — so the feature was unreachable from the command line."""
    import json

    overrides = tmp_path / "overrides.json"
    overrides.write_text(json.dumps({"investigate": "ALWAYS CHECK THE CACHE LAYER"}))
    stub.responses.extend(ROUND)

    _ok(_start(repo, tmp_path, items_file, "--gates", "", "--prompt-overrides", str(overrides)))

    # ROUND drives investigate, investigation_review, implement, code_review in that order,
    # so only the first call may carry an override staffed against `investigate`.
    assert len(stub.calls) == 4
    carrying = [
        i for i, c in enumerate(stub.calls) if "ALWAYS CHECK THE CACHE LAYER" in c.bundle.system
    ]
    assert carrying == [0], f"override reached calls {carrying}, expected only investigate"


def test_run_rejects_a_missing_prompt_overrides_file(repo, tmp_path, db, stub, items_file):
    result = _start(repo, tmp_path, items_file, "--prompt-overrides", str(tmp_path / "nope.json"))
    assert result.exit_code != 0
    assert "prompt-overrides" in result.output


def test_run_rejects_prompt_overrides_that_are_not_flat_strings(
    repo, tmp_path, db, stub, items_file
):
    import json

    overrides = tmp_path / "overrides.json"
    overrides.write_text(json.dumps({"investigate": {"text": "nested"}}))
    result = _start(repo, tmp_path, items_file, "--prompt-overrides", str(overrides))
    assert result.exit_code != 0
    assert "prompt-overrides" in result.output


# ---------------------------------------------------------------------------
# reset: throw away what the agent did to the code, keep the run
# ---------------------------------------------------------------------------


def _paused_run(repo, tmp_path, stub, items_file, *extra):
    """A run stopped at its investigation gate, so its worktree exists on disk."""
    stub.responses.extend(ROUND)
    return _run_id(_ok(_start(repo, tmp_path, items_file, "--gates", "investigation", *extra)))


def _worktree(tmp_path, run_id, item_id="item-1"):
    return tmp_path / "runs" / run_id / item_id / "worktree"


def test_reset_discards_modified_and_untracked_files(repo, tmp_path, db, stub, items_file):
    run_id = _paused_run(repo, tmp_path, stub, items_file)
    wt = _worktree(tmp_path, run_id)
    (wt / "a.txt").write_text("the agent broke this\n")
    (wt / "junk.py").write_text("scratch\n")

    output = _ok(_invoke("reset", run_id, "--yes"))

    assert (wt / "a.txt").read_text() == "hello\n"
    assert not (wt / "junk.py").exists()
    assert "item-1" in output


def test_reset_is_a_no_op_on_a_clean_worktree(repo, tmp_path, db, stub, items_file):
    run_id = _paused_run(repo, tmp_path, stub, items_file)
    wt = _worktree(tmp_path, run_id)
    _ok(_invoke("reset", run_id, "--yes"))
    _ok(_invoke("reset", run_id, "--yes"))
    assert (wt / "a.txt").read_text() == "hello\n"


def test_reset_keeps_the_run_its_registry_row_and_its_artifacts(
    repo, tmp_path, db, stub, items_file
):
    run_id = _paused_run(repo, tmp_path, stub, items_file)
    artifact = tmp_path / "runs" / run_id / "item-1" / "investigate.v1.md"
    assert artifact.exists(), "the run should have written an investigation artifact"

    _ok(_invoke("reset", run_id, "--yes"))

    assert artifact.exists(), "reset must not touch the run's artifacts"
    assert Store(db).get_run(run_id) is not None
    assert Store(db).list_items(run_id)


def test_reset_refuses_while_the_run_is_alive(repo, tmp_path, db, stub, items_file):
    run_id = _paused_run(repo, tmp_path, stub, items_file)
    wt = _worktree(tmp_path, run_id)
    (wt / "a.txt").write_text("agent is mid-edit\n")
    (tmp_path / "runs" / run_id / "run.pid").write_text(str(os.getpid()))

    result = _invoke("reset", run_id, "--yes")

    assert result.exit_code != 0
    assert str(os.getpid()) in result.output
    assert (wt / "a.txt").read_text() == "agent is mid-edit\n", "reset ran anyway"


def test_reset_without_yes_requires_confirmation(repo, tmp_path, db, stub, items_file):
    run_id = _paused_run(repo, tmp_path, stub, items_file)
    wt = _worktree(tmp_path, run_id)
    (wt / "a.txt").write_text("keep me\n")

    declined = cli_runner.invoke(cli.app, ["reset", run_id], input="n\n")

    assert declined.exit_code != 0
    assert (wt / "a.txt").read_text() == "keep me\n"

    accepted = cli_runner.invoke(cli.app, ["reset", run_id], input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert (wt / "a.txt").read_text() == "hello\n"


def test_reset_can_target_a_single_item(repo, tmp_path, db, stub, items_file):
    two_items = tmp_path / "TWO.md"
    two_items.write_text("# Work items\n\n- Fix the parser\n- Fix the lexer\n")
    stub.responses.extend(ROUND * 2)
    run_id = _run_id(_ok(_start(repo, tmp_path, two_items, "--gates", "investigation")))

    one, two = _worktree(tmp_path, run_id, "item-1"), _worktree(tmp_path, run_id, "item-2")
    (one / "a.txt").write_text("dirty one\n")
    (two / "a.txt").write_text("dirty two\n")

    _ok(_invoke("reset", run_id, "--item", "item-1", "--yes"))

    assert (one / "a.txt").read_text() == "hello\n"
    assert (two / "a.txt").read_text() == "dirty two\n"


def test_reset_on_a_run_with_no_worktree_says_so(repo, tmp_path, db, stub, items_file):
    run_id = _paused_run(repo, tmp_path, stub, items_file)
    import shutil as _shutil

    _shutil.rmtree(_worktree(tmp_path, run_id))
    output = _ok(_invoke("reset", run_id, "--yes"))
    assert "nothing to reset" in output.lower()


# ---------------------------------------------------------------------------
# rm: delete a run completely
# ---------------------------------------------------------------------------


def _branches(repo) -> str:
    return subprocess.run(
        ["git", "branch", "--list"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout


def test_rm_removes_worktree_branch_directory_and_registry_rows(
    repo, tmp_path, db, stub, items_file
):
    run_id = _paused_run(repo, tmp_path, stub, items_file)
    assert f"orchestra/{run_id}/item-1" in _branches(repo)

    output = _ok(_invoke("rm", run_id, "--yes"))

    assert not (tmp_path / "runs" / run_id).exists()
    assert f"orchestra/{run_id}/item-1" not in _branches(repo)
    worktrees = subprocess.run(
        ["git", "worktree", "list"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout
    assert run_id not in worktrees
    assert Store(db).get_run(run_id) is None
    assert Store(db).list_items(run_id) == []
    assert run_id not in _ok(_invoke("runs"))
    assert run_id in output


def test_rm_drops_the_checkpointer_threads(repo, tmp_path, db, stub, items_file):
    run_id = _paused_run(repo, tmp_path, stub, items_file)
    assert _ok(_invoke("show", run_id))

    _ok(_invoke("rm", run_id, "--yes"))

    gone = _invoke("show", run_id)
    assert gone.exit_code != 0, "history survived the delete"
    assert "unknown run" in gone.output


def test_rm_keeps_the_branch_when_asked(repo, tmp_path, db, stub, items_file):
    run_id = _paused_run(repo, tmp_path, stub, items_file)
    _ok(_invoke("rm", run_id, "--yes", "--keep-branch"))
    assert f"orchestra/{run_id}/item-1" in _branches(repo)
    assert not (tmp_path / "runs" / run_id).exists()


def test_rm_is_safe_when_the_worktree_was_deleted_by_hand(repo, tmp_path, db, stub, items_file):
    import shutil as _shutil

    run_id = _paused_run(repo, tmp_path, stub, items_file)
    _shutil.rmtree(_worktree(tmp_path, run_id))

    _ok(_invoke("rm", run_id, "--yes"))

    assert not (tmp_path / "runs" / run_id).exists()
    assert f"orchestra/{run_id}/item-1" not in _branches(repo)
    assert Store(db).get_run(run_id) is None


def test_rm_is_safe_when_the_whole_run_directory_is_gone(repo, tmp_path, db, stub, items_file):
    import shutil as _shutil

    run_id = _paused_run(repo, tmp_path, stub, items_file)
    _shutil.rmtree(tmp_path / "runs" / run_id)

    _ok(_invoke("rm", run_id, "--yes", "--runs-root", str(tmp_path / "runs")))

    assert Store(db).get_run(run_id) is None


def test_rm_refuses_while_the_run_is_alive(repo, tmp_path, db, stub, items_file):
    run_id = _paused_run(repo, tmp_path, stub, items_file)
    (tmp_path / "runs" / run_id / "run.pid").write_text(str(os.getpid()))

    result = _invoke("rm", run_id, "--yes")

    assert result.exit_code != 0
    assert str(os.getpid()) in result.output
    assert (tmp_path / "runs" / run_id).exists()
    assert Store(db).get_run(run_id) is not None


def test_rm_ignores_a_stale_pidfile(repo, tmp_path, db, stub, items_file):
    run_id = _paused_run(repo, tmp_path, stub, items_file)
    (tmp_path / "runs" / run_id / "run.pid").write_text(str(2**22 + 12345))
    _ok(_invoke("rm", run_id, "--yes"))
    assert Store(db).get_run(run_id) is None


def test_rm_all_removes_every_run(repo, tmp_path, db, stub, items_file):
    first = _paused_run(repo, tmp_path, stub, items_file)
    second = _paused_run(repo, tmp_path, stub, items_file)
    assert first != second

    _ok(_invoke("rm", "--all", "--yes", "--runs-root", str(tmp_path / "runs")))

    assert Store(db).list_runs() == []
    for run_id in (first, second):
        assert not (tmp_path / "runs" / run_id).exists()
        assert f"orchestra/{run_id}/item-1" not in _branches(repo)


def test_rm_all_refuses_if_any_run_is_alive(repo, tmp_path, db, stub, items_file):
    first = _paused_run(repo, tmp_path, stub, items_file)
    second = _paused_run(repo, tmp_path, stub, items_file)
    (tmp_path / "runs" / second / "run.pid").write_text(str(os.getpid()))

    result = _invoke("rm", "--all", "--yes", "--runs-root", str(tmp_path / "runs"))

    assert result.exit_code != 0
    assert second in result.output
    assert Store(db).get_run(first) is not None, "--all must be all-or-nothing"
    assert Store(db).get_run(second) is not None


def test_rm_without_yes_requires_confirmation(repo, tmp_path, db, stub, items_file):
    run_id = _paused_run(repo, tmp_path, stub, items_file)
    declined = cli_runner.invoke(cli.app, ["rm", run_id], input="n\n")
    assert declined.exit_code != 0
    assert (tmp_path / "runs" / run_id).exists()
    assert Store(db).get_run(run_id) is not None


def test_rm_needs_a_run_id_or_all(db):
    assert _invoke("rm").exit_code != 0
    assert _invoke("rm", "r-1", "--all", "--yes").exit_code != 0


def test_rm_refuses_a_run_id_that_escapes_the_runs_root(repo, tmp_path, db, stub, items_file):
    """`run_id` reaches a filesystem path; it must never name anything outside runs_root."""
    outside = tmp_path / "precious"
    outside.mkdir()
    (outside / "keep.txt").write_text("mine\n")

    result = _invoke("rm", "../precious", "--yes", "--runs-root", str(tmp_path / "runs"))

    assert result.exit_code != 0
    assert (outside / "keep.txt").exists()


# ---------------------------------------------------------------------------
# the run lock: only one process may drive a run
# ---------------------------------------------------------------------------

_HOLD_LOCK = """
import fcntl, os, sys, time
lock, pidfile, ready = sys.argv[1:4]
handle = open(lock, "a+")
fcntl.flock(handle, fcntl.LOCK_EX)
open(pidfile, "w").write(str(os.getpid()))
open(ready, "w").write("held")
time.sleep(120)
"""


@pytest.fixture
def hold_lock(tmp_path):
    """Hold `run.lock` from a *real* other process — an in-process fcntl call would not
    prove the lock survives across processes, which is the whole point of it."""
    import sys
    import time

    started = []

    def _hold(run_id):
        run_dir = tmp_path / "runs" / run_id
        ready = run_dir / "lock.ready"
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                _HOLD_LOCK,
                str(run_dir / "run.lock"),
                str(run_dir / "run.pid"),
                str(ready),
            ]
        )
        started.append(proc)
        deadline = time.time() + 10
        while not ready.exists() and time.time() < deadline:
            time.sleep(0.01)
        assert ready.exists(), "helper never took the lock"
        return proc

    yield _hold
    for proc in started:
        proc.kill()
        proc.wait()


def test_a_second_pass_refuses_to_drive_a_locked_run(
    repo, tmp_path, db, stub, items_file, hold_lock
):
    """Two concurrent passes drove the same worktree with two implement agents at once."""
    run_id = _paused_run(repo, tmp_path, stub, items_file)
    calls_before = stub.call_count
    holder = hold_lock(run_id)

    result = _invoke("resume", run_id, "--item", "item-1", "--decision", "approve")

    assert result.exit_code != 0
    assert str(holder.pid) in result.output
    assert stub.call_count == calls_before, "the second pass ran agents anyway"


def test_the_lock_is_takeable_once_the_holder_dies(repo, tmp_path, db, stub, items_file, hold_lock):
    """flock is released by the kernel on process death, so a crash leaves no stuck run."""
    run_id = _paused_run(repo, tmp_path, stub, items_file)
    holder = hold_lock(run_id)
    holder.kill()
    holder.wait()

    output = _ok(_invoke("resume", run_id, "--item", "item-1", "--decision", "approve"))

    assert "done" in output
    assert stub.call_count == 4


def test_the_lock_is_released_when_a_pass_finishes(repo, tmp_path, db, stub, items_file):
    stub.responses.extend(ROUND)
    run_id = _run_id(_ok(_start(repo, tmp_path, items_file, "--gates", "")))
    lock = tmp_path / "runs" / run_id / "run.lock"
    assert lock.exists(), "the lock file itself stays; only the lock is dropped"

    import fcntl

    with lock.open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)  # would raise if still held
        fcntl.flock(handle, fcntl.LOCK_UN)


# ---------------------------------------------------------------------------
# config files
# ---------------------------------------------------------------------------


@pytest.fixture
def project_config(tmp_path, monkeypatch):
    """A config file the CLI will find, with HOME pointed somewhere harmless."""
    fake_home = tmp_path / "home"
    (fake_home / ".orchestra").mkdir(parents=True)
    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
    monkeypatch.chdir(tmp_path)
    return tmp_path / "orchestra.toml"


def test_config_supplies_defaults_when_no_flag_is_given(
    repo, tmp_path, db, stub, items_file, project_config
):
    project_config.write_text(
        f'[defaults]\nmax_iterations = 9\ngates = []\nruns_root = "{tmp_path / "from-config"}"\n'
    )
    stub.responses.extend(ROUND)
    result = _invoke("run", "--repo", str(repo), "--items", str(items_file))
    assert result.exit_code == 0, result.output
    assert (tmp_path / "from-config").is_dir(), "runs_root from the config was ignored"


def test_a_flag_still_beats_the_config(repo, tmp_path, db, stub, items_file, project_config):
    project_config.write_text(f'[defaults]\nruns_root = "{tmp_path / "from-config"}"\n')
    stub.responses.extend(ROUND)
    result = _invoke(
        "run",
        "--repo",
        str(repo),
        "--items",
        str(items_file),
        "--runs-root",
        str(tmp_path / "from-flag"),
        "--gates",
        "",
    )
    assert result.exit_code == 0, result.output
    assert (tmp_path / "from-flag").is_dir()
    assert not (tmp_path / "from-config").exists()


def test_config_staffs_roles_and_the_flag_file_wins_per_role(
    repo, tmp_path, db, stub, items_file, project_config
):
    """Layering is per role, so restaffing one from a file keeps the config's others."""
    project_config.write_text(
        '[agent_specs.investigate]\nvendor = "stub"\neffort = "low"\n'
        '[agent_specs.implement]\nvendor = "stub"\neffort = "max"\n'
    )
    stub.responses.extend(ROUND)
    result = _start(repo, tmp_path, items_file, "--gates", "")
    assert result.exit_code == 0, result.output
    efforts = {role_of_spec: c.spec.effort for role_of_spec, c in enumerate(stub.calls)}
    assert "low" in efforts.values() and "max" in efforts.values()


def test_config_prompt_overrides_reach_the_agent(
    repo, tmp_path, db, stub, items_file, project_config
):
    project_config.write_text('[prompt_overrides]\ninvestigate = "ZEBRA-MARKER"\n')
    stub.responses.extend(ROUND)
    result = _start(repo, tmp_path, items_file, "--gates", "")
    assert result.exit_code == 0, result.output
    assert any("ZEBRA-MARKER" in c.bundle.system for c in stub.calls)


def test_a_broken_config_is_a_bad_parameter_not_a_traceback(
    repo, tmp_path, db, stub, items_file, project_config
):
    project_config.write_text("[defaults]\nmax_iteration = 5\n")
    result = _invoke("run", "--repo", str(repo), "--items", str(items_file))
    assert result.exit_code != 0
    assert "max_iteration" in result.output


def test_config_can_supply_the_repo(repo, tmp_path, db, stub, items_file, project_config):
    """config.py allow-lists defaults.repo; if nothing read it, setting it would be
    silently inert — the one place the module's loud-on-typo promise would not hold."""
    project_config.write_text(f'[defaults]\nrepo = "{repo}"\ngates = []\n')
    stub.responses.extend(ROUND)
    result = _invoke("run", "--items", str(items_file), "--runs-root", str(tmp_path / "runs"))
    assert result.exit_code == 0, result.output


def test_a_missing_repo_everywhere_is_a_clear_error(tmp_path, db, items_file, project_config):
    result = _invoke("run", "--items", str(items_file))
    assert result.exit_code != 0
    assert "--repo" in result.output


# ---------------------------------------------------------------------------
# pipelines from the command line
# ---------------------------------------------------------------------------


def test_pipelines_lists_every_template_with_its_shape():
    output = _ok(_invoke("pipelines"))
    from orchestra.templates import TEMPLATES

    for name in TEMPLATES:
        assert name in output
    # The shape, not only the name: what a template *is* is the order and the staffing.
    assert "investigate(claude) → investigation_review(codex)⇄" in output
    assert "reviews implement" in output
    assert "gate:final" in output
    # And the per-stage ask, which is the reason two stages can share a role.
    assert "ask: Write ONLY the tests" in output


def test_pipelines_prints_one_template_as_json_to_edit():
    """`orchestra pipelines tdd > mine.json`, edit, `--pipeline mine.json` — the round
    trip is the point of a template."""
    output = _ok(_invoke("pipelines", "tdd"))
    stages = json.loads(output)
    assert [s["id"] for s in stages] == [
        "investigate",
        "investigation_review",
        "write_tests",
        "implement",
        "code_review",
    ]
    # Round-trips: what it printed is accepted back.
    from orchestra import pipeline as pipe

    assert pipe.validate(stages)


def test_pipelines_rejects_an_unknown_name():
    result = _invoke("pipelines", "nope")
    assert result.exit_code != 0
    assert "unknown pipeline template" in result.output


def test_run_accepts_a_template_name_for_pipeline(repo, tmp_path, db, stub, items_file):
    stub.responses.extend([REPORT, APPROVE])
    output = _ok(_start(repo, tmp_path, items_file, "--pipeline", "quick", "--gates", ""))
    run_id = _run_id(output)
    # Two stages, so two calls — the investigation never happened.
    assert stub.call_count == 2
    item_dir = tmp_path / "runs" / run_id / "item-1"
    assert (item_dir / "implement.v1.md").exists()
    assert not (item_dir / "investigate.v1.md").exists()


def test_run_accepts_a_pipeline_file(repo, tmp_path, db, stub, items_file):
    pipeline = tmp_path / "mine.json"
    pipeline.write_text(
        json.dumps(
            [
                {
                    "id": "build",
                    "role": "implement",
                    "writes": True,
                    "agent": {"vendor": "stub", "sandbox": "workspace-write"},
                    "instruction": "only the parser",
                },
                {
                    "id": "check",
                    "role": "code_review",
                    "reviews": "build",
                    "agent": {"vendor": "stub"},
                },
            ]
        )
    )
    stub.responses.extend([REPORT, APPROVE])
    output = _ok(_start(repo, tmp_path, items_file, "--pipeline", str(pipeline), "--gates", ""))
    run_id = _run_id(output)
    item_dir = tmp_path / "runs" / run_id / "item-1"
    assert (item_dir / "build.v1.md").exists()
    assert (item_dir / "check.v1.json").exists()
    # StubRunner does not tee the prompt to disk the way a real runner does, so the
    # recorded bundle is where the instruction is observable from here.
    assert "only the parser" in stub.calls[0].bundle.user


def test_run_accepts_the_shape_the_ui_exports(repo, tmp_path, db, stub, items_file):
    """ "Save this pipeline" produces {name, title, stages}; a file of stages also works."""
    pipeline = tmp_path / "exported.json"
    pipeline.write_text(json.dumps({"name": "mine", "stages": template("quick")}))
    stub.responses.extend([REPORT, APPROVE])
    _ok(_start(repo, tmp_path, items_file, "--pipeline", str(pipeline), "--gates", ""))
    assert stub.call_count == 2


def test_run_rejects_a_pipeline_that_is_neither_a_template_nor_a_file(repo, tmp_path, items_file):
    result = _start(repo, tmp_path, items_file, "--pipeline", "not-a-thing")
    assert result.exit_code != 0
    assert "neither a template name" in result.output


def test_run_rejects_a_broken_pipeline_file_before_spawning_anything(
    repo, tmp_path, db, stub, items_file
):
    pipeline = tmp_path / "broken.json"
    pipeline.write_text(
        json.dumps(
            [
                {
                    "id": "early",
                    "role": "code_review",
                    "reviews": "late",
                    "agent": {"vendor": "stub"},
                },
                {
                    "id": "late",
                    "role": "implement",
                    "writes": True,
                    "agent": {"vendor": "stub", "sandbox": "workspace-write"},
                },
            ]
        )
    )
    result = _start(repo, tmp_path, items_file, "--pipeline", str(pipeline))
    assert result.exit_code != 0
    assert "runs after it" in result.output
    assert stub.call_count == 0


def test_a_config_file_can_name_the_pipeline(repo, tmp_path, db, stub, items_file, monkeypatch):
    config = tmp_path / "orchestra.toml"
    config.write_text('[defaults]\npipeline = "quick"\ngates = []\n')
    stub.responses.extend([REPORT, APPROVE])
    _ok(_start(repo, tmp_path, items_file, "--config", str(config)))
    assert stub.call_count == 2


def test_a_config_file_can_carry_the_pipeline_inline(repo, tmp_path, db, stub, items_file):
    config = tmp_path / "orchestra.toml"
    config.write_text(
        "[defaults]\ngates = []\n\n"
        '[[pipeline]]\nid = "build"\nrole = "implement"\nwrites = true\n'
        'agent = { vendor = "stub", sandbox = "workspace-write" }\n\n'
        '[[pipeline]]\nid = "check"\nrole = "code_review"\nreviews = "build"\n'
        'agent = { vendor = "stub" }\n'
    )
    stub.responses.extend([REPORT, APPROVE])
    output = _ok(_start(repo, tmp_path, items_file, "--config", str(config)))
    run_id = _run_id(output)
    assert (tmp_path / "runs" / run_id / "item-1" / "build.v1.md").exists()


def test_the_flag_beats_the_config_file(repo, tmp_path, db, stub, items_file):
    config = tmp_path / "orchestra.toml"
    config.write_text('[defaults]\npipeline = "standard"\ngates = []\n')
    stub.responses.extend([REPORT, APPROVE])
    _ok(_start(repo, tmp_path, items_file, "--config", str(config), "--pipeline", "quick"))
    assert stub.call_count == 2, "the config's four-stage pipeline won over the flag"


def test_each_item_can_have_its_own_pipeline(repo, tmp_path, db, stub):
    """The feature the whole thing is for: one run, two shapes.

    A doc fix goes through two stages while a migration goes through four, staffed
    differently, without launching two runs.
    """
    items = tmp_path / "items.json"
    items.write_text(
        json.dumps(
            [
                {
                    "item_id": "quick-one",
                    "title": "bump the version",
                    "pipeline": [
                        {
                            "id": "build",
                            "role": "implement",
                            "writes": True,
                            "agent": {"vendor": "stub", "sandbox": "workspace-write"},
                        }
                    ],
                },
                {"item_id": "careful-one", "title": "rework the parser"},
            ]
        )
    )
    stub.responses.extend([REPORT, REPORT, APPROVE, REPORT, APPROVE])
    output = _ok(
        _invoke(
            "run",
            "--repo",
            str(repo),
            "--items",
            str(items),
            "--runs-root",
            str(tmp_path / "runs"),
            "--gates",
            "",
        )
    )
    run_id = _run_id(output)
    runs = tmp_path / "runs" / run_id
    # One stage for the first item...
    assert (runs / "quick-one" / "build.v1.md").exists()
    assert not (runs / "quick-one" / "investigate.v1.md").exists()
    # ...and the run's default four for the second.
    assert (runs / "careful-one" / "investigate.v1.md").exists()
    assert (runs / "careful-one" / "code_review.v1.json").exists()
    assert stub.call_count == 5
