# Live TUI — Design

**Date:** 2026-07-25
**Status:** Approved, pre-implementation
**Depends on:** [`2026-07-25-agent-orchestra-design.md`](2026-07-25-agent-orchestra-design.md)

---

## 1. Purpose

Watch agents work, in real time, and act on gates without leaving the view.

Today an agent call is a black box: `subprocess.run(capture_output=True)` returns stdout only
when the process exits, so a five-minute Codex review shows nothing until it is over. LangGraph
Studio was tried and rejected — it is a hosted browser UI that shows graph state, not agent
output, and runs started there are invisible to the CLI.

What is wanted instead: a node tree on the left, the selected agent's **live terminal output** on
the right, gates approved inline.

Two parts, valuable independently:

| | | Standalone value |
|---|---|---|
| **A** | Streaming: `Popen` + per-call log, prompt and metadata files | `tail -f` on a running agent, no TUI required |
| **B** | The Textual app | The view itself |

**A is a prerequisite for B**, and worth shipping even if B is never built.

---

## 2. Requirements

From the design conversation, in the user's terms:

1. See the nodes, click into one, see its running terminal.
2. Agents chained — first runs, then the next, gated by a human, then it moves on.
3. Closing the viewer must not kill the run. Attaching later must work.
4. Know how prompts are supplied — both where they come from and what was actually sent.
5. **The TUI must be extendible, and must eventually be able to customise the pipeline per run.**

Requirement 5 is a constraint on v1's architecture even though v1 does not implement pipeline
editing. See §7.

---

## 3. Part A — Streaming foundation

`BaseRunner.run()` moves from `subprocess.run(capture_output=True)` to `Popen`, reading stdout
incrementally and teeing it to disk as it arrives.

```
runs/<run_id>/<item_id>/logs/
  investigate.v1.log          stdout, written unbuffered as it arrives
  investigate.v1.prompt.md    the exact rendered system + user prompt that was sent
  investigate.v1.meta.json    {role, vendor, model, effort, sandbox, iteration,
                               started_at, finished_at, exit_code, pid, argv}
```

**`RunnerResult` is unchanged.** It still carries the complete stdout on return, so no caller
changes and the existing 193 tests keep passing. The three files are purely additive.

Design points:

- **Unbuffered writes.** A tail must see output within a second of the agent producing it.
- **stderr is captured separately** and appended to the log prefixed, so a crash is visible in
  the same stream rather than lost.
- **`meta.json` is written twice** — once on spawn (without `finished_at`/`exit_code`) and once
  on exit. The first write is what lets a viewer show "running 1m42s"; without it the registry,
  which only updates on phase transitions, cannot distinguish running from stalled.
- **`argv` is recorded** because reproducing an agent call by hand is the fastest way to debug
  one, and the prompt is too long to reconstruct from memory.

`.prompt.md` closes a real gap: today nothing records what was actually sent. When an agent
behaves oddly you can read its output but not its instructions, which is the wrong half.

---

## 4. Part B — The TUI

```
┌─ agent-orchestra ───────────────────────────────────────────────────────────┐
│ run r-b4f772ae  ~/Yenta/chatbot   3 items · 1 done · 1 running · 1 queued    │
├─────────────────────────────┬───────────────────────────────────────────────┤
│ ▾ item-1  Fix RAG recall    │ implement · claude · v1 · running 1m42s       │
│    ✓ investigate       v1   │ [OUTPUT] [prompt] [verdict]                   │
│    ✗ inv_review        v1   │ ──────────────────────────────────────────────│
│    ✓ investigate       v2   │ Reading app/rag/retriever.py…                 │
│    ✓ inv_review        v2   │ The hybrid search weights are hardcoded at    │
│    ⏸ GATE investigation     │ retriever.py:88. Extracting them to config.   │
│    ● implement         v1 ← │                                               │
│                             │ ● Edit app/rag/retriever.py                   │
│ ▸ item-2  Add eval harness  │ ▊                                             │
│ ▸ item-3  Fix chunking    ✓ │                                               │
├─────────────────────────────┴───────────────────────────────────────────────┤
│ ↑↓ move  ⏎ open  a approve  r reject  m more  x abort  f follow  q quit      │
└─────────────────────────────────────────────────────────────────────────────┘
```

**Tree.** One node per *agent invocation*, keyed `(item_id, role, iteration)` — that tuple is
what "click into an agent" means, and it is also the key for the log/prompt/meta files. Glyphs:
`●` running, `✓` advanced, `✗` rejected, `⏸` gate waiting, `·` queued, `!` failed.

A rejected `inv_review v1` sitting above `investigate v2` is the review loop made visible: you
can see it went round twice and read why.

**Right pane, three tabs.**

- `output` — the log, tailing live when running, static history otherwise. `f` toggles follow so
  you can scroll back without fighting the tail.
- `prompt` — the exact bundle sent, preceded by a **provenance header** naming the files that
  composed it and whether a vendor or state override applied:
  ```
  composed from:  base.md → code_review.md (no vendor override) + state override, 12 lines
  ```
  The provenance is the valuable part; it is the one thing you cannot infer from the output.
- `verdict` — for reviewer invocations, the parsed `Verdict`: approved, confidence, blocking
  items with `file:line`. One keypress from the gate node, so a gate decision is made with the
  reasons visible.

**Gates inline.** On a `⏸ GATE` node, `a` approves and `x` aborts; on an exhausted loop, `m`
grants more rounds. The TUI spawns `orchestra resume …` detached and returns to watching.

---

## 5. Prompts — authoring and inspection

**Authoring is unchanged and already built.** Markdown files in `src/orchestra/prompts/`,
composed in three layers: `base.md` → `<role>.md` → `prompt_overrides[role]` from state. Files
are hot-read on every invocation, so an edit applies to the next agent call without restarting
anything — a reviewer can be retuned mid-run. Output contracts are appended programmatically
from `schemas.py`, so they cannot drift from the `Verdict` model.

**Inspection is new**: the `.prompt.md` file from §3 plus the `prompt` tab from §4.

v1 does **not** edit prompts from inside the TUI. Hot-reading means an external editor already
works; an in-TUI editor is an extension point (§7), not a requirement.

---

## 6. Wiring

No IPC, no daemon, no sockets. This falls out of an existing property: **`orchestra run` exits
when items pause.** There is no long-lived process to talk to, so resuming is already a fresh
process.

```
orchestra tui  ──spawns──▶  orchestra run      (detached; writes logs + registry)
      │                           │
      │◀───── tails ──────────────┘   runs/<run>/<item>/logs/*.log
      │◀───── polls ──────────────────  ~/.orchestra/registry.db
      │
      └──spawns──▶  orchestra resume …   (on a gate decision)
```

**Two entry modes.** `orchestra tui --repo … --goal …` spawns a detached run and attaches to it.
`orchestra tui` with no arguments lists runs from the registry and attaches to a chosen one.
The observer machinery is identical; launching is one extra spawn path.

**Refresh.** Poll the registry every ~500ms for tree structure; tail the selected log by file
offset. At this scale — a handful of items, one active agent — polling is correct and avoids a
filesystem-watcher dependency.

**Liveness.** The registry only updates on phase transitions, so it cannot distinguish "still
working" from "the process died". Two mechanisms close this:

- `meta.json` written on spawn gives the running duration.
- The spawned run writes `runs/<run_id>/run.pid`; the TUI checks liveness and renders a dead run
  as `!` rather than leaving it permanently `●`.

Without this, a crashed run shows as running forever and there is no way to tell from the UI.

---

## 7. Extensibility

The requirement is that the TUI be extendible and **eventually customise the pipeline per run**.
v1 does not build a pipeline editor. It must not preclude one.

### The governing rule

**The TUI renders what the run reports. It never hardcodes the pipeline.**

Concretely, v1 must not contain a list of the four roles, a fixed producer→reviewer pairing, or
an assumption that there are exactly two loops. The tree is built from `(item, role, iteration)`
tuples discovered in the registry and the `logs/` directory. A run with three stages, or one, or
a stage with no reviewer, renders correctly with no TUI change.

This is cheap now and expensive to retrofit, because a hardcoded tree leaks the pipeline shape
into layout, glyph selection, keybindings and tab logic.

### Extension points in v1

- **Tabs are a registry**, not an `if/elif`. A tab is `(name, applies_to(invocation), render())`.
  Adding a `diff` tab or an in-place prompt editor later is one registration.
- **Keybindings are declared, not embedded.** Actions map to named commands so a future command
  palette or config file can rebind them.
- **The right pane takes an invocation**, not a role name — so a stage type nobody has invented
  yet still renders.

### The eventual shape: a declarative pipeline

Today `work_item.py` wires nodes by hand. Customising the pipeline means describing it as data:

```python
Stage = {
    "name": "investigation",
    "producer": "investigate",          # role
    "reviewer": "investigation_review", # role, or None for an unreviewed stage
    "max_iterations": 3,
    "gate_after": True,
}
Pipeline = [Stage, ...]   # ordered
```

`build_work_item_graph(pipeline=DEFAULT_PIPELINE)` would construct nodes and conditional edges
from that list rather than by hand, and the pipeline would live in `RunState` so it is editable
per run — exactly as `agent_specs` already is.

That change is **out of scope for this spec**. It is recorded here so that:

1. The TUI is written against stages-as-data from day one, and needs no rework when it lands.
2. Whoever implements it knows the target shape rather than inventing a second one.

The existing `agent_specs` mechanism is the precedent and the proof the approach works: who
fulfils a role is already per-run data, edited without touching code. A pipeline definition is
the same move applied to the graph's shape rather than its staffing.

### Deliberately not extensible in v1

Multi-run dashboards, editing prompts in-place, diff viewing, mouse support, remote attach over
anything but ssh. Each is additive; none is needed to answer "what are my agents doing".

---

## 8. Testing

**Part A** — a fake agent script that emits lines slowly, asserting the log file grows *before*
the process exits (the whole point), that `meta.json` exists on spawn with no `exit_code` and
gains one on completion, that stderr is interleaved, and that `RunnerResult` still carries the
full stdout so existing callers are unaffected. The existing 193 tests must pass unchanged —
that is the regression guard for "purely additive".

**Part B** — Textual's `App.run_test()` pilot drives keypresses headlessly against a fixture
directory of logs and a temp registry. Assertions: the tree reflects the fixture's stages; `a` on
a gate node spawns the correct `orchestra resume` argv (spawn is injected, not executed); tab
switching renders the right file; a dead pidfile renders `!`; **and a fixture with a
three-stage, non-default pipeline renders correctly** — the regression guard for §7's governing
rule.

---

## 9. Deferred

- Pipeline editing (§7) — the shape is specified; the implementation is a separate spec.
- In-TUI prompt editing; hot-reading means an external editor already works.
- Diff viewing, multi-run dashboards, mouse support.
- Real parallelism. Items run sequentially, so one agent is active at a time and the "one live
  tail" assumption holds. If `max_parallel` is ever honoured, the tail becomes per-node and the
  header needs a running count — noted so it is not a surprise.
