from __future__ import annotations

import json
from pathlib import Path

import pytest

from orchestra.runners.claude_code import ClaudeRunner
from orchestra.schemas import AgentSpec, PromptBundle


def _argv(spec: AgentSpec, bundle: PromptBundle, tmp_path: Path) -> list[str]:
    # tmp_path serves as both cwd and tmpdir so files written by build_argv
    # outlive the call — BaseRunner.run() deletes the real tmpdir.
    return ClaudeRunner().build_argv(spec, bundle, tmp_path, tmp_path)


def _flag_value(argv: list[str], flag: str) -> str:
    assert flag in argv, f"{flag} missing from {argv}"
    return argv[argv.index(flag) + 1]


def test_vendor_is_claude():
    assert ClaudeRunner.vendor == "claude"


def test_argv_invokes_the_claude_cli(tmp_path):
    argv = _argv(AgentSpec(vendor="claude"), PromptBundle(system="S", user="U"), tmp_path)
    assert argv[0] == "claude"


def test_system_prompt_written_to_file_and_referenced(tmp_path):
    argv = _argv(AgentSpec(vendor="claude"), PromptBundle(system="SYSTEM TEXT", user="U"), tmp_path)
    path = Path(_flag_value(argv, "--system-prompt-file"))
    assert path.parent == tmp_path
    assert path.read_text() == "SYSTEM TEXT"


def test_user_prompt_is_positional_and_not_concatenated(tmp_path):
    argv = _argv(AgentSpec(vendor="claude"), PromptBundle(system="SYSTEM", user="USER"), tmp_path)
    assert argv[-1] == "USER"
    assert "SYSTEM" not in argv[-1]


def test_print_mode_is_used(tmp_path):
    argv = _argv(AgentSpec(vendor="claude"), PromptBundle(system="", user=""), tmp_path)
    assert "-p" in argv


def test_read_only_uses_plan_permission_mode(tmp_path):
    argv = _argv(
        AgentSpec(vendor="claude", sandbox="read-only"), PromptBundle(system="", user=""), tmp_path
    )
    assert _flag_value(argv, "--permission-mode") == "plan"


@pytest.mark.parametrize("sandbox", ["workspace-write", "danger-full-access"])
def test_write_sandboxes_accept_edits(tmp_path, sandbox):
    argv = _argv(
        AgentSpec(vendor="claude", sandbox=sandbox), PromptBundle(system="", user=""), tmp_path
    )
    assert _flag_value(argv, "--permission-mode") == "acceptEdits"


def test_model_is_passed_when_set(tmp_path):
    argv = _argv(
        AgentSpec(vendor="claude", model="opus"), PromptBundle(system="", user=""), tmp_path
    )
    assert _flag_value(argv, "--model") == "opus"


def test_model_flag_omitted_when_unset(tmp_path):
    argv = _argv(AgentSpec(vendor="claude"), PromptBundle(system="", user=""), tmp_path)
    assert "--model" not in argv


def test_cwd_is_added_as_an_allowed_dir(tmp_path):
    argv = _argv(AgentSpec(vendor="claude"), PromptBundle(system="", user=""), tmp_path)
    assert _flag_value(argv, "--add-dir") == str(tmp_path)


def test_prompt_beginning_with_a_dash_is_not_parsed_as_a_flag(tmp_path):
    """A user prompt can legitimately start with '-'; argv must fence it off."""
    argv = _argv(AgentSpec(vendor="claude"), PromptBundle(system="", user="--help me"), tmp_path)
    assert argv[-1] == "--help me"
    assert argv[-2] == "--"


def test_each_call_writes_its_own_system_prompt_file(tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    argv_a = _argv(AgentSpec(vendor="claude"), PromptBundle(system="AAA", user="u"), a)
    argv_b = _argv(AgentSpec(vendor="claude"), PromptBundle(system="BBB", user="u"), b)
    assert Path(_flag_value(argv_a, "--system-prompt-file")).read_text() == "AAA"
    assert Path(_flag_value(argv_b, "--system-prompt-file")).read_text() == "BBB"


@pytest.mark.slow
def test_real_cli_smoke(tmp_path):
    result = ClaudeRunner().run(
        AgentSpec(vendor="claude", sandbox="read-only", timeout_s=180),
        PromptBundle(
            system="You reply only with JSON, no prose.",
            user=(
                "Print exactly this and nothing else: "
                + json.dumps({"approved": True, "confidence": "high", "rationale": "smoke"})
            ),
        ),
        cwd=tmp_path,
    )
    assert result.ok, result.error
    assert result.parsed is not None
    assert result.parsed["approved"] is True


def test_effort_is_passed_through(tmp_path):
    """Codex sends effort as model_reasoning_effort; Claude must not silently drop it,
    or comparing the two vendors measures the wrong thing."""
    argv = ClaudeRunner().build_argv(
        AgentSpec(vendor="claude", effort="xhigh"),
        PromptBundle(system="", user="u"),
        tmp_path,
        tmp_path,
    )
    assert argv[argv.index("--effort") + 1] == "xhigh"


def test_effort_flag_is_omitted_entirely_at_the_default_rung(tmp_path):
    """`default` means "pass no level"; an empty --effort value would be a flag error,
    and any concrete substitute would silently pick a rung nobody asked for."""
    argv = _argv(
        AgentSpec(vendor="claude", effort=None), PromptBundle(system="", user="u"), tmp_path
    )
    assert "--effort" not in argv
