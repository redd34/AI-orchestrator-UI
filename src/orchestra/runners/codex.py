"""OpenAI Codex CLI runner. Verified against codex-cli 0.145.0."""

from __future__ import annotations

from pathlib import Path

from orchestra.runners.base import BaseRunner
from orchestra.schemas import AgentSpec, PromptBundle


class CodexRunner(BaseRunner):
    vendor = "codex"

    def build_argv(
        self, spec: AgentSpec, bundle: PromptBundle, cwd: Path, tmpdir: Path
    ) -> list[str]:
        argv = ["codex", "exec", "--skip-git-repo-check"]
        if spec.model:
            argv += ["-m", spec.model]
        # None is the `default` rung: omit the override entirely rather than sending
        # the string "None", which codex would either reject or coerce into some rung.
        if spec.effort is not None:
            argv += ["--config", f'model_reasoning_effort="{spec.effort}"']
        argv += ["--sandbox", spec.sandbox]
        if spec.sandbox == "workspace-write":
            # Deliberately *not* applied to danger-full-access: in codex-cli 0.145.0
            # --full-auto is a deprecated alias for workspace-write and silently
            # overrides a broader --sandbox, so it would strip network access from a
            # spec that explicitly asked for full access. Verified empirically.
            argv.append("--full-auto")
        argv += ["-C", str(cwd)]
        # Codex has no system-prompt channel; fold it into the positional prompt.
        argv.append(f"{bundle.system}\n\n---\n\n{bundle.user}")
        return argv
