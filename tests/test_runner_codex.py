from __future__ import annotations

from pathlib import Path

from orchestra.runners.codex import CodexRunner
from orchestra.schemas import AgentSpec, PromptBundle


def _argv(spec: AgentSpec, bundle: PromptBundle, tmp_path: Path) -> list[str]:
    return CodexRunner().build_argv(spec, bundle, tmp_path, tmp_path)


def test_vendor_is_codex():
    assert CodexRunner.vendor == "codex"


def test_argv_always_skips_git_repo_check(tmp_path):
    argv = _argv(AgentSpec(vendor="codex"), PromptBundle(system="S", user="U"), tmp_path)
    assert "--skip-git-repo-check" in argv


def test_argv_invokes_codex_exec(tmp_path):
    argv = _argv(AgentSpec(vendor="codex"), PromptBundle(system="S", user="U"), tmp_path)
    assert argv[:2] == ["codex", "exec"]


def test_system_and_user_are_concatenated_into_positional_prompt(tmp_path):
    argv = _argv(AgentSpec(vendor="codex"), PromptBundle(system="SYS", user="USR"), tmp_path)
    prompt = argv[-1]
    assert prompt.startswith("SYS")
    assert prompt.endswith("USR")
    assert "---" in prompt
    assert prompt == "SYS\n\n---\n\nUSR"


def test_model_and_effort_and_sandbox_are_passed(tmp_path):
    spec = AgentSpec(vendor="codex", model="gpt-5.6-sol", effort="xhigh", sandbox="read-only")
    argv = _argv(spec, PromptBundle(system="", user=""), tmp_path)
    assert "-m" in argv and "gpt-5.6-sol" in argv
    assert 'model_reasoning_effort="xhigh"' in argv
    assert argv[argv.index('model_reasoning_effort="xhigh"') - 1] == "--config"
    assert "--sandbox" in argv and "read-only" in argv


def test_model_is_omitted_when_spec_has_none(tmp_path):
    argv = _argv(AgentSpec(vendor="codex"), PromptBundle(system="", user=""), tmp_path)
    assert "-m" not in argv


def test_read_only_sandbox_does_not_add_full_auto(tmp_path):
    spec = AgentSpec(vendor="codex", sandbox="read-only")
    argv = _argv(spec, PromptBundle(system="", user=""), tmp_path)
    assert "--full-auto" not in argv


def test_write_sandbox_adds_full_auto(tmp_path):
    spec = AgentSpec(vendor="codex", sandbox="workspace-write")
    argv = _argv(spec, PromptBundle(system="", user=""), tmp_path)
    assert "--full-auto" in argv


def test_danger_full_access_sandbox_does_not_add_full_auto(tmp_path):
    """--full-auto is an alias for workspace-write and would narrow the sandbox back down.

    Verified against codex-cli 0.145.0: with `--sandbox danger-full-access --full-auto`
    an outbound curl returns 000 (network blocked); without --full-auto it returns 200.
    """
    spec = AgentSpec(vendor="codex", sandbox="danger-full-access")
    argv = _argv(spec, PromptBundle(system="", user=""), tmp_path)
    assert "--full-auto" not in argv
    assert argv[argv.index("--sandbox") + 1] == "danger-full-access"


def test_cwd_is_passed_as_working_root(tmp_path):
    argv = _argv(AgentSpec(vendor="codex"), PromptBundle(system="", user=""), tmp_path)
    assert "-C" in argv
    assert argv[argv.index("-C") + 1] == str(tmp_path)


def test_argv_contains_no_shell_redirection(tmp_path):
    """argv is executed without a shell, so redirection tokens would be sent literally."""
    argv = _argv(
        AgentSpec(vendor="codex", model="gpt-5.6-sol", sandbox="workspace-write"),
        PromptBundle(system="S", user="U"),
        tmp_path,
    )
    for token in argv[:-1]:
        assert "2>/dev/null" not in token
        assert "</dev/null" not in token
        assert ">" not in token


def test_reasoning_effort_config_is_omitted_entirely_at_the_default_rung(tmp_path):
    """`default` means "pass no level" — not `model_reasoning_effort="None"`, which
    codex would either reject or coerce into a rung nobody asked for."""
    argv = _argv(AgentSpec(vendor="codex", effort=None), PromptBundle(system="", user=""), tmp_path)
    assert not any("model_reasoning_effort" in arg for arg in argv)
