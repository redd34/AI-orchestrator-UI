from __future__ import annotations

from pathlib import Path

from orchestra.runners.cursor import CursorRunner
from orchestra.schemas import AgentSpec, PromptBundle


def _argv(spec: AgentSpec, bundle: PromptBundle, tmp_path: Path) -> list[str]:
    return CursorRunner().build_argv(spec, bundle, tmp_path, tmp_path)


def _pair(argv: list[str], flag: str) -> list[str]:
    i = argv.index(flag)
    return argv[i : i + 2]


def test_vendor_is_cursor():
    assert CursorRunner.vendor == "cursor"


def test_basic_invocation(tmp_path):
    argv = _argv(AgentSpec(vendor="cursor"), PromptBundle(system="", user=""), tmp_path)
    assert argv[0] == "cursor-agent"
    assert "-p" in argv
    assert _pair(argv, "--output-format") == ["--output-format", "text"]


def test_read_only_uses_plan_mode(tmp_path):
    argv = _argv(
        AgentSpec(vendor="cursor", sandbox="read-only"), PromptBundle(system="", user=""), tmp_path
    )
    assert _pair(argv, "--mode") == ["--mode", "plan"]
    assert "--force" not in argv


def test_write_access_uses_force(tmp_path):
    argv = _argv(
        AgentSpec(vendor="cursor", sandbox="workspace-write"),
        PromptBundle(system="", user=""),
        tmp_path,
    )
    assert "--force" in argv
    assert "--mode" not in argv


def test_danger_full_access_uses_force(tmp_path):
    argv = _argv(
        AgentSpec(vendor="cursor", sandbox="danger-full-access"),
        PromptBundle(system="", user=""),
        tmp_path,
    )
    assert "--force" in argv
    assert "--mode" not in argv


def test_never_uses_cursors_own_worktree_flag(tmp_path):
    """The orchestrator owns worktrees (DECISIONS.md #13); -w would create a second one."""
    argv = _argv(AgentSpec(vendor="cursor"), PromptBundle(system="", user=""), tmp_path)
    assert "-w" not in argv and "--worktree" not in argv


def test_system_prompt_is_folded_into_positional(tmp_path):
    argv = _argv(AgentSpec(vendor="cursor"), PromptBundle(system="SYS", user="USR"), tmp_path)
    assert "SYS" in argv[-1] and "USR" in argv[-1]
    assert argv[-1] == "SYS\n\n---\n\nUSR"


def test_model_is_passed_when_set(tmp_path):
    spec = AgentSpec(vendor="cursor", model="sonnet-4.5")
    argv = _argv(spec, PromptBundle(system="", user=""), tmp_path)
    assert _pair(argv, "--model") == ["--model", "sonnet-4.5"]


def test_model_is_omitted_when_spec_has_none(tmp_path):
    argv = _argv(AgentSpec(vendor="cursor"), PromptBundle(system="", user=""), tmp_path)
    assert "--model" not in argv


def test_cwd_is_passed_as_workspace(tmp_path):
    argv = _argv(AgentSpec(vendor="cursor"), PromptBundle(system="", user=""), tmp_path)
    assert _pair(argv, "--workspace") == ["--workspace", str(tmp_path)]


def test_argv_contains_no_shell_redirection(tmp_path):
    """argv is executed without a shell, so redirection tokens would be sent literally."""
    argv = _argv(
        AgentSpec(vendor="cursor", model="sonnet-4.5", sandbox="workspace-write"),
        PromptBundle(system="S", user="U"),
        tmp_path,
    )
    for token in argv[:-1]:
        assert ">" not in token
        assert "</dev/null" not in token


def test_registered_in_runners():
    from orchestra.work_item import RUNNERS

    assert RUNNERS["cursor"] is CursorRunner
