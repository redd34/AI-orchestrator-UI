"""Claude Code CLI runner. Verified against claude 2.1.220.

The only vendor with a native system-prompt channel, so `system` goes to
`--system-prompt-file` and `user` stays a separate positional argument. Every
other runner has to fold the two together.

It is also the vendor whose default `-p` output is unwatchable: the whole answer arrives in
one write at exit, so a live tail shows nothing for ten minutes and then everything.
`--output-format stream-json` writes one JSON event per line as the agent works, which is
what makes a run followable — and `reduce_output` collapses that transcript back into the
answer, because the artifact the next agent reads has to be what Claude concluded, not the
log of how it got there.
"""

from __future__ import annotations

import json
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
        # One event per line, flushed as the agent works. `--verbose` is not optional here:
        # the CLI refuses `--print` with `--output-format=stream-json` without it.
        argv += ["--output-format", "stream-json", "--verbose"]
        if spec.model:
            argv += ["--model", spec.model]
        # Codex passes effort through as model_reasoning_effort; without this Claude
        # would ignore it entirely and any vendor comparison would be unfair.
        argv += ["--effort", spec.effort]
        # Claude has no sandbox flag; permission mode is the closest equivalent.
        # "plan" forbids edits outright, which is what read-only roles need.
        argv += ["--permission-mode", "plan" if spec.sandbox == "read-only" else "acceptEdits"]
        argv += ["--add-dir", str(cwd)]
        # A prompt may legitimately start with "-"; fence it off from option parsing.
        argv += ["--", bundle.user]
        return argv

    def reduce_output(self, stdout: str) -> tuple[str, str | None]:
        """Collapse a stream-json transcript into the final message, and its error flag.

        The closing `{"type": "result"}` event carries the answer and says whether the
        session failed. Both halves matter: a session can end unhappily — a hit turn limit,
        a refused tool — and still exit 0, and the exit code is the only other thing
        checked, so without the flag that failure would be read as an answer.

        Assistant text blocks are the fallback, for a transcript that never reached its
        result event. A killed or timed-out agent has usually said something worth keeping,
        and the alternative is handing the next stage raw JSONL as the artifact.

        Output that is not a transcript at all is returned untouched, so a spec pointed at
        an older CLI, and every test that scripts plain stdout, keep working.
        """
        answer: str | None = None
        error: str | None = None
        assistant: list[str] = []
        streamed = False

        for raw in stdout.splitlines():
            line = raw.strip()
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict) or "type" not in event:
                continue
            streamed = True
            if event["type"] == "result":
                if isinstance(event.get("result"), str):
                    answer = event["result"]
                if event.get("is_error"):
                    error = str(event.get("subtype") or "the session ended in an error")
            elif event["type"] == "assistant":
                content = (event.get("message") or {}).get("content") or ()
                assistant += [
                    str(block.get("text") or "")
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "text"
                ]

        if not streamed:
            return stdout, None
        if answer is None:
            answer = "\n".join(part for part in assistant if part.strip())
        return answer, error
