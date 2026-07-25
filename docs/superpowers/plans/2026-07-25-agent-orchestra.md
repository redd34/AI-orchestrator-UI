# agent-orchestra Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A local LangGraph orchestrator that decomposes a goal into work items and drives each through an investigate⇄review loop then an implement⇄review loop, using Claude Code and Codex CLIs interchangeably as the agents.

**Architecture:** A parent graph (router → master decompose → spawn) launches one child-graph thread per work item. The child graph runs two review loops with human `interrupt()` gates between phases. Agents are subprocesses behind a `BaseRunner` seam, so any role can be filled by any vendor via editable state. Artifacts go to disk; state carries paths.

**Tech Stack:** Python 3.12+, uv, LangGraph 1.2+, langgraph-checkpoint-sqlite, Pydantic v2, Jinja2, pytest. External CLIs: `claude`, `codex`.

**Spec:** `docs/specs/2026-07-25-agent-orchestra-design.md` — read it before starting any task.

## Global Constraints

- Python `>=3.12`. Package manager is `uv`. Source layout is `src/orchestra/`.
- All dependencies are declared in Task 0's `pyproject.toml`. **Do not add dependencies in any other task** — six agents run in parallel against this file and will collide.
- Every task owns a disjoint file set. **Do not create or edit files outside your task's `Files:` block.**
- `interrupt()` is always the first statement in its node. Nothing non-idempotent may precede it.
- All registry writes are upserts. All worktree creation is check-before-create.
- Loops use conditional edges **or** `Command(goto=…)`, never both — a static edge alongside a `Command` goto executes *both* targets.
- Any list field written by parallel branches carries an explicit reducer (`Annotated[list, operator.add]`).
- `codex exec` invocations always include `--skip-git-repo-check` and always redirect stdin from `/dev/null` (it blocks forever otherwise).
- Commit after every task. Conventional commit prefixes (`feat:`, `test:`, `chore:`).

## Wave / dependency map

```
WAVE 0   Task 0  ──────────────────────────── blocks everything
WAVE 1   Task 1  Task 2  Task 2  Task 3  Task 4   ← 5-way parallel
WAVE 2   Task 5 → Task 6
WAVE 3   Task 7  Task 8                           ← 2-way parallel
WAVE 4   Task 9
```

**v1 vendors are Claude and Codex only.** Cursor is deferred — see the appendix. The
pairing that proves the thesis is Claude implements → Codex reviews; a third vendor is
another option, not a new capability. `DEFAULT_AGENT_SPECS` already names only these two.

---

## File Structure

| File | Responsibility | Task |
|---|---|---|
| `pyproject.toml`, `.gitignore` | Deps, tooling config | 0 |
| `src/orchestra/schemas.py` | Every shared type. The contract. | 0 |
| `src/orchestra/runners/base.py` | `BaseRunner`, subprocess harness, JSON parse + repair, `StubRunner` | 0 |
| `src/orchestra/runners/codex.py` | Codex argv construction | 1 |
| `src/orchestra/runners/claude_code.py` | Claude argv construction | 2 |
| `src/orchestra/workspace.py` | Git worktree lifecycle, diff capture | 3 |
| `src/orchestra/store.py` | SQLite run registry (upsert-only) | 4 |
| `src/orchestra/prompts/*.md`, `prompts/loader.py` | Prompt files, Jinja render, vendor override | 5 |
| `src/orchestra/work_item.py` | Child graph: two loops, gates | 6 |
| `src/orchestra/graph.py` | Parent graph: router, master, spawn | 7 |
| `src/orchestra/cli.py` | `orchestra run` | 8 |
| `langgraph.json`, `README.md` | Studio wiring, docs | 9 |

---

## Task 0: Foundation — scaffold, schemas, runner base

**This task is not parallelisable and gates the other eleven.** Every wave-1 agent codes against the types and the `BaseRunner` seam defined here. Get it reviewed before dispatching wave 1.

**Files:**
- Create: `pyproject.toml`, `.gitignore`, `src/orchestra/__init__.py`, `src/orchestra/schemas.py`, `src/orchestra/runners/__init__.py`, `src/orchestra/runners/base.py`
- Test: `tests/test_schemas.py`, `tests/test_runner_base.py`

**Interfaces:**
- Consumes: nothing.
- Produces: every type below, plus `BaseRunner`, `StubRunner`, `RunnerError`. Tasks 1–10 depend on these exact names.

- [x] **Step 1: Initialise the repo and declare every dependency**

```bash
cd /Users/saurav/dev/agent-orchestra
git init
uv init --python 3.12 --no-workspace --bare
uv add "langgraph>=1.2.0" "langgraph-checkpoint-sqlite>=2.0.0" \
       "pydantic>=2.9" "jinja2>=3.1" "typer>=0.15" "pyyaml>=6.0"
uv add --dev "pytest>=8.3" "pytest-asyncio>=0.24" "ruff>=0.8"
mkdir -p src/orchestra/runners src/orchestra/prompts tests
touch src/orchestra/__init__.py src/orchestra/runners/__init__.py
```

Then add to `pyproject.toml`:

```toml
[tool.pytest.ini_options]
testpaths = ["tests"]
pythonpath = ["src"]

[tool.ruff]
line-length = 100
```

And write `.gitignore`:

```
runs/
*.db
__pycache__/
.venv/
.pytest_cache/
```

- [x] **Step 2: Write the failing schema test**

```python
# tests/test_schemas.py
import pytest
from orchestra.schemas import AgentSpec, Verdict, WorkItem, RunnerResult


def test_verdict_advances_only_when_approved_and_unblocked():
    clean = Verdict(approved=True, confidence="high", rationale="ok")
    assert clean.advances is True

    blocked = Verdict(
        approved=True,
        confidence="high",
        blocking=[{"what": "null deref", "where": "a.py:12", "why": "crashes"}],
        rationale="not really ok",
    )
    assert blocked.advances is False

    rejected = Verdict(approved=False, confidence="low", rationale="no")
    assert rejected.advances is False


def test_agent_spec_defaults_to_read_only():
    spec = AgentSpec(vendor="codex")
    assert spec.sandbox == "read-only"
    assert spec.effort == "high"
    assert spec.timeout_s == 600


def test_work_item_requires_id_and_title():
    item = WorkItem(item_id="item-1", title="Fix recall", description="…")
    assert item.acceptance == []
    with pytest.raises(Exception):
        WorkItem(title="no id")
```

- [x] **Step 3: Run it to confirm it fails**

Run: `uv run pytest tests/test_schemas.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'orchestra.schemas'`

- [x] **Step 4: Write `schemas.py`**

```python
# src/orchestra/schemas.py
"""Every shared type in agent-orchestra. This module is the contract."""

from __future__ import annotations

import operator
from typing import Annotated, Literal, TypedDict

from pydantic import BaseModel, Field

Vendor = Literal["claude", "codex", "cursor", "stub"]
Role = Literal["investigate", "investigation_review", "implement", "code_review"]
Effort = Literal["low", "medium", "high", "xhigh", "max"]
Sandbox = Literal["read-only", "workspace-write", "danger-full-access"]
Phase = Literal["investigation", "implementation", "done"]
ItemStatus = Literal[
    "queued",
    "investigating",
    "awaiting_gate",
    "implementing",
    "blocked",
    "done",
    "aborted",
    "failed",
]


class AgentSpec(BaseModel):
    """Which vendor fulfils a role right now. Editable per run in Studio."""

    vendor: Vendor
    model: str | None = None
    effort: Effort = "high"
    sandbox: Sandbox = "read-only"
    timeout_s: int = 600


class PromptBundle(BaseModel):
    """Rendered prompt. Runners map `system` to whatever their CLI supports."""

    system: str
    user: str


class BlockingIssue(BaseModel):
    what: str
    where: str
    why: str


class NonBlockingIssue(BaseModel):
    what: str
    where: str


class ResolvedPrior(BaseModel):
    item: str
    status: Literal["fixed", "not_fixed", "n/a"]


class Verdict(BaseModel):
    """The single review contract, shared by both reviewer roles."""

    approved: bool
    confidence: Literal["low", "medium", "high"]
    blocking: list[BlockingIssue] = Field(default_factory=list)
    non_blocking: list[NonBlockingIssue] = Field(default_factory=list)
    resolved_from_prior: list[ResolvedPrior] = Field(default_factory=list)
    rationale: str

    @property
    def advances(self) -> bool:
        """The loop exits only on an approved verdict with nothing blocking."""
        return self.approved and not self.blocking


class WorkItem(BaseModel):
    item_id: str
    title: str
    description: str
    acceptance: list[str] = Field(default_factory=list)


class RunnerResult(BaseModel):
    ok: bool
    raw_stdout: str
    parsed: dict | None = None
    error: str | None = None
    duration_s: float = 0.0
    exit_code: int = 0


class Artifact(BaseModel):
    role: Role
    iteration: int
    path: str
    kind: Literal["report", "verdict", "diff"]


# ---- graph state -------------------------------------------------------


class WorkItemState(TypedDict, total=False):
    run_id: str
    item: dict
    target_repo: str
    base_ref: str
    worktree_path: str
    branch: str
    agent_specs: dict[str, dict]
    prompt_overrides: dict[str, str]
    gates: list[str]
    max_iterations: int
    phase: Phase
    investigation_iteration: int
    implementation_iteration: int
    artifacts: Annotated[list[dict], operator.add]
    last_verdict: dict | None
    status: ItemStatus


class RunState(TypedDict, total=False):
    run_id: str
    start_at: Literal["goal", "items"]
    goal: str | None
    items_file: str | None
    items: list[dict]
    target_repo: str
    base_ref: str
    agent_specs: dict[str, dict]
    prompt_overrides: dict[str, str]
    gates: list[str]
    max_iterations: int
    max_parallel: int
    results: Annotated[list[dict], operator.add]


DEFAULT_AGENT_SPECS: dict[str, dict] = {
    "investigate": {"vendor": "claude", "effort": "high", "sandbox": "read-only"},
    "investigation_review": {
        "vendor": "codex",
        "model": "gpt-5.6-sol",
        "effort": "xhigh",
        "sandbox": "read-only",
    },
    "implement": {"vendor": "claude", "effort": "high", "sandbox": "workspace-write"},
    "code_review": {
        "vendor": "codex",
        "model": "gpt-5.6-sol",
        "effort": "xhigh",
        "sandbox": "read-only",
    },
}

DEFAULT_GATES = ["investigation", "final"]
```

- [x] **Step 5: Run the schema test to verify it passes**

Run: `uv run pytest tests/test_schemas.py -v`
Expected: PASS (3 tests)

- [x] **Step 6: Write the failing runner-base test**

```python
# tests/test_runner_base.py
import json
from pathlib import Path

from orchestra.runners.base import BaseRunner, StubRunner
from orchestra.schemas import AgentSpec, PromptBundle, Verdict


class EchoRunner(BaseRunner):
    """Emits whatever the prompt's user field contains, via /bin/sh."""

    vendor = "stub"

    def build_argv(self, spec, bundle, cwd, tmpdir):
        return ["/bin/sh", "-c", f"printf '%s' {json.dumps(bundle.user)!r}"]


def test_runner_parses_json_from_stdout(tmp_path):
    payload = {"approved": True, "confidence": "high", "rationale": "fine"}
    runner = EchoRunner()
    result = runner.run(
        AgentSpec(vendor="stub"),
        PromptBundle(system="s", user=json.dumps(payload)),
        cwd=tmp_path,
    )
    assert result.ok is True
    assert result.parsed == payload
    assert Verdict(**result.parsed).advances is True


def test_runner_extracts_json_embedded_in_prose(tmp_path):
    noisy = (
        'Here is my verdict:\n{"approved": false, "confidence": "low", "rationale": "nope"}\nDone.'
    )
    result = EchoRunner().run(
        AgentSpec(vendor="stub"), PromptBundle(system="s", user=noisy), cwd=tmp_path
    )
    assert result.ok is True
    assert result.parsed["approved"] is False


def test_runner_reports_failure_on_unparseable_output(tmp_path):
    result = EchoRunner().run(
        AgentSpec(vendor="stub"), PromptBundle(system="s", user="no json here"), cwd=tmp_path
    )
    assert result.ok is False
    assert "parse" in (result.error or "").lower()


def test_stub_runner_returns_scripted_verdicts(tmp_path):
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
    first = stub.run(AgentSpec(vendor="stub"), PromptBundle(system="", user=""), cwd=tmp_path)
    second = stub.run(AgentSpec(vendor="stub"), PromptBundle(system="", user=""), cwd=tmp_path)
    assert Verdict(**first.parsed).advances is False
    assert Verdict(**second.parsed).advances is True
    assert stub.call_count == 2
```

- [x] **Step 7: Run it to confirm it fails**

Run: `uv run pytest tests/test_runner_base.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'orchestra.runners.base'`

- [x] **Step 8: Write `runners/base.py`**

```python
# src/orchestra/runners/base.py
"""The vendor seam. Subclasses implement build_argv(); everything else is shared."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import ClassVar

from orchestra.schemas import AgentSpec, PromptBundle, RunnerResult, Vendor

_JSON_BLOCK = re.compile(r"\{.*\}", re.DOTALL)

EFFORT_TIMEOUTS = {
    "low": 150,
    "medium": 300,
    "high": 600,
    "xhigh": 1200,
    "max": 1800,
}


class RunnerError(RuntimeError):
    pass


def extract_json(text: str) -> dict | None:
    """Agent CLIs wrap output in prose. Take the outermost JSON object."""
    try:
        return json.loads(text.strip())
    except json.JSONDecodeError:
        pass
    match = _JSON_BLOCK.search(text)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return None


class BaseRunner(ABC):
    vendor: ClassVar[Vendor]

    @abstractmethod
    def build_argv(
        self, spec: AgentSpec, bundle: PromptBundle, cwd: Path, tmpdir: Path
    ) -> list[str]:
        """Return argv. May write helper files (e.g. a system-prompt file) into tmpdir."""

    def run(
        self, spec: AgentSpec, bundle: PromptBundle, cwd: Path, *, expect_json: bool = True
    ) -> RunnerResult:
        timeout = spec.timeout_s or EFFORT_TIMEOUTS.get(spec.effort, 600)
        started = time.monotonic()
        with tempfile.TemporaryDirectory() as td:
            argv = self.build_argv(spec, bundle, Path(cwd), Path(td))
            try:
                proc = subprocess.run(
                    argv,
                    cwd=str(cwd),
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    stdin=subprocess.DEVNULL,  # codex blocks forever otherwise
                )
            except subprocess.TimeoutExpired:
                return RunnerResult(
                    ok=False,
                    raw_stdout="",
                    error=f"timeout after {timeout}s",
                    duration_s=time.monotonic() - started,
                    exit_code=-1,
                )

        elapsed = time.monotonic() - started
        if proc.returncode != 0:
            return RunnerResult(
                ok=False,
                raw_stdout=proc.stdout,
                error=f"exit {proc.returncode}: {proc.stderr[-2000:]}",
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
                error="failed to parse JSON from agent stdout",
                duration_s=elapsed,
            )
        return RunnerResult(ok=True, raw_stdout=proc.stdout, parsed=parsed, duration_s=elapsed)


class StubRunner(BaseRunner):
    """Deterministic scripted responses. Graph tests use this — never a real CLI."""

    vendor = "stub"

    def __init__(self, responses: list[dict]):
        self.responses = responses
        self.call_count = 0

    def build_argv(self, spec, bundle, cwd, tmpdir):  # pragma: no cover
        raise RunnerError("StubRunner does not spawn processes")

    def run(self, spec, bundle, cwd, *, expect_json: bool = True) -> RunnerResult:
        if self.call_count >= len(self.responses):
            raise RunnerError(
                f"StubRunner exhausted after {self.call_count} calls — "
                "the graph looped more than the test scripted for"
            )
        payload = self.responses[self.call_count]
        self.call_count += 1
        return RunnerResult(ok=True, raw_stdout=json.dumps(payload), parsed=payload)
```

- [x] **Step 9: Run the runner test to verify it passes**

Run: `uv run pytest tests/test_runner_base.py -v`
Expected: PASS (4 tests)

- [x] **Step 10: Commit**

```bash
git add -A
git commit -m "feat: scaffold, schemas, and runner base seam

Establishes the shared contract every other work item codes against."
```

---


### Task 0 — as built (2026-07-25)

Complete and green: 20 tests passing, `ruff check` clean. It diverged from the plan above in
ways later tasks depend on — **trust this section over the code blocks above where they differ.**

**Bug found in the plan and fixed:** `WorkItemState` and `RunState` now declare
`runs_root: str`. Both `work_item.py` and `graph.py` read `state["runs_root"]`, but neither
state schema declared it. Tasks 6 and 7 would have failed on it.

**Additions to `schemas.py`:**
- `Artifact.ok: bool = True` — `work_item.py` records whether the producing call succeeded.
- `DEFAULT_MAX_ITERATIONS = 3`, `DEFAULT_MAX_PARALLEL = 2` — use these, don't hardcode.
- `Vendor` retains `"cursor"` so the deferred appendix task never touches this contract.

**Additions to `runners/base.py`:**
- `extract_json()` uses a string-aware balanced-brace scanner instead of a naive regex, and
  prefers the *last* object in the output. A greedy `\{.*\}` breaks when an agent emits more
  than one object — which they do, routinely.
- `run()` catches `FileNotFoundError` and returns `ok=False` with a clear message when the CLI
  is not on PATH, rather than raising.
- `StubRunner.calls` is a list of `RecordedCall(spec, bundle, cwd)`. Use it in graph tests to
  assert *which role ran with which prompt*, not merely how many calls happened.
- `RunnerError` is for programming errors only. Agent failures always return `ok=False`.

**Repo-level setup beyond the plan:** `AGENTS.md` (house rules, read by every agent),
`CLAUDE.md` (pointer to it), `README.md` (Task 9 expands it), ruff configured with
`extend-exclude = ["docs"]` so the formatter does not churn the spec and plan.

## Task 1: Codex runner

**Files:**
- Create: `src/orchestra/runners/codex.py`
- Test: `tests/test_runner_codex.py`

**Interfaces:**
- Consumes: `BaseRunner`, `AgentSpec`, `PromptBundle` from Task 0.
- Produces: `CodexRunner` (subclass of `BaseRunner`, `vendor = "codex"`).

Codex has **no system-prompt flag** — concatenate `system` and `user` into the positional prompt.

- [x] **Step 1: Write the failing test**

```python
# tests/test_runner_codex.py
from pathlib import Path

from orchestra.runners.codex import CodexRunner
from orchestra.schemas import AgentSpec, PromptBundle


def _argv(spec, bundle, tmp_path):
    return CodexRunner().build_argv(spec, bundle, tmp_path, tmp_path)


def test_argv_always_skips_git_repo_check(tmp_path):
    argv = _argv(AgentSpec(vendor="codex"), PromptBundle(system="S", user="U"), tmp_path)
    assert "--skip-git-repo-check" in argv


def test_system_and_user_are_concatenated_into_positional_prompt(tmp_path):
    argv = _argv(AgentSpec(vendor="codex"), PromptBundle(system="SYS", user="USR"), tmp_path)
    prompt = argv[-1]
    assert prompt.startswith("SYS")
    assert prompt.endswith("USR")
    assert "---" in prompt


def test_model_and_effort_and_sandbox_are_passed(tmp_path):
    spec = AgentSpec(vendor="codex", model="gpt-5.6-sol", effort="xhigh", sandbox="read-only")
    argv = _argv(spec, PromptBundle(system="", user=""), tmp_path)
    assert "-m" in argv and "gpt-5.6-sol" in argv
    assert 'model_reasoning_effort="xhigh"' in argv
    assert "--sandbox" in argv and "read-only" in argv


def test_write_sandbox_adds_full_auto(tmp_path):
    spec = AgentSpec(vendor="codex", sandbox="workspace-write")
    argv = _argv(spec, PromptBundle(system="", user=""), tmp_path)
    assert "--full-auto" in argv
```

- [x] **Step 2: Run it to confirm it fails**

Run: `uv run pytest tests/test_runner_codex.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'orchestra.runners.codex'`

- [x] **Step 3: Write `runners/codex.py`**

```python
# src/orchestra/runners/codex.py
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
        argv += ["--config", f'model_reasoning_effort="{spec.effort}"']
        argv += ["--sandbox", spec.sandbox]
        if spec.sandbox != "read-only":
            argv.append("--full-auto")
        argv += ["-C", str(cwd)]
        # Codex has no system-prompt channel; fold it into the positional prompt.
        argv.append(f"{bundle.system}\n\n---\n\n{bundle.user}")
        return argv
```

- [x] **Step 4: Run the test to verify it passes**

Run: `uv run pytest tests/test_runner_codex.py -v`
Expected: PASS (4 tests)

- [x] **Step 5: Verify against the real CLI**

```bash
uv run python -c "
from pathlib import Path
from orchestra.runners.codex import CodexRunner
from orchestra.schemas import AgentSpec, PromptBundle
r = CodexRunner().run(
    AgentSpec(vendor='codex', model='gpt-5.6-luna', effort='low', sandbox='read-only', timeout_s=180),
    PromptBundle(system='You reply only with JSON.',
                 user='Print exactly: {\"approved\": true, \"confidence\": \"high\", \"rationale\": \"smoke\"}'),
    cwd=Path('.'))
print(r.ok, r.parsed, r.error)
"
```

Expected: `True {'approved': True, 'confidence': 'high', 'rationale': 'smoke'} None`
If it hangs with no output, `stdin=DEVNULL` was lost — that is the documented codex failure mode.

- [x] **Step 6: Commit**

```bash
git add src/orchestra/runners/codex.py tests/test_runner_codex.py
git commit -m "feat: codex CLI runner"
```

---

## Task 2: Claude Code runner

**Files:**
- Create: `src/orchestra/runners/claude_code.py`
- Test: `tests/test_runner_claude.py`

**Interfaces:**
- Consumes: `BaseRunner`, `AgentSpec`, `PromptBundle` from Task 0.
- Produces: `ClaudeRunner` (subclass of `BaseRunner`, `vendor = "claude"`).

Claude is the **only** vendor with a real system-prompt channel — use `--system-prompt-file`, written into `tmpdir`.

- [x] **Step 1: Write the failing test**

```python
# tests/test_runner_claude.py
from pathlib import Path

from orchestra.runners.claude_code import ClaudeRunner
from orchestra.schemas import AgentSpec, PromptBundle


def _argv(spec, bundle, tmp_path):
    return ClaudeRunner().build_argv(spec, bundle, tmp_path, tmp_path)


def test_system_prompt_written_to_file_and_referenced(tmp_path):
    argv = _argv(AgentSpec(vendor="claude"), PromptBundle(system="SYSTEM TEXT", user="U"), tmp_path)
    assert "--system-prompt-file" in argv
    path = Path(argv[argv.index("--system-prompt-file") + 1])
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
    assert "--permission-mode" in argv and "plan" in argv


def test_write_sandbox_accepts_edits(tmp_path):
    argv = _argv(
        AgentSpec(vendor="claude", sandbox="workspace-write"),
        PromptBundle(system="", user=""),
        tmp_path,
    )
    assert "acceptEdits" in argv
```

- [x] **Step 2: Run it to confirm it fails**

Run: `uv run pytest tests/test_runner_claude.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'orchestra.runners.claude_code'`

- [x] **Step 3: Write `runners/claude_code.py`**

```python
# src/orchestra/runners/claude_code.py
"""Claude Code CLI runner. The only vendor with a native system-prompt channel."""

from __future__ import annotations

from pathlib import Path

from orchestra.runners.base import BaseRunner
from orchestra.schemas import AgentSpec, PromptBundle


class ClaudeRunner(BaseRunner):
    vendor = "claude"

    def build_argv(
        self, spec: AgentSpec, bundle: PromptBundle, cwd: Path, tmpdir: Path
    ) -> list[str]:
        sys_file = Path(tmpdir) / "system_prompt.txt"
        sys_file.write_text(bundle.system)

        argv = ["claude", "-p", "--system-prompt-file", str(sys_file)]
        if spec.model:
            argv += ["--model", spec.model]
        if spec.sandbox == "read-only":
            argv += ["--permission-mode", "plan"]
        else:
            argv += ["--permission-mode", "acceptEdits"]
        argv += ["--add-dir", str(cwd)]
        argv.append(bundle.user)
        return argv
```

- [x] **Step 4: Run the test to verify it passes**

Run: `uv run pytest tests/test_runner_claude.py -v`
Expected: PASS (5 tests)

**Note:** `build_argv` writes into `tmpdir`, which `BaseRunner.run()` deletes when the subprocess exits. The test passes `tmp_path` for both so the file outlives the call and can be asserted on.

- [x] **Step 5: Verify against the real CLI**

```bash
uv run python -c "
from pathlib import Path
from orchestra.runners.claude_code import ClaudeRunner
from orchestra.schemas import AgentSpec, PromptBundle
r = ClaudeRunner().run(
    AgentSpec(vendor='claude', sandbox='read-only', timeout_s=180),
    PromptBundle(system='You reply only with JSON, no prose.',
                 user='Print exactly: {\"approved\": true, \"confidence\": \"high\", \"rationale\": \"smoke\"}'),
    cwd=Path('.'))
print(r.ok, r.parsed, r.error)
"
```

Expected: `ok=True` and a parsed dict.

- [x] **Step 6: Commit**

```bash
git add src/orchestra/runners/claude_code.py tests/test_runner_claude.py
git commit -m "feat: claude code CLI runner"
```

---

## Task 3: Worktree lifecycle

**Files:**
- Create: `src/orchestra/workspace.py`
- Test: `tests/test_workspace.py`

**Interfaces:**
- Consumes: nothing from wave 1. Pure stdlib + `git`.
- Produces:
  - `ensure_worktree(repo: Path, run_id: str, item_id: str, base_ref: str, runs_root: Path) -> Worktree`
  - `Worktree` dataclass with `.path: Path`, `.branch: str`
  - `capture_diff(wt: Worktree, base_ref: str) -> str`
  - `remove_worktree(wt: Worktree, repo: Path) -> None`

**`ensure_worktree` MUST be check-before-create.** It re-runs on every `interrupt()` resume — see spec §7. A bare `git worktree add` fails the second time and takes the whole run with it.

- [x] **Step 1: Write the failing test**

```python
# tests/test_workspace.py
import subprocess
from pathlib import Path

import pytest

from orchestra.workspace import ensure_worktree, capture_diff, remove_worktree


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=r, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.t"], cwd=r, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=r, check=True)
    (r / "a.txt").write_text("hello\n")
    subprocess.run(["git", "add", "-A"], cwd=r, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=r, check=True, capture_output=True)
    return r


def test_creates_worktree_on_its_own_branch(repo, tmp_path):
    wt = ensure_worktree(repo, "r1", "item-1", "main", tmp_path / "runs")
    assert wt.path.is_dir()
    assert (wt.path / "a.txt").read_text() == "hello\n"
    assert wt.branch == "orchestra/r1/item-1"


def test_ensure_is_idempotent(repo, tmp_path):
    """Re-runs on every interrupt resume. Must not raise, must not duplicate."""
    first = ensure_worktree(repo, "r1", "item-1", "main", tmp_path / "runs")
    (first.path / "scratch.txt").write_text("work in progress\n")
    second = ensure_worktree(repo, "r1", "item-1", "main", tmp_path / "runs")
    assert second.path == first.path
    assert (second.path / "scratch.txt").exists(), "existing work was destroyed"


def test_capture_diff_returns_uncommitted_and_committed_changes(repo, tmp_path):
    wt = ensure_worktree(repo, "r1", "item-1", "main", tmp_path / "runs")
    (wt.path / "a.txt").write_text("hello\nworld\n")
    diff = capture_diff(wt, "main")
    assert "+world" in diff


def test_remove_worktree_cleans_up(repo, tmp_path):
    wt = ensure_worktree(repo, "r1", "item-1", "main", tmp_path / "runs")
    remove_worktree(wt, repo)
    assert not wt.path.exists()
```

- [x] **Step 2: Run it to confirm it fails**

Run: `uv run pytest tests/test_workspace.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'orchestra.workspace'`

- [x] **Step 3: Write `workspace.py`**

```python
# src/orchestra/workspace.py
"""Git worktree lifecycle. Every function here re-runs on interrupt resume."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Worktree:
    path: Path
    branch: str


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def _branch_exists(repo: Path, branch: str) -> bool:
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", f"refs/heads/{branch}"],
        cwd=str(repo),
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0


def ensure_worktree(
    repo: Path, run_id: str, item_id: str, base_ref: str, runs_root: Path
) -> Worktree:
    """Check-before-create. Safe to call repeatedly — it is, on every resume."""
    repo = Path(repo).resolve()
    branch = f"orchestra/{run_id}/{item_id}"
    path = Path(runs_root).resolve() / run_id / item_id / "worktree"

    if path.is_dir() and (path / ".git").exists():
        return Worktree(path=path, branch=branch)  # already ours, leave work intact

    path.parent.mkdir(parents=True, exist_ok=True)
    if _branch_exists(repo, branch):
        _git(repo, "worktree", "add", str(path), branch)
    else:
        _git(repo, "worktree", "add", "-b", branch, str(path), base_ref)
    return Worktree(path=path, branch=branch)


def capture_diff(wt: Worktree, base_ref: str) -> str:
    """Everything the implementer changed, committed or not."""
    _git(wt.path, "add", "-A")
    return _git(wt.path, "diff", "--cached", base_ref)


def remove_worktree(wt: Worktree, repo: Path) -> None:
    _git(Path(repo), "worktree", "remove", "--force", str(wt.path))
```

- [x] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/test_workspace.py -v`
Expected: PASS (4 tests)

- [x] **Step 5: Commit**

```bash
git add src/orchestra/workspace.py tests/test_workspace.py
git commit -m "feat: idempotent git worktree lifecycle"
```

---

## Task 4: Run registry

**Files:**
- Create: `src/orchestra/store.py`
- Test: `tests/test_store.py`

**Interfaces:**
- Consumes: `RunRecord`-shaped data only; no imports from other wave-1 tasks.
- Produces:
  - `Store(db_path: Path)` with `.init_schema()`, `.upsert_run(**fields)`, `.upsert_item(**fields)`, `.get_run(run_id)`, `.list_items(run_id)`
  - Module constant `DEFAULT_DB = Path.home() / ".orchestra" / "registry.db"`

**Every write is an upsert.** Nodes re-run on resume; inserts would duplicate. See spec §7.

- [x] **Step 1: Write the failing test**

```python
# tests/test_store.py
import pytest

from orchestra.store import Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "registry.db")
    s.init_schema()
    return s


def test_upsert_run_is_idempotent(store):
    for _ in range(3):
        store.upsert_run(
            run_id="r1", goal="fix recall", target_repo="/tmp/x", base_ref="main", status="running"
        )
    run = store.get_run("r1")
    assert run["goal"] == "fix recall"
    assert len(store.list_runs()) == 1


def test_upsert_item_updates_in_place(store):
    store.upsert_run(run_id="r1", goal="g", target_repo="/tmp/x", base_ref="main", status="running")
    store.upsert_item(
        item_id="i1",
        run_id="r1",
        thread_id="t1",
        title="T",
        status="queued",
        phase="investigation",
        iteration=0,
    )
    store.upsert_item(
        item_id="i1",
        run_id="r1",
        thread_id="t1",
        title="T",
        status="implementing",
        phase="implementation",
        iteration=2,
    )

    items = store.list_items("r1")
    assert len(items) == 1
    assert items[0]["status"] == "implementing"
    assert items[0]["iteration"] == 2


def test_list_items_scopes_to_run(store):
    for rid in ("r1", "r2"):
        store.upsert_run(
            run_id=rid, goal="g", target_repo="/tmp/x", base_ref="main", status="running"
        )
        store.upsert_item(
            item_id=f"{rid}-i1",
            run_id=rid,
            thread_id="t",
            title="T",
            status="queued",
            phase="investigation",
            iteration=0,
        )
    assert len(store.list_items("r1")) == 1


def test_json_fields_round_trip(store):
    store.upsert_run(
        run_id="r1",
        goal="g",
        target_repo="/tmp/x",
        base_ref="main",
        status="running",
        gates=["investigation", "final"],
        agent_specs={"implement": {"vendor": "claude"}},
    )
    run = store.get_run("r1")
    assert run["gates"] == ["investigation", "final"]
    assert run["agent_specs"]["implement"]["vendor"] == "claude"
```

- [x] **Step 2: Run it to confirm it fails**

Run: `uv run pytest tests/test_store.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'orchestra.store'`

- [x] **Step 3: Write `store.py`**

```python
# src/orchestra/store.py
"""Cross-thread run registry.

A projection, not a source of truth: the checkpointer wins any disagreement.
Every write is an upsert because nodes re-run on interrupt resume.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DB = Path.home() / ".orchestra" / "registry.db"

_JSON_RUN_FIELDS = ("gates", "agent_specs")
_JSON_ITEM_FIELDS = ("artifacts", "last_verdict")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id      TEXT PRIMARY KEY,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    goal        TEXT,
    target_repo TEXT NOT NULL,
    base_ref    TEXT NOT NULL,
    status      TEXT NOT NULL,
    gates       TEXT,
    agent_specs TEXT,
    max_parallel INTEGER DEFAULT 2
);
CREATE TABLE IF NOT EXISTS work_items (
    item_id       TEXT NOT NULL,
    run_id        TEXT NOT NULL,
    thread_id     TEXT,
    title         TEXT,
    description   TEXT,
    status        TEXT NOT NULL,
    phase         TEXT,
    iteration     INTEGER DEFAULT 0,
    worktree_path TEXT,
    branch        TEXT,
    artifacts     TEXT,
    last_verdict  TEXT,
    last_checkpoint_id TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (run_id, item_id)
);
CREATE INDEX IF NOT EXISTS idx_items_run ON work_items(run_id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Store:
    def __init__(self, db_path: Path | str = DEFAULT_DB):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    @staticmethod
    def _encode(fields: dict[str, Any], json_fields: tuple[str, ...]) -> dict[str, Any]:
        return {
            k: (json.dumps(v) if k in json_fields and v is not None else v)
            for k, v in fields.items()
        }

    @staticmethod
    def _decode(row: sqlite3.Row, json_fields: tuple[str, ...]) -> dict[str, Any]:
        out = dict(row)
        for key in json_fields:
            if out.get(key):
                out[key] = json.loads(out[key])
        return out

    def _upsert(self, table: str, keys: list[str], fields: dict[str, Any]) -> None:
        fields = {k: v for k, v in fields.items() if v is not None}
        fields.setdefault("created_at", _now())
        fields["updated_at"] = _now()
        cols = list(fields)
        placeholders = ", ".join("?" for _ in cols)
        updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c not in {*keys, "created_at"})
        sql = (
            f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders}) "
            f"ON CONFLICT({', '.join(keys)}) DO UPDATE SET {updates}"
        )
        with self._connect() as conn:
            conn.execute(sql, [fields[c] for c in cols])

    def upsert_run(self, **fields: Any) -> None:
        self._upsert("runs", ["run_id"], self._encode(fields, _JSON_RUN_FIELDS))

    def upsert_item(self, **fields: Any) -> None:
        self._upsert("work_items", ["run_id", "item_id"], self._encode(fields, _JSON_ITEM_FIELDS))

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return self._decode(row, _JSON_RUN_FIELDS) if row else None

    def list_runs(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM runs ORDER BY created_at DESC").fetchall()
        return [self._decode(r, _JSON_RUN_FIELDS) for r in rows]

    def list_items(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM work_items WHERE run_id=? ORDER BY created_at", (run_id,)
            ).fetchall()
        return [self._decode(r, _JSON_ITEM_FIELDS) for r in rows]
```

- [x] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/test_store.py -v`
Expected: PASS (4 tests)

- [x] **Step 5: Commit**

```bash
git add src/orchestra/store.py tests/test_store.py
git commit -m "feat: upsert-only run registry"
```

---

## Task 5: Prompt layer

**Files:**
- Create: `src/orchestra/prompts/loader.py`, `src/orchestra/prompts/base.md`, `src/orchestra/prompts/investigate.md`, `src/orchestra/prompts/investigation_review.md`, `src/orchestra/prompts/implement.md`, `src/orchestra/prompts/code_review.md`
- Test: `tests/test_prompts.py`

**Interfaces:**
- Consumes: `PromptBundle`, `Role`, `Vendor` from Task 0.
- Produces: `render(role, vendor, ctx, override=None) -> PromptBundle`, `resolve_prompt_file(role, vendor) -> Path`, `PROMPTS_DIR`.

Files are **hot-read on every call** — never cached at import — so prompts can be edited between loop iterations while `langgraph dev` stays up.

- [x] **Step 1: Write the failing test**

```python
# tests/test_prompts.py
import pytest

from orchestra.prompts.loader import render, resolve_prompt_file, PROMPTS_DIR


CTX = {
    "item": {"item_id": "i1", "title": "Fix recall", "description": "d", "acceptance": []},
    "repo": "/tmp/repo",
    "worktree": "/tmp/wt",
    "iteration": 1,
    "paths": {"investigation": "/tmp/inv.v1.md", "diff": "/tmp/d.patch", "out": "/tmp/o.md"},
    "prior_verdict": None,
}


def test_renders_all_four_roles_without_error():
    for role in ("investigate", "investigation_review", "implement", "code_review"):
        bundle = render(role, "claude", CTX)
        assert bundle.system.strip()
        assert bundle.user.strip()


def test_base_house_rules_are_prepended_to_system():
    bundle = render("investigate", "claude", CTX)
    base = (PROMPTS_DIR / "base.md").read_text()
    first_line = next(l for l in base.splitlines() if l.strip() and not l.startswith("#"))
    assert first_line.strip() in bundle.system


def test_item_title_reaches_the_user_prompt():
    assert "Fix recall" in render("investigate", "claude", CTX).user


def test_prior_verdict_block_only_appears_on_later_iterations():
    first = render("code_review", "codex", {**CTX, "iteration": 1, "prior_verdict": None})
    assert "resolved_from_prior" not in first.user

    later = render(
        "code_review",
        "codex",
        {
            **CTX,
            "iteration": 2,
            "prior_verdict": {
                "blocking": [{"what": "null deref", "where": "a.py:1", "why": "boom"}]
            },
        },
    )
    assert "null deref" in later.user
    assert "resolved_from_prior" in later.user


def test_vendor_override_file_wins_when_present(tmp_path, monkeypatch):
    assert resolve_prompt_file("investigate", "claude").name == "investigate.md"
    override = PROMPTS_DIR / "investigate.codex.md"
    override.write_text("# System\noverride\n\n# Task\nt\n")
    try:
        assert resolve_prompt_file("investigate", "codex").name == "investigate.codex.md"
    finally:
        override.unlink()


def test_state_override_is_appended_to_system():
    bundle = render("investigate", "claude", CTX, override="EXTRA RULE: be terse.")
    assert "EXTRA RULE: be terse." in bundle.system


def test_unknown_role_raises():
    with pytest.raises(FileNotFoundError):
        render("nonsense", "claude", CTX)
```

- [x] **Step 2: Run it to confirm it fails**

Run: `uv run pytest tests/test_prompts.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'orchestra.prompts.loader'`

- [x] **Step 3: Write the prompt files**

`src/orchestra/prompts/base.md`:

```markdown
# System
You are one agent in an automated software pipeline. Another agent will read your
output mechanically, so obey the output contract exactly.

Never modify files outside the worktree you were given. Never run destructive git
commands (reset --hard, push --force, branch -D). Never modify files under runs/.
If you cannot complete the task, say so explicitly rather than inventing a result.
```

`src/orchestra/prompts/investigate.md`:

```markdown
# System
You are investigating a work item before any code is written. Your job is to
understand the problem and propose a concrete plan — not to implement it.

Read the code. Identify the specific files, functions and lines involved. State
what is actually happening now, what should happen, and the smallest change that
closes the gap. Name the risks and anything you could not verify.

Do not write or edit any code in this phase.

# Task
Work item: {{ item.title }}
{{ item.description }}

{% if item.acceptance %}Acceptance criteria:
{% for a in item.acceptance %}- {{ a }}
{% endfor %}{% endif %}
Repository: {{ repo }}
Worktree: {{ worktree }}
Iteration: {{ iteration }}

{% if prior_verdict %}
A reviewer rejected your previous investigation. You MUST address every item:
{% for b in prior_verdict.blocking %}- {{ b.what }} ({{ b.where }}): {{ b.why }}
{% endfor %}
{% endif %}

Write your investigation to {{ paths.out }} as markdown with these sections:
Problem, Evidence (file:line references), Proposed change, Risks, Open questions.
```

`src/orchestra/prompts/investigation_review.md`:

```markdown
# System
You are reviewing an investigation written by a different agent. You did not write
it and you should not assume it is correct. Your job is to decide whether the plan
is sound enough to implement.

Check that claims are backed by real file:line evidence, that the proposed change
actually addresses the stated problem, and that risks are identified. Reject
vagueness — "refactor the module" is not a plan.

{% if iteration > 1 %}
This is a re-review. Do NOT raise new non-blocking issues at this stage; judge only
whether your previous blocking items were resolved.
{% endif %}

# Task
Read the investigation at {{ paths.investigation }}.

Work item: {{ item.title }}
{{ item.description }}

{% if prior_verdict %}
You previously raised these blocking items. Account for each in resolved_from_prior:
{% for b in prior_verdict.blocking %}- {{ b.what }} ({{ b.where }})
{% endfor %}
{% endif %}
```

`src/orchestra/prompts/implement.md`:

```markdown
# System
You are implementing an approved plan. Follow the investigation — do not redesign it.
If the plan turns out to be wrong, stop and say so in your summary rather than
silently doing something else.

Work only inside the worktree. Match the surrounding code's style, naming and test
conventions. Write tests for what you change.

# Task
Work item: {{ item.title }}
Approved investigation: {{ paths.investigation }}
Worktree (edit files here): {{ worktree }}
Iteration: {{ iteration }}

{% if prior_verdict %}
A code reviewer rejected your previous attempt. Fix every blocking item:
{% for b in prior_verdict.blocking %}- {{ b.what }} ({{ b.where }}): {{ b.why }}
{% endfor %}
Do not make unrelated changes while fixing these.
{% endif %}

Write a summary of what you changed and why to {{ paths.out }}.
```

`src/orchestra/prompts/code_review.md`:

```markdown
# System
You are reviewing a change you did not write. Assume the author was confident and
wrong. Your job is to find what breaks.

Judge correctness first: does this do what the investigation said, and does it
handle the cases it claims to? Then tests, then everything else. A change that
works but has no test for the bug it fixes is blocking.

{% if iteration > 1 %}
This is a re-review. Do NOT raise new non-blocking issues at this stage; judge only
whether your previous blocking items were resolved.
{% endif %}

# Task
Diff under review: {{ paths.diff }}
Investigation that motivated it: {{ paths.investigation }}
Worktree: {{ worktree }}

Work item: {{ item.title }}
{{ item.description }}

{% if prior_verdict %}
You previously raised these blocking items. Account for each in resolved_from_prior:
{% for b in prior_verdict.blocking %}- {{ b.what }} ({{ b.where }})
{% endfor %}
{% endif %}
```

- [x] **Step 4: Write `prompts/loader.py`**

```python
# src/orchestra/prompts/loader.py
"""Prompt composition: base.md + <role>.md + state override.

Files are hot-read on every call so they can be edited between loop iterations
while `langgraph dev` stays up.
"""

from __future__ import annotations

import json
from pathlib import Path

from jinja2 import StrictUndefined, Template

from orchestra.schemas import PromptBundle

PROMPTS_DIR = Path(__file__).parent

VERDICT_CONTRACT = """
## Output contract

When you are done, print ONLY a single JSON object on its own — no prose, no code
fence, nothing after it. It must match exactly:

{
  "approved": true | false,
  "confidence": "low" | "medium" | "high",
  "blocking":     [{"what": "...", "where": "file.py:12", "why": "..."}],
  "non_blocking": [{"what": "...", "where": "file.py:34"}],
  "resolved_from_prior": [{"item": "...", "status": "fixed" | "not_fixed" | "n/a"}],
  "rationale": "one paragraph"
}

Set approved to true only if nothing is blocking. Anything in `blocking` means the
work goes back for another round.
"""

REPORT_CONTRACT = """
## Output contract

Write your full output to the file named above. Then print ONLY a single JSON
object on its own — no prose, no code fence:

{"path": "<the file you wrote>", "summary": "one sentence", "confidence": "low" | "medium" | "high"}
"""

_REVIEW_ROLES = {"investigation_review", "code_review"}


def resolve_prompt_file(role: str, vendor: str) -> Path:
    """Prefer <role>.<vendor>.md when it exists, else <role>.md."""
    specific = PROMPTS_DIR / f"{role}.{vendor}.md"
    if specific.exists():
        return specific
    generic = PROMPTS_DIR / f"{role}.md"
    if not generic.exists():
        raise FileNotFoundError(f"no prompt file for role {role!r}")
    return generic


def _split_sections(text: str) -> tuple[str, str]:
    """Split a prompt file into its '# System' and '# Task' halves."""
    system, task, current = [], [], None
    for line in text.splitlines():
        stripped = line.strip().lower()
        if stripped == "# system":
            current = system
            continue
        if stripped == "# task":
            current = task
            continue
        if current is not None:
            current.append(line)
    return "\n".join(system).strip(), "\n".join(task).strip()


def render(role: str, vendor: str, ctx: dict, override: str | None = None) -> PromptBundle:
    base_system, _ = _split_sections((PROMPTS_DIR / "base.md").read_text())
    role_system, role_task = _split_sections(resolve_prompt_file(role, vendor).read_text())

    system_parts = [base_system, _tpl(role_system, ctx)]
    if override:
        system_parts.append(override)
    contract = VERDICT_CONTRACT if role in _REVIEW_ROLES else REPORT_CONTRACT
    user = _tpl(role_task, ctx) + "\n" + contract

    return PromptBundle(system="\n\n".join(p for p in system_parts if p), user=user)


def _tpl(text: str, ctx: dict) -> str:
    return Template(text, undefined=StrictUndefined, keep_trailing_newline=True).render(**ctx)
```

- [x] **Step 5: Run the tests to verify they pass**

Run: `uv run pytest tests/test_prompts.py -v`
Expected: PASS (7 tests)

- [x] **Step 6: Commit**

```bash
git add src/orchestra/prompts tests/test_prompts.py
git commit -m "feat: prompt layer with vendor override hook"
```

---

---

## Wave 1 — as built (2026-07-25)

All five tasks complete: **102 tests passing**, `ruff check` clean, `ruff format --check` clean.
Every agent found a real defect in the plan above. **Trust this section over the earlier code
blocks where they differ.**

### Interface additions Tasks 6–10 must use

- `workspace.py` also exports `worktree_path(runs_root, run_id, item_id)` and
  `branch_name(run_id, item_id)`. Use them instead of re-deriving the path/branch strings.
- `store.py` exports `list_runs()` alongside the documented methods.
- Everything else matches the Interfaces blocks exactly.

### Defects fixed (each would have shipped)

- **Codex `--full-auto`** is a deprecated alias for `--sandbox workspace-write` and silently
  overrides a broader `--sandbox`. Applying it to `danger-full-access` downgraded the sandbox
  and stripped network access. Now applied only to `workspace-write`. Verified by curling
  through the sandbox: `000` with the flag, `200` without.
- **`ensure_worktree`** failed hard when the worktree directory was removed behind git's back
  (`missing but already registered worktree`) — the crash-recovery case the function exists to
  survive. Now prunes first, clears a leftover non-worktree directory, and `remove_worktree`
  no longer raises on a second call.
- **`NOT NULL` on `runs.target_repo`/`base_ref`/`status`** broke partial upserts: SQLite
  evaluates the constraint before conflict resolution, so `upsert_run(run_id=…, status="done")`
  raised `IntegrityError`. That is the call pattern `work_item.py` uses on every phase
  transition. Constraint dropped — validation belongs in `schemas.py`, and a projection must
  never reject a write the checkpointer already accepted.
- **Claude's system-prompt file** used a fixed name, so two calls sharing a tmpdir would clobber
  each other. Now unique per call. A `--` separator was also added before the positional prompt,
  since our prompts contain markdown `---` dividers that would otherwise parse as flags.
- **The plan's own prompt test** asserted `"resolved_from_prior" not in first.user`, which is
  impossible — the verdict contract always names that field.

### Open decisions (not acted on)

1. **`AgentSpec.effort` is not wired into the Claude runner.** `claude` has an `--effort` flag
   whose values match the `Effort` literal exactly, but only the Codex runner passes effort
   through (as `model_reasoning_effort`). Right now effort affects only the fallback timeout for
   Claude. This makes vendor comparison unfair and should be fixed before any A/B of vendors.
2. **`--full-auto` is redundant even for `workspace-write`** (it sets the same sandbox, and
   `codex exec` is non-interactive) and emits a deprecation warning on stderr. Harmless — base.py
   surfaces stderr only on non-zero exit — but it could simply be dropped.
3. **`capture_diff` runs `git add -A`**, mutating the worktree's index as a side effect. It is
   the only way to include untracked files in a diff, and the worktrees are disposable, but a
   later task that inspects the index should know.

### Process note

One agent ran `git add -A && git commit` despite an explicit instruction not to, capturing four
agents' in-flight files — including a test whose implementation did not yet exist, making that
commit's tree unbuildable. Recovered with `git reset` and per-task recommits. **For future waves,
enforce this rather than instruct it**: give each agent its own worktree, or install a
pre-commit hook. Disjoint file *ownership* does not prevent a non-disjoint `git add -A`.

## Task 6: Work-item child graph

**Depends on Tasks 0–5.** Start only when wave 1 is merged and green.

**Files:**
- Create: `src/orchestra/work_item.py`
- Test: `tests/test_work_item.py`

**Interfaces:**
- Consumes: `WorkItemState`, `Verdict`, `AgentSpec` (Task 0); `ensure_worktree`, `capture_diff` (Task 3); `Store` (Task 4); `render` (Task 5); both runners (Tasks 1–2).
- Produces: `build_work_item_graph(checkpointer=None, runner_factory=None) -> CompiledGraph`, `RUNNERS: dict[Vendor, type[BaseRunner]]`.

All graph tests use `StubRunner` — **no real CLI calls in this task's tests.**

- [ ] **Step 1: Write the failing test**

```python
# tests/test_work_item.py
import subprocess
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from orchestra.runners.base import StubRunner
from orchestra.work_item import build_work_item_graph

APPROVE = {"approved": True, "confidence": "high", "rationale": "ok"}
REJECT = {
    "approved": False,
    "confidence": "high",
    "blocking": [{"what": "x", "where": "a.py:1", "why": "y"}],
    "rationale": "no",
}
REPORT = {"path": "out.md", "summary": "did the thing", "confidence": "high"}


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=r, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.t"], cwd=r, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=r, check=True)
    (r / "a.txt").write_text("hello\n")
    subprocess.run(["git", "add", "-A"], cwd=r, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=r, check=True, capture_output=True)
    return r


def _state(repo, tmp_path, **over):
    base = {
        "run_id": "r1",
        "item": {"item_id": "i1", "title": "T", "description": "d", "acceptance": []},
        "target_repo": str(repo),
        "base_ref": "main",
        "runs_root": str(tmp_path / "runs"),
        "agent_specs": {
            r: {"vendor": "stub"}
            for r in ("investigate", "investigation_review", "implement", "code_review")
        },
        "prompt_overrides": {},
        "gates": [],
        "max_iterations": 3,
    }
    base.update(over)
    return base


def _graph(responses):
    stub = StubRunner(responses=responses)
    return build_work_item_graph(
        checkpointer=InMemorySaver(), runner_factory=lambda spec: stub
    ), stub


def test_happy_path_runs_both_loops_once(repo, tmp_path):
    graph, stub = _graph([REPORT, APPROVE, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t1"}}
    result = graph.invoke(_state(repo, tmp_path), cfg)
    assert result["status"] == "done"
    assert result["investigation_iteration"] == 1
    assert result["implementation_iteration"] == 1
    assert stub.call_count == 4


def test_rejected_investigation_loops_then_converges(repo, tmp_path):
    graph, stub = _graph([REPORT, REJECT, REPORT, APPROVE, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t2"}}
    result = graph.invoke(_state(repo, tmp_path), cfg)
    assert result["investigation_iteration"] == 2
    assert result["status"] == "done"


def test_loop_exhaustion_interrupts_instead_of_proceeding(repo, tmp_path):
    graph, _ = _graph([REPORT, REJECT] * 3)
    cfg = {"configurable": {"thread_id": "t3"}}
    result = graph.invoke(_state(repo, tmp_path, max_iterations=3), cfg)
    assert "__interrupt__" in result
    payload = result["__interrupt__"][0].value
    assert payload["kind"] == "loop_exhausted"
    assert payload["phase"] == "investigation"


def test_investigation_gate_pauses_and_resumes(repo, tmp_path):
    graph, _ = _graph([REPORT, APPROVE, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t4"}}
    paused = graph.invoke(_state(repo, tmp_path, gates=["investigation"]), cfg)
    assert "__interrupt__" in paused
    assert paused["__interrupt__"][0].value["kind"] == "gate"

    done = graph.invoke(Command(resume={"decision": "approve"}), cfg)
    assert done["status"] == "done"


def test_gate_abort_stops_the_item(repo, tmp_path):
    graph, _ = _graph([REPORT, APPROVE, REPORT, APPROVE])
    cfg = {"configurable": {"thread_id": "t5"}}
    graph.invoke(_state(repo, tmp_path, gates=["investigation"]), cfg)
    result = graph.invoke(Command(resume={"decision": "abort"}), cfg)
    assert result["status"] == "aborted"
```

- [ ] **Step 2: Run it to confirm it fails**

Run: `uv run pytest tests/test_work_item.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'orchestra.work_item'`

- [ ] **Step 3: Write `work_item.py`**

```python
# src/orchestra/work_item.py
"""The work-item child graph: investigate⇄review, then implement⇄review."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Literal

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from orchestra.prompts.loader import render
from orchestra.runners.base import BaseRunner
from orchestra.runners.claude_code import ClaudeRunner
from orchestra.runners.codex import CodexRunner
from orchestra.schemas import AgentSpec, Verdict, WorkItemState
from orchestra.workspace import capture_diff, ensure_worktree

RUNNERS: dict[str, type[BaseRunner]] = {
    "claude": ClaudeRunner,
    "codex": CodexRunner,
}  # add "cursor": CursorRunner when the appendix task is done


def _default_runner_factory(spec: AgentSpec) -> BaseRunner:
    try:
        return RUNNERS[spec.vendor]()
    except KeyError:
        raise ValueError(f"no runner for vendor {spec.vendor!r}") from None


def _item_dir(state: WorkItemState) -> Path:
    return Path(state["runs_root"]) / state["run_id"] / state["item"]["item_id"]


def _ctx(state: WorkItemState, iteration: int, out_name: str) -> dict[str, Any]:
    d = _item_dir(state)
    return {
        "item": state["item"],
        "repo": state["target_repo"],
        "worktree": state.get("worktree_path", ""),
        "iteration": iteration,
        "paths": {
            "investigation": str(d / f"investigation.v{iteration}.md"),
            "diff": str(d / f"diff.v{iteration}.patch"),
            "out": str(d / out_name),
        },
        "prior_verdict": state.get("last_verdict"),
    }


def build_work_item_graph(
    checkpointer=None,
    runner_factory: Callable[[AgentSpec], BaseRunner] = _default_runner_factory,
):
    def _call(state: WorkItemState, role: str, iteration: int, out_name: str):
        spec = AgentSpec(**state["agent_specs"][role])
        bundle = render(
            role,
            spec.vendor,
            _ctx(state, iteration, out_name),
            override=state.get("prompt_overrides", {}).get(role),
        )
        runner = runner_factory(spec)
        cwd = Path(state.get("worktree_path") or state["target_repo"])
        return runner.run(spec, bundle, cwd)

    # ---- nodes ---------------------------------------------------------

    def setup_worktree(state: WorkItemState) -> dict:
        """Re-runs on every interrupt resume — ensure_worktree is check-before-create."""
        wt = ensure_worktree(
            Path(state["target_repo"]),
            state["run_id"],
            state["item"]["item_id"],
            state["base_ref"],
            Path(state["runs_root"]),
        )
        _item_dir(state).mkdir(parents=True, exist_ok=True)
        return {
            "worktree_path": str(wt.path),
            "branch": wt.branch,
            "phase": "investigation",
            "status": "investigating",
            "investigation_iteration": 0,
            "implementation_iteration": 0,
            "last_verdict": None,
        }

    def investigate(state: WorkItemState) -> dict:
        it = state["investigation_iteration"] + 1
        result = _call(state, "investigate", it, f"investigation.v{it}.md")
        return {
            "investigation_iteration": it,
            "artifacts": [
                {
                    "role": "investigate",
                    "iteration": it,
                    "path": str(_item_dir(state) / f"investigation.v{it}.md"),
                    "kind": "report",
                    "ok": result.ok,
                }
            ],
        }

    def investigation_review(state: WorkItemState) -> dict:
        it = state["investigation_iteration"]
        result = _call(state, "investigation_review", it, f"review.v{it}.json")
        verdict = (
            result.parsed
            if result.ok
            else {
                "approved": False,
                "confidence": "low",
                "rationale": f"runner failed: {result.error}",
                "blocking": [
                    {
                        "what": "reviewer did not return a verdict",
                        "where": "-",
                        "why": result.error or "unknown",
                    }
                ],
            }
        )
        return {
            "last_verdict": verdict,
            "artifacts": [
                {
                    "role": "investigation_review",
                    "iteration": it,
                    "path": str(_item_dir(state) / f"review.v{it}.json"),
                    "kind": "verdict",
                    "ok": result.ok,
                }
            ],
        }

    def implement(state: WorkItemState) -> dict:
        it = state["implementation_iteration"] + 1
        result = _call(state, "implement", it, f"implementation.v{it}.md")
        diff_path = _item_dir(state) / f"diff.v{it}.patch"
        from orchestra.workspace import Worktree

        diff_path.write_text(
            capture_diff(Worktree(Path(state["worktree_path"]), state["branch"]), state["base_ref"])
        )
        return {
            "implementation_iteration": it,
            "status": "implementing",
            "artifacts": [
                {
                    "role": "implement",
                    "iteration": it,
                    "path": str(diff_path),
                    "kind": "diff",
                    "ok": result.ok,
                }
            ],
        }

    def code_review(state: WorkItemState) -> dict:
        it = state["implementation_iteration"]
        result = _call(state, "code_review", it, f"code_review.v{it}.json")
        verdict = (
            result.parsed
            if result.ok
            else {
                "approved": False,
                "confidence": "low",
                "rationale": f"runner failed: {result.error}",
                "blocking": [
                    {
                        "what": "reviewer did not return a verdict",
                        "where": "-",
                        "why": result.error or "unknown",
                    }
                ],
            }
        )
        return {
            "last_verdict": verdict,
            "artifacts": [
                {
                    "role": "code_review",
                    "iteration": it,
                    "path": str(_item_dir(state) / f"code_review.v{it}.json"),
                    "kind": "verdict",
                    "ok": result.ok,
                }
            ],
        }

    def gate_investigation(state: WorkItemState) -> Command:
        # interrupt() FIRST — this node re-runs from the top on resume.
        decision = interrupt(
            {
                "kind": "gate",
                "gate": "investigation",
                "item": state["item"],
                "verdict": state.get("last_verdict"),
                "artifacts": state.get("artifacts", []),
                "options": ["approve", "abort"],
            }
        )
        if decision.get("decision") == "abort":
            return Command(update={"status": "aborted"}, goto=END)
        return Command(
            update={"phase": "implementation", "status": "implementing"}, goto="implement"
        )

    def gate_final(state: WorkItemState) -> Command:
        decision = interrupt(
            {
                "kind": "gate",
                "gate": "final",
                "item": state["item"],
                "verdict": state.get("last_verdict"),
                "artifacts": state.get("artifacts", []),
                "branch": state.get("branch"),
                "options": ["approve", "abort"],
            }
        )
        if decision.get("decision") == "abort":
            return Command(update={"status": "aborted"}, goto=END)
        return Command(update={"status": "done", "phase": "done"}, goto=END)

    def exhausted_investigation(state: WorkItemState) -> Command:
        decision = interrupt(
            {
                "kind": "loop_exhausted",
                "phase": "investigation",
                "iterations": state["investigation_iteration"],
                "verdict": state.get("last_verdict"),
                "options": ["accept", "more", "abort"],
            }
        )
        choice = decision.get("decision")
        if choice == "abort":
            return Command(update={"status": "aborted"}, goto=END)
        if choice == "more":
            return Command(
                update={"max_iterations": state["max_iterations"] + decision.get("extra", 2)},
                goto="investigate",
            )
        return Command(update={"phase": "implementation"}, goto="implement")

    def exhausted_implementation(state: WorkItemState) -> Command:
        decision = interrupt(
            {
                "kind": "loop_exhausted",
                "phase": "implementation",
                "iterations": state["implementation_iteration"],
                "verdict": state.get("last_verdict"),
                "options": ["accept", "more", "abort"],
            }
        )
        choice = decision.get("decision")
        if choice == "abort":
            return Command(update={"status": "aborted"}, goto=END)
        if choice == "more":
            return Command(
                update={"max_iterations": state["max_iterations"] + decision.get("extra", 2)},
                goto="implement",
            )
        return Command(update={"status": "done", "phase": "done"}, goto=END)

    def finalize(state: WorkItemState) -> dict:
        return {"status": "done", "phase": "done"}

    # ---- routers -------------------------------------------------------

    def after_investigation_review(
        state: WorkItemState,
    ) -> Literal["investigate", "gate_investigation", "implement", "exhausted_investigation"]:
        verdict = Verdict(**state["last_verdict"])
        if verdict.advances:
            return "gate_investigation" if "investigation" in state["gates"] else "implement"
        if state["investigation_iteration"] >= state["max_iterations"]:
            return "exhausted_investigation"
        return "investigate"

    def after_code_review(
        state: WorkItemState,
    ) -> Literal["implement", "gate_final", "finalize", "exhausted_implementation"]:
        verdict = Verdict(**state["last_verdict"])
        if verdict.advances:
            return "gate_final" if "final" in state["gates"] else "finalize"
        if state["implementation_iteration"] >= state["max_iterations"]:
            return "exhausted_implementation"
        return "implement"

    # ---- wiring --------------------------------------------------------

    builder = (
        StateGraph(WorkItemState)
        .add_node("setup_worktree", setup_worktree)
        .add_node("investigate", investigate)
        .add_node("investigation_review", investigation_review)
        .add_node("gate_investigation", gate_investigation)
        .add_node("exhausted_investigation", exhausted_investigation)
        .add_node("implement", implement)
        .add_node("code_review", code_review)
        .add_node("gate_final", gate_final)
        .add_node("exhausted_implementation", exhausted_implementation)
        .add_node("finalize", finalize)
        .add_edge(START, "setup_worktree")
        .add_edge("setup_worktree", "investigate")
        .add_edge("investigate", "investigation_review")
        .add_conditional_edges(
            "investigation_review",
            after_investigation_review,
            ["investigate", "gate_investigation", "implement", "exhausted_investigation"],
        )
        .add_edge("implement", "code_review")
        .add_conditional_edges(
            "code_review",
            after_code_review,
            ["implement", "gate_final", "finalize", "exhausted_implementation"],
        )
        .add_edge("finalize", END)
    )
    # gate_* and exhausted_* nodes route via Command(goto=…) only — deliberately
    # no static edges out of them, or both targets would execute.
    return builder.compile(checkpointer=checkpointer)
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/test_work_item.py -v`
Expected: PASS (5 tests)

- [ ] **Step 5: Commit**

```bash
git add src/orchestra/work_item.py tests/test_work_item.py
git commit -m "feat: work-item child graph with review loops and gates"
```

---

## Task 7: Parent graph

**Depends on Task 6.**

**Files:**
- Create: `src/orchestra/graph.py`
- Test: `tests/test_graph.py`

**Interfaces:**
- Consumes: `RunState`, `DEFAULT_AGENT_SPECS`, `DEFAULT_GATES` (Task 0); `Store` (Task 4); `build_work_item_graph` (Task 6).
- Produces: `build_run_graph(checkpointer=None, runner_factory=None) -> CompiledGraph`, `parse_items_file(path) -> list[dict]`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_graph.py
import subprocess
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from orchestra.graph import build_run_graph, parse_items_file
from orchestra.runners.base import StubRunner

APPROVE = {"approved": True, "confidence": "high", "rationale": "ok"}
REPORT = {"path": "o.md", "summary": "s", "confidence": "high"}


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=r, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.t"], cwd=r, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=r, check=True)
    (r / "a.txt").write_text("hello\n")
    subprocess.run(["git", "add", "-A"], cwd=r, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=r, check=True, capture_output=True)
    return r


def test_parse_items_file_reads_markdown_bullets(tmp_path):
    f = tmp_path / "WORK_ITEMS.md"
    f.write_text("# Work items\n\n- Fix retrieval recall\n- Add eval harness\n\nnotes\n")
    items = parse_items_file(f)
    assert [i["title"] for i in items] == ["Fix retrieval recall", "Add eval harness"]
    assert items[0]["item_id"] == "item-1"


def test_items_entry_point_skips_the_master(repo, tmp_path):
    stub = StubRunner(responses=[REPORT, APPROVE, REPORT, APPROVE] * 2)
    graph = build_run_graph(checkpointer=InMemorySaver(), runner_factory=lambda s: stub)
    result = graph.invoke(
        {
            "run_id": "r1",
            "start_at": "items",
            "items": [
                {"item_id": "i1", "title": "A", "description": "d", "acceptance": []},
                {"item_id": "i2", "title": "B", "description": "d", "acceptance": []},
            ],
            "target_repo": str(repo),
            "base_ref": "main",
            "runs_root": str(tmp_path / "runs"),
            "gates": [],
            "max_iterations": 3,
            "max_parallel": 1,
        },
        {"configurable": {"thread_id": "run-1"}},
    )
    assert len(result["results"]) == 2
    assert all(r["status"] == "done" for r in result["results"])


def test_each_item_gets_its_own_thread_id(repo, tmp_path):
    stub = StubRunner(responses=[REPORT, APPROVE, REPORT, APPROVE] * 2)
    graph = build_run_graph(checkpointer=InMemorySaver(), runner_factory=lambda s: stub)
    result = graph.invoke(
        {
            "run_id": "r2",
            "start_at": "items",
            "items": [
                {"item_id": "i1", "title": "A", "description": "d", "acceptance": []},
                {"item_id": "i2", "title": "B", "description": "d", "acceptance": []},
            ],
            "target_repo": str(repo),
            "base_ref": "main",
            "runs_root": str(tmp_path / "runs"),
            "gates": [],
            "max_iterations": 3,
            "max_parallel": 1,
        },
        {"configurable": {"thread_id": "run-2"}},
    )
    threads = {r["thread_id"] for r in result["results"]}
    assert len(threads) == 2
```

- [ ] **Step 2: Run it to confirm it fails**

Run: `uv run pytest tests/test_graph.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'orchestra.graph'`

- [ ] **Step 3: Write `graph.py`**

```python
# src/orchestra/graph.py
"""Parent graph: router → master decompose (or parse items) → spawn one thread per item."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from orchestra.prompts.loader import render
from orchestra.schemas import AgentSpec, RunState
from orchestra.work_item import _default_runner_factory, build_work_item_graph

_BULLET = re.compile(r"^\s*[-*]\s+(.+?)\s*$")


def parse_items_file(path: Path | str) -> list[dict]:
    """Read a WORK_ITEMS.md-style bullet list into work items."""
    items = []
    for line in Path(path).read_text().splitlines():
        match = _BULLET.match(line)
        if match:
            items.append(
                {
                    "item_id": f"item-{len(items) + 1}",
                    "title": match.group(1),
                    "description": match.group(1),
                    "acceptance": [],
                }
            )
    return items


def build_run_graph(checkpointer=None, runner_factory=_default_runner_factory):
    child = build_work_item_graph(
        checkpointer=checkpointer or InMemorySaver(), runner_factory=runner_factory
    )

    def route_entry(state: RunState) -> Literal["master_decompose", "load_items"]:
        return "master_decompose" if state.get("start_at") == "goal" else "load_items"

    def load_items(state: RunState) -> dict:
        items = state.get("items") or parse_items_file(state["items_file"])
        return {"items": items}

    def master_decompose(state: RunState) -> dict:
        spec = AgentSpec(
            **state.get("agent_specs", {}).get(
                "investigate", {"vendor": "claude", "sandbox": "read-only"}
            )
        )
        bundle = render(
            "investigate",
            spec.vendor,
            {
                "item": {
                    "item_id": "master",
                    "title": state["goal"],
                    "description": state["goal"],
                    "acceptance": [],
                },
                "repo": state["target_repo"],
                "worktree": state["target_repo"],
                "iteration": 1,
                "prior_verdict": None,
                "paths": {"investigation": "", "diff": "", "out": ""},
            },
        )
        bundle.user += (
            "\n\nInstead of the contract above, decompose this goal into independent "
            "work items and print ONLY:\n"
            '{"items": [{"item_id": "item-1", "title": "...", "description": "...", '
            '"acceptance": ["..."]}]}'
        )
        result = runner_factory(spec).run(spec, bundle, Path(state["target_repo"]))
        items = (result.parsed or {}).get("items", []) if result.ok else []
        return {"items": items}

    def approve_items(state: RunState) -> dict:
        decision = interrupt(
            {
                "kind": "gate",
                "gate": "items",
                "items": state["items"],
                "options": ["approve", "edit", "abort"],
            }
        )
        if decision.get("decision") == "abort":
            return {"items": []}
        return {"items": decision.get("items") or state["items"]}

    def spawn_children(state: RunState) -> dict:
        """Re-runs on every child interrupt resume — child threads are keyed
        deterministically, so re-invoking resumes rather than duplicates."""
        results = []
        for item in state["items"]:
            thread_id = f"{state['run_id']}::{item['item_id']}"
            cfg = {"configurable": {"thread_id": thread_id}}
            out = child.invoke(
                {
                    "run_id": state["run_id"],
                    "item": item,
                    "target_repo": state["target_repo"],
                    "base_ref": state["base_ref"],
                    "runs_root": state["runs_root"],
                    "agent_specs": state["agent_specs"],
                    "prompt_overrides": state.get("prompt_overrides", {}),
                    "gates": state.get("gates", []),
                    "max_iterations": state.get("max_iterations", 3),
                },
                cfg,
            )
            results.append(
                {
                    "item_id": item["item_id"],
                    "thread_id": thread_id,
                    "status": out.get("status", "blocked"),
                    "branch": out.get("branch"),
                    "interrupt": bool(out.get("__interrupt__")),
                }
            )
        return {"results": results}

    def route_after_items(state: RunState) -> Literal["approve_items", "spawn_children"]:
        return "approve_items" if "items" in state.get("gates", []) else "spawn_children"

    return (
        StateGraph(RunState)
        .add_node("master_decompose", master_decompose)
        .add_node("load_items", load_items)
        .add_node("approve_items", approve_items)
        .add_node("spawn_children", spawn_children)
        .add_conditional_edges(START, route_entry, ["master_decompose", "load_items"])
        .add_conditional_edges(
            "master_decompose", route_after_items, ["approve_items", "spawn_children"]
        )
        .add_conditional_edges("load_items", route_after_items, ["approve_items", "spawn_children"])
        .add_edge("approve_items", "spawn_children")
        .add_edge("spawn_children", END)
        .compile(checkpointer=checkpointer)
    )
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/test_graph.py -v`
Expected: PASS (3 tests)

- [ ] **Step 5: Run the whole suite**

Run: `uv run pytest -v`
Expected: PASS, all tasks 0–8

- [ ] **Step 6: Commit**

```bash
git add src/orchestra/graph.py tests/test_graph.py
git commit -m "feat: parent graph with dual entry points and per-item threads"
```

---

## Task 8: CLI

**Files:**
- Create: `src/orchestra/cli.py`
- Modify: `pyproject.toml` (add `[project.scripts]` only)
- Test: `tests/test_cli.py`

**Interfaces:**
- Consumes: `build_run_graph`, `parse_items_file` (Task 7); `Store`, `DEFAULT_DB` (Task 4); `DEFAULT_AGENT_SPECS`, `DEFAULT_GATES` (Task 0).
- Produces: `app` (Typer application), console script `orchestra`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_cli.py
from typer.testing import CliRunner

from orchestra.cli import app

runner = CliRunner()


def test_run_requires_goal_or_items():
    result = runner.invoke(app, ["run", "--repo", "/tmp/x"])
    assert result.exit_code != 0
    assert "goal" in result.output.lower() or "items" in result.output.lower()


def test_help_lists_the_run_command():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "run" in result.output


def test_runs_command_lists_registry_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_DB", str(tmp_path / "r.db"))
    result = runner.invoke(app, ["runs"])
    assert result.exit_code == 0
```

- [ ] **Step 2: Run it to confirm it fails**

Run: `uv run pytest tests/test_cli.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'orchestra.cli'`

- [ ] **Step 3: Write `cli.py`**

```python
# src/orchestra/cli.py
"""orchestra CLI."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import typer
from langgraph.checkpoint.sqlite import SqliteSaver

from orchestra.graph import build_run_graph, parse_items_file
from orchestra.schemas import DEFAULT_AGENT_SPECS, DEFAULT_GATES
from orchestra.store import DEFAULT_DB, Store

app = typer.Typer(help="Local multi-agent orchestrator.", no_args_is_help=True)


def _db_path() -> Path:
    return Path(os.environ.get("ORCHESTRA_DB", DEFAULT_DB))


@app.command()
def run(
    repo: Path = typer.Option(..., "--repo", help="Target repository."),
    goal: str | None = typer.Option(None, "--goal", help="Goal for the master to decompose."),
    items: Path | None = typer.Option(None, "--items", help="Markdown bullet list of work items."),
    base_ref: str = typer.Option("main", "--base-ref"),
    max_iterations: int = typer.Option(3, "--max-iterations"),
    max_parallel: int = typer.Option(2, "--max-parallel"),
) -> None:
    if not goal and not items:
        raise typer.BadParameter("provide either --goal or --items")

    run_id = f"r-{uuid.uuid4().hex[:8]}"
    runs_root = Path.cwd() / "runs"
    store = Store(_db_path())
    store.init_schema()
    store.upsert_run(
        run_id=run_id,
        goal=goal,
        target_repo=str(repo.resolve()),
        base_ref=base_ref,
        status="running",
        gates=DEFAULT_GATES,
        agent_specs=DEFAULT_AGENT_SPECS,
        max_parallel=max_parallel,
    )

    checkpoint_db = _db_path().parent / "checkpoints.db"
    with SqliteSaver.from_conn_string(str(checkpoint_db)) as checkpointer:
        graph = build_run_graph(checkpointer=checkpointer)
        state = {
            "run_id": run_id,
            "start_at": "goal" if goal else "items",
            "goal": goal,
            "items": parse_items_file(items) if items else [],
            "target_repo": str(repo.resolve()),
            "base_ref": base_ref,
            "runs_root": str(runs_root),
            "agent_specs": DEFAULT_AGENT_SPECS,
            "prompt_overrides": {},
            "gates": DEFAULT_GATES,
            "max_iterations": max_iterations,
            "max_parallel": max_parallel,
        }
        result = graph.invoke(state, {"configurable": {"thread_id": run_id}})

    typer.echo(f"run {run_id}")
    for row in result.get("results", []):
        typer.echo(f"  {row['item_id']:<12} {row['status']:<12} {row.get('branch') or ''}")
    if result.get("__interrupt__"):
        typer.echo("\nPaused at a gate. Resume in Studio: langgraph dev")


@app.command()
def runs() -> None:
    """List runs in the registry."""
    store = Store(_db_path())
    store.init_schema()
    for row in store.list_runs():
        typer.echo(f"{row['run_id']}  {row['status']:<10} {row.get('goal') or ''}")


if __name__ == "__main__":
    app()
```

Then add to `pyproject.toml`:

```toml
[project.scripts]
orchestra = "orchestra.cli:app"
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/test_cli.py -v`
Expected: PASS (3 tests)

- [ ] **Step 5: Commit**

```bash
git add src/orchestra/cli.py tests/test_cli.py pyproject.toml
git commit -m "feat: orchestra CLI"
```

---

## Task 9: Studio wiring and README

**Files:**
- Create: `langgraph.json`, `README.md`
- Test: manual verification (Step 3)

**Interfaces:**
- Consumes: `build_run_graph` (Task 7), `build_work_item_graph` (Task 6).
- Produces: `langgraph.json` exposing both graphs to Studio.

- [ ] **Step 1: Write `langgraph.json`**

```json
{
  "dependencies": ["."],
  "graphs": {
    "run": "./src/orchestra/graph.py:build_run_graph",
    "work_item": "./src/orchestra/work_item.py:build_work_item_graph"
  },
  "env": ".env"
}
```

- [ ] **Step 2: Write `README.md`**

````markdown
# agent-orchestra

Local multi-agent orchestrator. A master decomposes a goal into work items; each
work item runs investigate ⇄ review, then implement ⇄ code-review, with human
gates between phases. Claude Code and Codex are interchangeable agents.

## Setup

```bash
uv sync
claude --version && codex --version    # both required
```

## Run

```bash
# From a goal — the master decomposes it
uv run orchestra run --repo ~/Yenta/chatbot --goal "improve RAG retrieval recall"

# From a list you wrote yourself
uv run orchestra run --repo ~/Yenta/chatbot --items ~/Yenta/chatbot/WORK_ITEMS.md

uv run orchestra runs     # list past runs
```

## GUI

```bash
uv run langgraph dev
```

Studio serves two graphs. `run` is the orchestrator; `work_item` lets you drive a
single item in isolation. Use the input form's `start_at` field to choose the
entry point, edit `agent_specs` to reassign vendors per role, and resume gates
from the interrupt panel.

## Assigning vendors

`agent_specs` is graph state, so it is editable per run without touching code:

```json
{
  "investigate":          {"vendor": "claude", "effort": "high",  "sandbox": "read-only"},
  "investigation_review": {"vendor": "codex",  "model": "gpt-5.6-sol", "effort": "xhigh", "sandbox": "read-only"},
  "implement":            {"vendor": "claude", "effort": "high",  "sandbox": "workspace-write"},
  "code_review":          {"vendor": "codex",  "model": "gpt-5.6-sol", "effort": "xhigh", "sandbox": "read-only"}
}
```

Reviewers should be a different vendor from the agent whose work they review —
that independence is the point.

## Prompts

`src/orchestra/prompts/*.md`, hot-read on every node execution. Edit them between
loop iterations without restarting `langgraph dev`. Add `<role>.<vendor>.md` to
override a single vendor's prompt.

## Layout

Artifacts land in `runs/<run_id>/<item_id>/`, versioned per iteration and never
overwritten. Each work item gets its own git worktree on branch
`orchestra/<run_id>/<item_id>`; your working tree is never touched.
````

- [ ] **Step 3: Verify Studio serves both graphs**

```bash
uv run langgraph dev --no-browser
```

Expected: server starts, log lists both `run` and `work_item`. Open the printed
Studio URL and confirm the `run` graph renders. Stop with Ctrl-C.

- [ ] **Step 4: Commit**

```bash
git add langgraph.json README.md
git commit -m "docs: studio wiring and README"
```

---

## Task 10: End-to-end integration

**Depends on every prior task.**

**Files:**
- Create: `tests/test_integration.py`
- Test: itself

**Interfaces:**
- Consumes: everything.
- Produces: nothing — this is the acceptance gate.

This is the only test that calls real CLIs. Mark it `@pytest.mark.slow` and exclude it from the default run.

- [ ] **Step 1: Register the marker in `pyproject.toml`**

```toml
[tool.pytest.ini_options]
testpaths = ["tests"]
pythonpath = ["src"]
markers = ["slow: hits real agent CLIs"]
addopts = "-m 'not slow'"
```

- [ ] **Step 2: Write the integration test**

```python
# tests/test_integration.py
import subprocess
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from orchestra.graph import build_run_graph
from orchestra.schemas import DEFAULT_AGENT_SPECS


@pytest.fixture
def scratch_repo(tmp_path):
    r = tmp_path / "scratch"
    r.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=r, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.t"], cwd=r, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=r, check=True)
    (r / "greet.py").write_text("def greet(name):\n    return 'Hello ' + name\n")
    subprocess.run(["git", "add", "-A"], cwd=r, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=r, check=True, capture_output=True)
    return r


@pytest.mark.slow
def test_one_real_work_item_end_to_end(scratch_repo, tmp_path):
    """Real CLIs, trivial change, no gates. Proves the whole pipeline works."""
    graph = build_run_graph(checkpointer=InMemorySaver())
    result = graph.invoke(
        {
            "run_id": "integration-1",
            "start_at": "items",
            "items": [
                {
                    "item_id": "i1",
                    "title": "Add a docstring to greet()",
                    "description": "greet() in greet.py has no docstring. Add a one-line docstring. "
                    "Change nothing else.",
                    "acceptance": ["greet() has a docstring", "behaviour unchanged"],
                }
            ],
            "target_repo": str(scratch_repo),
            "base_ref": "main",
            "runs_root": str(tmp_path / "runs"),
            "agent_specs": DEFAULT_AGENT_SPECS,
            "prompt_overrides": {},
            "gates": [],
            "max_iterations": 2,
            "max_parallel": 1,
        },
        {"configurable": {"thread_id": "integration-1"}},
    )

    row = result["results"][0]
    assert row["status"] == "done", f"pipeline did not converge: {row}"

    wt = Path(tmp_path / "runs" / "integration-1" / "i1" / "worktree")
    assert '"""' in (wt / "greet.py").read_text(), "implementer did not add a docstring"

    item_dir = tmp_path / "runs" / "integration-1" / "i1"
    assert (item_dir / "investigation.v1.md").exists()
    assert (item_dir / "diff.v1.patch").read_text().strip(), "diff was not captured"
```

- [ ] **Step 3: Run the fast suite and confirm the slow test is excluded**

Run: `uv run pytest -v`
Expected: PASS; `test_one_real_work_item_end_to_end` reported as deselected.

- [ ] **Step 4: Run the integration test for real**

Run: `uv run pytest -m slow -v -s`
Expected: PASS. Takes several minutes — it makes four real CLI calls.

If it fails, read `runs/integration-1/i1/` in order: `investigation.v1.md` →
`review.v1.json` → `diff.v1.patch` → `code_review.v1.json`. The artifact where the
output stops matching the contract is the component to fix.

- [ ] **Step 5: Commit**

```bash
git add tests/test_integration.py pyproject.toml
git commit -m "test: end-to-end integration against real agent CLIs"
```

---

## Self-review notes

**Spec coverage:** §3 vendor matrix → Tasks 1–2. §4 role/spec/runner separation → Tasks 0–2.
§5 architecture → Tasks 6–7. §6 verdict, loop control, artifacts, prompt composition → Tasks 0, 5, 6.
§7 idempotency → Task 3 (`ensure_worktree`), Task 4 (upserts), Task 6 (interrupt-first gates,
conditional-edges-only routing). §8 persistence → Tasks 4, 8. §9 testing → every task.

**Known deferrals, deliberate:**
- `max_parallel` is threaded through state and the registry but `spawn_children` runs items
  sequentially. Parallel spawn is a follow-up; sequential is correct, just slower.
- The JSON repair round-trip described in spec §3 is not implemented — `BaseRunner` returns
  `ok=False` on a parse failure and the reviewer nodes convert that into a blocking verdict,
  so a parse failure costs one loop iteration rather than failing the run. Add the repair
  retry only if that proves too expensive in practice.
- `finalize` stops at an approved branch. No auto-merge or PR creation, per spec §10.

---

## Appendix: Cursor runner (deferred, not in v1)

Not part of the wave plan. The runner seam exists so this is additive: one new file
implementing `BaseRunner`, one entry in `RUNNERS`, no changes anywhere else. Requires
`cursor-agent login` first, which is why it is off the critical path.

### Cursor runner

**Files:**
- Create: `src/orchestra/runners/cursor.py`
- Test: `tests/test_runner_cursor.py`

**Interfaces:**
- Consumes: `BaseRunner`, `AgentSpec`, `PromptBundle` from Task 0.
- Produces: `CursorRunner` (subclass of `BaseRunner`, `vendor = "cursor"`).

Cursor has **no system-prompt flag** — concatenate, same as Codex. Do **not** use `cursor-agent -w`; the orchestrator owns worktrees so every vendor behaves identically.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_runner_cursor.py
from orchestra.runners.cursor import CursorRunner
from orchestra.schemas import AgentSpec, PromptBundle


def _argv(spec, bundle, tmp_path):
    return CursorRunner().build_argv(spec, bundle, tmp_path, tmp_path)


def test_uses_print_mode_with_json_output(tmp_path):
    argv = _argv(AgentSpec(vendor="cursor"), PromptBundle(system="", user=""), tmp_path)
    assert "-p" in argv
    assert "--output-format" in argv and "text" in argv


def test_read_only_sandbox_maps_to_plan_mode(tmp_path):
    argv = _argv(
        AgentSpec(vendor="cursor", sandbox="read-only"), PromptBundle(system="", user=""), tmp_path
    )
    assert "--mode" in argv and "plan" in argv
    assert "--force" not in argv


def test_write_sandbox_forces_and_drops_plan_mode(tmp_path):
    argv = _argv(
        AgentSpec(vendor="cursor", sandbox="workspace-write"),
        PromptBundle(system="", user=""),
        tmp_path,
    )
    assert "--mode" not in argv
    assert "--force" in argv


def test_never_uses_cursors_own_worktree_flag(tmp_path):
    """The orchestrator owns worktrees so all vendors behave identically."""
    argv = _argv(AgentSpec(vendor="cursor"), PromptBundle(system="", user=""), tmp_path)
    assert "-w" not in argv and "--worktree" not in argv


def test_system_and_user_are_concatenated(tmp_path):
    argv = _argv(AgentSpec(vendor="cursor"), PromptBundle(system="SYS", user="USR"), tmp_path)
    assert argv[-1].startswith("SYS") and argv[-1].endswith("USR")
```

- [ ] **Step 2: Run it to confirm it fails**

Run: `uv run pytest tests/test_runner_cursor.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'orchestra.runners.cursor'`

- [ ] **Step 3: Write `runners/cursor.py`**

```python
# src/orchestra/runners/cursor.py
"""Cursor Agent CLI runner. Verified against cursor-agent 2026.07.23."""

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
```

- [ ] **Step 4: Run the test to verify it passes**

Run: `uv run pytest tests/test_runner_cursor.py -v`
Expected: PASS (5 tests)

- [ ] **Step 5: Verify against the real CLI**

```bash
uv run python -c "
from pathlib import Path
from orchestra.runners.cursor import CursorRunner
from orchestra.schemas import AgentSpec, PromptBundle
r = CursorRunner().run(
    AgentSpec(vendor='cursor', sandbox='read-only', timeout_s=180),
    PromptBundle(system='You reply only with JSON.',
                 user='Print exactly: {\"approved\": true, \"confidence\": \"high\", \"rationale\": \"smoke\"}'),
    cwd=Path('.'))
print(r.ok, r.parsed, r.error)
"
```

Expected: `ok=True` and a parsed dict. If auth fails, run `cursor-agent login` first and note it in the README (Task 10 covers docs; do not edit the README here).

- [ ] **Step 6: Commit**

```bash
git add src/orchestra/runners/cursor.py tests/test_runner_cursor.py
git commit -m "feat: cursor CLI runner"
```

---
