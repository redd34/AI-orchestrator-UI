# agent-orchestra — Design

**Date:** 2026-07-25
**Status:** Approved, pre-implementation
**Location:** `/Users/saurav/dev/agent-orchestra`

---

## 1. Purpose

A local multi-agent orchestrator for software work items. A master decomposes a goal
into work items; each work item runs an **investigate ⇄ investigation-review** loop until
approved, then an **implement ⇄ code-review** loop until approved, with human gates
between phases.

The distinguishing constraint: **agents are heterogeneous CLI processes** — Claude Code,
OpenAI Codex, and Cursor are peers. Any role can be filled by any vendor, decided per run.

Non-goal for v1: the work-item queue UI (Project B). Its data model is designed here;
its UI is deferred until the graph has run real work.

---

## 2. Key decisions

| Decision | Choice | Rationale |
|---|---|---|
| Framework | LangGraph (Python 3.12+) | Deterministic loops + precise interrupt points. Deep Agents ships no UI, so it buys nothing here. |
| Home | Standalone repo, `--repo <target>` | Personal tool operating on many repos; must not live inside a product repo. |
| GUI | LangGraph Studio via `langgraph dev` | Free graph view, state editing, interrupt/resume, checkpoint forking. |
| Execution model | One thread per work item | Independently resumable/forkable/killable; gates never collide; the data model a queue UI wants. |
| Entry points | Both — `goal` or `items` | Router node reads `start_at`; doubles as the Studio node-picker. |
| Prompts | Files on disk, vendor-neutral | Tuned constantly; must not require code edits. |
| Isolation | One git worktree per work item | Orchestrator-owned so all vendors behave identically; user's working tree never touched. |
| Gates | Configurable, default `["investigation", "final"]` | Catches the expensive failure (correctly implementing the wrong thing) without babysitting. |

---

## 3. Vendor capability matrix

Verified 2026-07-25 against `codex-cli 0.145.0`, `cursor-agent 2026.07.23`, local `claude`.

| | headless | structured out | read-only mode | native system prompt | resumable |
|---|---|---|---|---|---|
| `claude -p` | ✅ | `--output-format json` | permission modes | ✅ `--system-prompt[-file]`, `--append-system-prompt[-file]` | `--resume` |
| `codex exec` | ✅ | `--json` | `--sandbox read-only` | ❌ positional `[PROMPT]` / stdin only | `resume --last` |
| `cursor-agent -p` | ✅ | `--output-format json` | `--mode plan` / `ask` | ❌ positional only | `--resume <chatId>` |

**Two consequences that shape the design:**

1. **Only Claude has a system-prompt channel.** The runner layer reconciles this: `render()`
   returns `{system, user}`; the Claude runner maps `system` to `--system-prompt-file`, the
   Codex and Cursor runners concatenate `system + "\n\n---\n\n" + user` into the positional
   prompt. One authored prompt, three transports.

2. **`--output-format json` wraps the *transcript*, not your schema.** None of these CLIs
   offer API-style structured output. The output contract is appended programmatically from
   the schema ("write your report to `{out_path}`, then print ONLY a JSON object matching
   this shape"), parsed from stdout, with **one repair round-trip** on parse failure.

`codex exec` gotchas (from the codex skill, carried into `runners/codex.py`):
- Always pass `--skip-git-repo-check`.
- Always append `</dev/null` — codex reads stdin even when the prompt is positional, and
  blocks forever if stdin is neither a TTY nor closed. Symptom: zero bytes, zero CPU, hangs.
- Append `2>/dev/null` to suppress reasoning tokens on stderr.
- Timeouts scale with effort: low 150s, medium 300s, high 600s, xhigh 1200s, max/ultra 1800s.

---

## 4. Three concepts, deliberately separate

**Role** — `investigate`, `investigation_review`, `implement`, `code_review`. A prompt plus
an output contract. Knows nothing about vendors.

**AgentSpec** — which vendor/model/effort/sandbox fulfils a role *right now*. Lives in graph
state, so it is editable per run in Studio without touching code.

```python
{
    "code_review": {
        "vendor": "codex",
        "model": "gpt-5.6-sol",
        "effort": "xhigh",
        "sandbox": "read-only",
    }
}
```

**Runner** — turns an AgentSpec + prompt + cwd into a subprocess and parses the result.
One module per vendor, one interface.

This seam is the point of the project: recasting `code_review` from Claude to Codex is a
state edit, not a refactor.

---

## 5. Architecture

```
CLI  /  LangGraph Studio
            │
            ▼
      [router]  ── start_at ∈ {goal, items}
            │
   ┌────────┴────────┐
   ▼                 ▼
[master.decompose] [parse_items]
   │  ⏸ gate: items  │
   └────────┬────────┘
            ▼
      [spawn_children]  ── one thread per work item, bounded by max_parallel
            │
            ▼   ┌──────────── WORK ITEM CHILD GRAPH ────────────┐
                │ [setup_worktree]   (idempotent, see §7)       │
                │        │                                      │
                │  ┌─► [investigate] ─► [investigation_review] ─┤
                │  └──── rejected ∧ iter < max ◄────────────────┤
                │        │ approved                             │
                │  [gate: investigation] ⏸                      │
                │        │                                      │
                │  ┌─► [implement] ─► [code_review] ────────────┤
                │  └──── rejected ∧ iter < max ◄────────────────┤
                │        │ approved                             │
                │  [gate: final] ⏸                              │
                │        │                                      │
                │  [finalize]                                   │
                └───────────────────────────────────────────────┘
```

### Repo layout

```
agent-orchestra/
  pyproject.toml
  langgraph.json                 # declares both graphs for Studio
  src/orchestra/
    schemas.py                   # all types — the shared contract
    graph.py                     # parent: router, master, spawn
    work_item.py                 # child graph: the two loops
    cli.py
    workspace.py                 # git worktree lifecycle
    store.py                     # run registry (SQLite)
    runners/
      base.py                    # AgentSpec, RunnerResult, subprocess harness
      codex.py  cursor.py  claude_code.py
    prompts/
      base.md
      investigate.md  investigation_review.md
      implement.md    code_review.md
      loader.py                  # Jinja render + vendor-override resolution
  runs/                          # artifacts, gitignored
  tests/
```

---

## 6. Contracts

### Verdict — the same schema for both reviewers

```python
{
    "approved": bool,
    "confidence": "low" | "medium" | "high",
    "blocking": [{"what": str, "where": "file:line", "why": str}],
    "non_blocking": [{"what": str, "where": str}],
    "resolved_from_prior": [{"item": str, "status": "fixed" | "not_fixed" | "n/a"}],
    "rationale": str,
}
```

Advance when `approved and not blocking`. Everything else loops.

**`resolved_from_prior` is load-bearing.** The classic failure of a review loop is a reviewer
finding a *fresh* set of nitpicks each round, so it never converges — every iteration looks
like progress and isn't. Forcing the reviewer to account for every prior blocking item, and
instructing it not to open new non-blocking issues after round one, is what makes the loop
terminate for the right reason.

### Loop control

`max_iterations` per loop, default 3. On exhaustion the graph neither silently gives up nor
silently proceeds — it `interrupt()`s with the full iteration history and offers: accept
as-is, grant N more rounds, re-scope the item, or abort. Non-convergence is information.

### Artifacts on disk, paths in state

Three vendors cannot share memory and each has its own context window. Each node writes a
file; state carries the **path**.

```
runs/<run_id>/<item_id>/
  worktree/                     # git worktree, branch orchestra/<run>/<item>
  investigation.v1.md   review.v1.json
  investigation.v2.md   review.v2.json
  diff.v1.patch         code_review.v1.json
```

Artifacts are versioned per iteration and never overwritten — when a loop goes sideways you
read v1→v2→v3 and see where it drifted. This is also what makes Codex's review of Claude's
work genuinely independent: Codex reads the artifact cold, not Claude's summary of it.

### Prompt composition

Three layers concatenated: `base.md` (house rules) → `<role>.md` → `prompt_overrides[role]`
from state. Loader resolves `<role>.<vendor>.md` first, falling back to `<role>.md` — the
override files are not created until a vendor demonstrably needs different handling.

Prompts are **hot-read at node execution**, not import, so they can be edited between loop
iterations while `langgraph dev` stays up.

---

## 7. Idempotency requirements (non-negotiable)

LangGraph re-runs a node from the beginning when resuming from `interrupt()`. When a
subgraph contains an interrupt, **both** the parent node that invoked the subgraph and the
subgraph node re-execute. Our parent spawns children containing gates, so:

- **Gate nodes call `interrupt()` as their first statement.** Nothing non-idempotent precedes it.
- **`setup_worktree` is check-before-create**, never a bare `git worktree add`. It re-runs on
  every resume and must be safe.
- **All registry writes are upserts**, never inserts. Same reason.
- **Loops use conditional edges OR `Command(goto=…)`, never both** — a static edge alongside
  a `Command` goto causes *both* targets to execute.
- Any list field written by parallel branches needs an explicit reducer, or the last write wins.

---

## 8. Persistence, and Project B's data model

Two stores, answering different questions.

**Checkpointer — source of truth for execution.** SQLite. Provides resume-after-crash,
fork-from-checkpoint, time travel, interrupt/resume. Per-thread; Studio reads it directly.

**Run registry — a queryable index across threads.** The checkpointer can answer "what
happened in thread t-002"; it cannot answer "show every work item in run r-… and its
status." That cross-thread query is exactly what Project B exists to serve.

```python
RunRecord:      run_id, created_at, goal, target_repo, base_ref,
                status, gates[], agent_specs{}, max_parallel

WorkItemRecord: item_id, run_id, thread_id, title, description,
                status, phase, iteration, worktree_path, branch,
                artifacts[], last_verdict{}, last_checkpoint_id,
                created_at, updated_at

status ∈ queued | investigating | awaiting_gate | implementing
       | blocked | done | aborted | failed
```

**The registry is a projection, not a second source of truth.** Nodes upsert to it on phase
transitions. If it ever disagrees with the checkpointer, the checkpointer wins and the
registry is rebuildable from it. That rule is what stops two stores from becoming a
consistency bug — and it is precisely the mistake that would make Project B unbuildable.

Project B, when built, is "read these tables, render rows, POST an action to a thread." No
graph changes required.

---

## 9. Testing strategy

| Component | Verified by |
|---|---|
| `runners/base.py` | Stub/echo runner round-trips; JSON repair path exercised |
| `runners/{codex,cursor,claude_code}.py` | One real read-only CLI call each, asserting parsed output |
| `workspace.py` | Temp git repo: create, re-create (idempotence), diff, cleanup |
| `store.py` | Temp SQLite: upsert semantics, rebuild-from-checkpointer |
| `prompts/` | Golden-file renders; vendor-override resolution order |
| `work_item.py` | Stub runner: loop converges, loop exhausts→interrupt, gates fire |
| `graph.py` | Both entry points; spawns N threads; respects `max_parallel` |
| integration | One real trivial work item end-to-end against a scratch repo |

The stub runner is what makes graph-level tests fast and deterministic — no CLI calls in
`work_item.py` or `graph.py` tests.

---

## 10. Deferred (explicitly out of scope for v1)

- **Cursor as a vendor.** v1 ships Claude + Codex only. The pairing that proves the thesis
  is Claude implements → Codex reviews; Cursor is another option, not a new capability, and
  it carries a `cursor-agent login` dependency. §3 documents its flags so the runner is a
  drop-in when wanted: one new file implementing `BaseRunner`, one entry in `RUNNERS`, no
  changes elsewhere. `Vendor` in `schemas.py` already includes `"cursor"` so adding it never
  touches the contract.
- Project B: the work-item queue UI
- Multi-repo runs in a single invocation
- Vendor-specific prompt variants (hook exists, files not written)
- Auto-merge / PR creation on `finalize` — v1 stops at an approved branch
