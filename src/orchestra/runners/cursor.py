"""Cursor Agent CLI runner.

UNVERIFIED: these flags have not been checked against a real `cursor-agent` binary —
none was installed when this was written, so plan Step 5 (Learnings L4) was skipped.
Run `cursor-agent --version` and a smoke invocation before the first real use; if the
installed CLI disagrees, fix `build_argv`, update `tests/test_runner_cursor.py` to the
*verified* flags, and record the version here.
"""

from __future__ import annotations

from pathlib import Path

from orchestra.runners.base import BaseRunner
from orchestra.schemas import AgentSpec, PromptBundle


class CursorRunner(BaseRunner):
    vendor = "cursor"

    def build_argv(
        self, spec: AgentSpec, bundle: PromptBundle, cwd: Path, tmpdir: Path
    ) -> list[str]:
        # `text` not `json`: --output-format json wraps the transcript, and we want
        # the model's raw stdout so extract_json() can find our schema.
        argv = ["cursor-agent", "-p", "--output-format", "text"]
        if spec.model:
            argv += ["--model", spec.model]
        if spec.sandbox == "read-only":
            argv += ["--mode", "plan"]
        else:
            argv.append("--force")
        argv += ["--workspace", str(cwd), "--trust"]
        # Cursor has no system-prompt channel; fold it into the positional prompt.
        argv.append(f"{bundle.system}\n\n---\n\n{bundle.user}")
        return argv
