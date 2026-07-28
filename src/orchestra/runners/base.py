"""The vendor seam.

Subclasses implement `build_argv()` and nothing else. Process spawning, timeouts,
output parsing and error shaping are shared, so adding a vendor is one small file.

Design note: `run()` never raises on agent failure. It returns `ok=False` and lets
the calling node decide — reviewer nodes turn a failed call into a blocking verdict,
so a bad invocation costs one loop iteration instead of killing the whole run.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

from orchestra.schemas import AgentSpec, PromptBundle, RunnerResult, Vendor

# Fallback timeouts by reasoning effort, used when a spec does not set one.
# Sourced from the Codex CLI guidance; the other vendors are comparable.
EFFORT_TIMEOUTS: dict[str, int] = {
    "low": 150,
    "medium": 300,
    "high": 600,
    "xhigh": 1200,
    "max": 1800,
}


# How long to wait for the output-reader threads after the agent process is gone.
# A descendant holding the pipe open is not this call's problem.
_DRAIN_GRACE_S = 10
# How long a killed process tree gets to be reaped before we stop caring.
_REAP_GRACE_S = 10


def _kill_tree(proc: subprocess.Popen) -> int:
    """SIGKILL the agent's whole process group and reap it.

    Killing `proc` alone leaves the helpers an agent CLI spawns — MCP servers, language
    servers, node daemons — running and still holding the stdout pipe. The agent is in
    its own session (`start_new_session`), so its pgid is its pid and the group can
    never contain the orchestrator.
    """
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        # The guard matters: if this pid were somehow not a group leader, its group
        # would be the orchestrator's own, and killpg would take down the run.
        if os.getpgid(proc.pid) == proc.pid:
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        proc.kill()
    try:
        return proc.wait(timeout=_REAP_GRACE_S)
    except subprocess.TimeoutExpired:  # unreapable; report it rather than block
        return -1


class RunnerError(RuntimeError):
    """Raised for programming errors, not agent failures. Agent failures set ok=False."""


def _balanced_spans(text: str) -> list[tuple[int, int]]:
    """Return (start, end) spans of brace-balanced regions at nesting depth 0.

    String-aware, so braces inside JSON string values do not confuse the scan.
    """
    spans: list[tuple[int, int]] = []
    depth = 0
    start = -1
    in_string = False
    escaped = False

    for i, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth > 0:
            depth -= 1
            if depth == 0 and start >= 0:
                spans.append((start, i + 1))
    return spans


def extract_json(text: str) -> dict | None:
    """Pull our JSON object out of an agent's stdout.

    Agent CLIs wrap output in prose and code fences no matter how firmly the prompt
    says not to, so this is deliberately forgiving. The contract asks for a single
    trailing object, so later candidates are preferred over earlier ones.
    """
    stripped = text.strip()
    try:
        parsed = json.loads(stripped)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass

    for start, end in reversed(_balanced_spans(text)):
        try:
            parsed = json.loads(text[start:end])
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


@dataclass
class RecordedCall:
    """One invocation, retained by StubRunner so graph tests can assert on it."""

    spec: AgentSpec
    bundle: PromptBundle
    cwd: Path


class BaseRunner(ABC):
    vendor: ClassVar[Vendor]

    @abstractmethod
    def build_argv(
        self,
        spec: AgentSpec,
        bundle: PromptBundle,
        cwd: Path,
        tmpdir: Path,
    ) -> list[str]:
        """Return the argv to execute.

        `tmpdir` is a scratch directory that exists for the duration of the call and
        is removed afterwards — write helper files there (Claude's system-prompt file,
        for instance). Do not return a shell string; argv is executed without a shell.
        """

    def reduce_output(self, stdout: str) -> tuple[str, str | None]:
        """Split raw stdout into (the agent's answer, a vendor-reported error).

        Most CLIs print the answer and nothing else, so the default is the identity. It
        exists for the vendors whose *watchable* output format is a transcript: making a
        run followable means asking for one event per line as the agent works, and the
        artifact the next agent reads must still be the answer rather than the log of how
        it was reached.

        The error half is for a vendor that reports failure in-band. Exit codes are
        checked first and cover the ordinary cases; this covers the ones that exit 0 and
        say so in the transcript instead.
        """
        return stdout, None

    def run(
        self,
        spec: AgentSpec,
        bundle: PromptBundle,
        cwd: Path,
        *,
        expect_json: bool = True,
        log_prefix: Path | None = None,
        meta: dict | None = None,
    ) -> RunnerResult:
        timeout = spec.timeout_s or EFFORT_TIMEOUTS.get(spec.effort, 600)
        started = time.monotonic()

        with tempfile.TemporaryDirectory(prefix="orchestra-") as td:
            argv = self.build_argv(spec, bundle, Path(cwd), Path(td))

            # NOT with_suffix(): "investigate.v1".with_suffix(".log") is "investigate.log",
            # which silently collides every iteration into one file.
            log_path = Path(str(log_prefix) + ".log") if log_prefix else None
            meta_path = Path(str(log_prefix) + ".meta.json") if log_prefix else None
            if log_prefix is not None:
                log_prefix.parent.mkdir(parents=True, exist_ok=True)
                Path(str(log_prefix) + ".prompt.md").write_text(
                    f"# System\n\n{bundle.system}\n\n# User\n\n{bundle.user}\n",
                    encoding="utf-8",
                )

            try:
                proc = subprocess.Popen(
                    argv,
                    cwd=str(cwd),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    # Required: `codex exec` reads stdin even when the prompt is
                    # positional, and blocks forever if stdin is neither a TTY nor
                    # closed. Symptom is zero bytes of output and zero CPU.
                    stdin=subprocess.DEVNULL,
                    # Its own session, so the agent's pgid is its pid. That is what
                    # makes signalling the *group* safe — it can never reach the
                    # orchestrator — and killing the group is the only way to stop the
                    # helpers agent CLIs spawn (MCP servers, language servers).
                    start_new_session=True,
                )
            except FileNotFoundError as exc:
                return RunnerResult(
                    ok=False,
                    raw_stdout="",
                    error=f"{argv[0]!r} not found on PATH: {exc}",
                    duration_s=time.monotonic() - started,
                    exit_code=-1,
                )
            except OSError as exc:
                return RunnerResult(
                    ok=False,
                    raw_stdout="",
                    error=f"could not spawn {argv[0]!r}: {exc}",
                    duration_s=time.monotonic() - started,
                    exit_code=-1,
                )

            # Written twice: now (so a viewer can show "running", and knows which pid
            # to kill) and again on exit with the outcome.
            meta_out: dict = {
                **(meta or {}),
                "pid": proc.pid,
                "argv": argv,
                "started_at": datetime.now(UTC).isoformat(),
                "finished_at": None,
                "exit_code": None,
            }
            if meta_path is not None:
                meta_path.write_text(json.dumps(meta_out, indent=2), encoding="utf-8")

            chunks: list[str] = []
            stderr_lines: list[str] = []
            # buffering=1 = line-buffered: a tail must see output within a second
            # of the agent producing it.
            log_file = log_path.open("w", buffering=1, encoding="utf-8") if log_path else None

            def _pump_stdout() -> None:
                for line in proc.stdout:  # type: ignore[union-attr]
                    chunks.append(line)
                    if log_file:
                        log_file.write(line)

            reader = threading.Thread(target=_pump_stdout, daemon=True)
            reader.start()
            drain = threading.Thread(target=lambda: stderr_lines.extend(proc.stderr), daemon=True)
            drain.start()

            # Wait on the *process*, never on the pipe. A helper the agent spawned
            # inherits stdout and holds it open long after the agent itself is gone, so
            # reading to EOF is unbounded — that is what made both the timeout and the
            # UI's kill button unenforceable.
            timed_out = False
            try:
                exit_code = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                exit_code = _kill_tree(proc)
            except BaseException:  # Ctrl-C must not leave an agent tree running
                _kill_tree(proc)
                raise
            finally:
                # Bounded joins: whatever the descendants are doing with the pipe is no
                # longer this call's problem. Losing a trailing line beats hanging.
                reader.join(timeout=_DRAIN_GRACE_S)
                drain.join(timeout=_DRAIN_GRACE_S)
                if log_file:
                    for line in list(stderr_lines):
                        log_file.write(f"[stderr] {line}")
                    log_file.close()

            if meta_path is not None:
                meta_out["finished_at"] = datetime.now(UTC).isoformat()
                meta_out["exit_code"] = exit_code
                meta_path.write_text(json.dumps(meta_out, indent=2), encoding="utf-8")

        elapsed = time.monotonic() - started
        stdout = "".join(chunks)
        stderr = "".join(stderr_lines)
        # Everything below reads the *answer*, never the transcript it may have arrived
        # in: a stream-json line mentioning a tool call would otherwise be scanned for
        # our verdict, and a transcript would be saved as the artifact.
        text, vendor_error = self.reduce_output(stdout)

        if timed_out:
            return RunnerResult(
                ok=False,
                raw_stdout=stdout,
                text=text,
                error=f"timeout after {timeout}s",
                duration_s=elapsed,
                exit_code=-1,
            )
        if exit_code != 0:
            return RunnerResult(
                ok=False,
                raw_stdout=stdout,
                text=text,
                error=f"exit {exit_code}: {stderr[-2000:].strip()}",
                duration_s=elapsed,
                exit_code=exit_code,
            )
        if vendor_error is not None:
            return RunnerResult(
                ok=False,
                raw_stdout=stdout,
                text=text,
                error=vendor_error,
                duration_s=elapsed,
                exit_code=exit_code,
            )
        if not expect_json:
            return RunnerResult(ok=True, raw_stdout=stdout, text=text, duration_s=elapsed)

        parsed = extract_json(text)
        if parsed is None:
            return RunnerResult(
                ok=False,
                raw_stdout=stdout,
                text=text,
                error="failed to parse a JSON object from agent stdout",
                duration_s=elapsed,
            )
        return RunnerResult(
            ok=True, raw_stdout=stdout, text=text, parsed=parsed, duration_s=elapsed
        )


class StubRunner(BaseRunner):
    """Deterministic scripted responses for graph tests.

    Graph-level tests must never spawn a real agent: they would be slow, cost money,
    and be non-deterministic. Every test of `work_item.py` and `graph.py` uses this.
    """

    vendor = "stub"

    def __init__(self, responses: list[dict]):
        self.responses = responses
        self.call_count = 0
        self.calls: list[RecordedCall] = []

    def build_argv(self, spec, bundle, cwd, tmpdir):  # pragma: no cover
        raise RunnerError("StubRunner does not spawn processes")

    def run(
        self,
        spec: AgentSpec,
        bundle: PromptBundle,
        cwd: Path,
        *,
        expect_json: bool = True,
        log_prefix: Path | None = None,
        meta: dict | None = None,
    ) -> RunnerResult:
        if self.call_count >= len(self.responses):
            raise RunnerError(
                f"StubRunner exhausted after {self.call_count} calls — the graph "
                "looped more times than the test scripted responses for"
            )
        payload = self.responses[self.call_count]
        self.call_count += 1
        self.calls.append(RecordedCall(spec=spec, bundle=bundle, cwd=Path(cwd)))
        # A scripted failure: what a killed, crashed or timed-out agent looks like to a
        # node. Tests of the kill seam need one that ok=True responses cannot express.
        if "__error__" in payload:
            return RunnerResult(ok=False, raw_stdout="", error=str(payload["__error__"]))
        return RunnerResult(ok=True, raw_stdout=json.dumps(payload), parsed=payload)
