import json

import pytest

from orchestra.runners.base import (
    BaseRunner,
    RunnerError,
    StubRunner,
    extract_json,
    resolve_timeout,
)
from orchestra.schemas import AgentSpec, PromptBundle, Verdict


class EchoRunner(BaseRunner):
    """Echoes the user prompt straight back. No shell, so no quoting hazards."""

    vendor = "stub"

    def build_argv(self, spec, bundle, cwd, tmpdir):
        return ["printf", "%s", bundle.user]


class FailingRunner(BaseRunner):
    vendor = "stub"

    def build_argv(self, spec, bundle, cwd, tmpdir):
        return ["/bin/sh", "-c", "echo 'boom' >&2; exit 3"]


class SlowRunner(BaseRunner):
    vendor = "stub"

    def build_argv(self, spec, bundle, cwd, tmpdir):
        return ["/bin/sh", "-c", "sleep 5"]


def _run(runner, user, tmp_path, **spec_kw):
    return runner.run(
        AgentSpec(vendor="stub", **spec_kw),
        PromptBundle(system="s", user=user),
        cwd=tmp_path,
    )


# --- extract_json ----------------------------------------------------------


def test_extract_json_parses_bare_object():
    assert extract_json('{"a": 1}') == {"a": 1}


def test_extract_json_finds_object_embedded_in_prose():
    text = 'Here is my verdict:\n{"approved": false}\nHope that helps.'
    assert extract_json(text) == {"approved": False}


def test_extract_json_handles_a_fenced_code_block():
    text = 'Sure:\n```json\n{"approved": true}\n```\n'
    assert extract_json(text) == {"approved": True}


def test_extract_json_returns_none_when_there_is_no_object():
    assert extract_json("no json here at all") is None


# --- BaseRunner ------------------------------------------------------------


def test_runner_parses_json_from_stdout(tmp_path):
    payload = {"approved": True, "confidence": "high", "rationale": "fine"}
    result = _run(EchoRunner(), json.dumps(payload), tmp_path)
    assert result.ok is True
    assert result.parsed == payload
    assert Verdict(**result.parsed).advances is True
    assert result.duration_s >= 0


def test_runner_extracts_json_embedded_in_prose(tmp_path):
    noisy = 'Verdict:\n{"approved": false, "confidence": "low", "rationale": "nope"}\nDone.'
    result = _run(EchoRunner(), noisy, tmp_path)
    assert result.ok is True
    assert result.parsed["approved"] is False


def test_runner_reports_failure_on_unparseable_output(tmp_path):
    result = _run(EchoRunner(), "no json here", tmp_path)
    assert result.ok is False
    assert "parse" in (result.error or "").lower()
    assert result.raw_stdout == "no json here", "raw output must survive for debugging"


def test_runner_reports_nonzero_exit_with_stderr(tmp_path):
    result = _run(FailingRunner(), "", tmp_path)
    assert result.ok is False
    assert result.exit_code == 3
    assert "boom" in result.error


def test_runner_times_out_without_raising(tmp_path):
    result = _run(SlowRunner(), "", tmp_path, timeout_s=1)
    assert result.ok is False
    assert "timeout" in result.error.lower()


def test_expect_json_false_skips_parsing(tmp_path):
    result = EchoRunner().run(
        AgentSpec(vendor="stub"),
        PromptBundle(system="s", user="just prose"),
        cwd=tmp_path,
        expect_json=False,
    )
    assert result.ok is True
    assert result.parsed is None


def test_build_argv_may_write_helper_files_into_tmpdir(tmp_path):
    """Claude's runner writes a system-prompt file. Prove tmpdir is usable and cleaned."""
    seen = {}

    class WritesAFile(BaseRunner):
        vendor = "stub"

        def build_argv(self, spec, bundle, cwd, tmpdir):
            path = tmpdir / "system.txt"
            path.write_text(bundle.system)
            seen["path"] = path
            return ["printf", "%s", '{"ok": true}']

    result = _run(WritesAFile(), "", tmp_path)
    assert result.ok is True
    assert not seen["path"].exists(), "tmpdir must be cleaned up after the call"


# --- StubRunner ------------------------------------------------------------


def test_stub_runner_returns_scripted_verdicts_in_order(tmp_path):
    stub = StubRunner(
        responses=[
            {
                "approved": False,
                "confidence": "high",
                "blocking": [{"what": "x", "where": "a.py:1", "why": "y"}],
                "rationale": "r1",
            },
            {"approved": True, "confidence": "high", "rationale": "r2"},
        ]
    )
    first = _run(stub, "", tmp_path)
    second = _run(stub, "", tmp_path)
    assert Verdict(**first.parsed).advances is False
    assert Verdict(**second.parsed).advances is True
    assert stub.call_count == 2


def test_stub_runner_raises_a_clear_error_when_exhausted(tmp_path):
    stub = StubRunner(responses=[{"approved": True, "confidence": "high", "rationale": "r"}])
    _run(stub, "", tmp_path)
    with pytest.raises(RunnerError, match="exhausted"):
        _run(stub, "", tmp_path)


def test_stub_runner_records_the_calls_it_received(tmp_path):
    """Graph tests assert which role ran with which prompt."""
    stub = StubRunner(responses=[{"approved": True, "confidence": "high", "rationale": "r"}])
    stub.run(
        AgentSpec(vendor="stub", sandbox="workspace-write"),
        PromptBundle(system="SYS", user="USR"),
        cwd=tmp_path,
    )
    assert len(stub.calls) == 1
    assert stub.calls[0].bundle.user == "USR"
    assert stub.calls[0].spec.sandbox == "workspace-write"


def test_stub_runner_scripts_failures():
    """A killed agent is a failed call; graph tests need to script one."""
    from orchestra.runners.base import StubRunner
    from orchestra.schemas import AgentSpec, PromptBundle

    stub = StubRunner([{"__error__": "killed by user"}])
    result = stub.run(AgentSpec(vendor="stub"), PromptBundle(system="", user=""), ".")
    assert not result.ok
    assert result.error == "killed by user"
    assert stub.call_count == 1


# --- timeout resolution ----------------------------------------------------


def test_effort_table_backs_each_rung():
    for effort, expected in [("low", 150), ("medium", 300), ("high", 600), ("xhigh", 1200)]:
        assert resolve_timeout(AgentSpec(vendor="stub", effort=effort)) == expected


def test_an_explicit_timeout_still_wins_over_the_effort_table():
    assert resolve_timeout(AgentSpec(vendor="stub", effort="low", timeout_s=42)) == 42


def test_the_default_rung_gets_the_longest_allowance_not_the_600s_fallback():
    """The `default` rung passes no level at all, so its duration is unknowable in
    advance — it gets what xhigh had. Falling through to the 600s `.get` default is the
    exact failure recorded above `timeout_s` in schemas.py: a reviewer killed mid-review,
    costing a whole loop iteration."""
    assert resolve_timeout(AgentSpec(vendor="stub", effort=None)) == 1200
