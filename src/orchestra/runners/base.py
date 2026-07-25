"""The vendor seam.

Subclasses implement `build_argv()` and nothing else. Process spawning, timeouts,
output parsing and error shaping are shared, so adding a vendor is one small file.

Design note: `run()` never raises on agent failure. It returns `ok=False` and lets
the calling node decide — reviewer nodes turn a failed call into a blocking verdict,
so a bad invocation costs one loop iteration instead of killing the whole run.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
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

    def run(
        self,
        spec: AgentSpec,
        bundle: PromptBundle,
        cwd: Path,
        *,
        expect_json: bool = True,
    ) -> RunnerResult:
        timeout = spec.timeout_s or EFFORT_TIMEOUTS.get(spec.effort, 600)
        started = time.monotonic()

        with tempfile.TemporaryDirectory(prefix="orchestra-") as td:
            argv = self.build_argv(spec, bundle, Path(cwd), Path(td))
            try:
                proc = subprocess.run(
                    argv,
                    cwd=str(cwd),
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    # Required: `codex exec` reads stdin even when the prompt is
                    # positional, and blocks forever if stdin is neither a TTY nor
                    # closed. Symptom is zero bytes of output and zero CPU.
                    stdin=subprocess.DEVNULL,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return RunnerResult(
                    ok=False,
                    raw_stdout="",
                    error=f"timeout after {timeout}s",
                    duration_s=time.monotonic() - started,
                    exit_code=-1,
                )
            except FileNotFoundError as exc:
                return RunnerResult(
                    ok=False,
                    raw_stdout="",
                    error=f"{argv[0]!r} not found on PATH: {exc}",
                    duration_s=time.monotonic() - started,
                    exit_code=-1,
                )

        elapsed = time.monotonic() - started

        if proc.returncode != 0:
            return RunnerResult(
                ok=False,
                raw_stdout=proc.stdout,
                error=f"exit {proc.returncode}: {proc.stderr[-2000:].strip()}",
                duration_s=elapsed,
                exit_code=proc.returncode,
            )

        if not expect_json:
            return RunnerResult(ok=True, raw_stdout=proc.stdout, duration_s=elapsed)

        parsed = extract_json(proc.stdout)
        if parsed is None:
            return RunnerResult(
                ok=False,
                raw_stdout=proc.stdout,
                error="failed to parse a JSON object from agent stdout",
                duration_s=elapsed,
            )

        return RunnerResult(ok=True, raw_stdout=proc.stdout, parsed=parsed, duration_s=elapsed)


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
    ) -> RunnerResult:
        if self.call_count >= len(self.responses):
            raise RunnerError(
                f"StubRunner exhausted after {self.call_count} calls — the graph "
                "looped more times than the test scripted responses for"
            )
        payload = self.responses[self.call_count]
        self.call_count += 1
        self.calls.append(RecordedCall(spec=spec, bundle=bundle, cwd=Path(cwd)))
        return RunnerResult(ok=True, raw_stdout=json.dumps(payload), parsed=payload)
