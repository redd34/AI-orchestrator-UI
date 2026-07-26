"""Claude Code CLI runner. Verified against claude 2.1.220.

The only vendor with a native system-prompt channel, so `system` goes to
`--system-prompt-file` and `user` stays a separate positional argument. Every
other runner has to fold the two together.
"""

from __future__ import annotations

import uuid
from pathlib import Path

from orchestra.runners.base import BaseRunner
from orchestra.schemas import AgentSpec, PromptBundle


class ClaudeRunner(BaseRunner):
    vendor = "claude"

    def build_argv(
        self, spec: AgentSpec, bundle: PromptBundle, cwd: Path, tmpdir: Path
    ) -> list[str]:
        # Unique name so two calls sharing a tmpdir (as tests do) cannot clobber
        # each other's system prompt.
        sys_file = Path(tmpdir) / f"system_prompt_{uuid.uuid4().hex[:8]}.txt"
        sys_file.write_text(bundle.system)

        argv = ["claude", "-p", "--system-prompt-file", str(sys_file)]
        if spec.model:
            argv += ["--model", spec.model]
        # Codex passes effort through as model_reasoning_effort; without this Claude
        # would ignore it entirely and any vendor comparison would be unfair. None is
        # the `default` rung — omit the flag and let the CLI use its own level.
        if spec.effort is not None:
            argv += ["--effort", spec.effort]
        # Claude has no sandbox flag; permission mode is the closest equivalent.
        # "plan" forbids edits outright, which is what read-only roles need.
        argv += ["--permission-mode", "plan" if spec.sandbox == "read-only" else "acceptEdits"]
        argv += ["--add-dir", str(cwd)]
        # A prompt may legitimately start with "-"; fence it off from option parsing.
        argv += ["--", bundle.user]
        return argv
