# Troubleshooting

Symptom-first. When a run misbehaves, start with the artifact trail — it usually tells you
exactly which component to look at.

---

## First move: read the artifacts in order

Every run leaves a versioned trail:

```
runs/<run_id>/<item_id>/
  investigation.v1.md   →  review.v1.json
  investigation.v2.md   →  review.v2.json
  diff.v1.patch         →  code_review.v1.json
  worktree/
```

Read them **in that order** and stop at the first one that looks wrong. Whichever artifact
stops matching its contract identifies the component at fault:

| First bad artifact | Look at |
|---|---|
| `investigation.vN.md` missing or empty | the `investigate` runner, or the CLI itself (auth, timeout) |
| `investigation.vN.md` present but vague | `prompts/investigate.md` |
| `review.vN.json` missing | the reviewer runner |
| `review.vN.json` present but nonsense | `prompts/investigation_review.md` |
| `diff.vN.patch` empty | the implementer did nothing, or `capture_diff` |
| verdicts never approve | see "A loop won't converge" below |

Because artifacts are versioned and never overwritten, comparing `v1 → v2 → v3` shows where a
loop drifted — usually more informative than any single file.

---

## Agent CLI problems

### Codex produces nothing, uses no CPU, and hangs forever

`codex exec` reads stdin even when the prompt is a positional argument, and blocks indefinitely
if stdin is neither a TTY nor closed. `BaseRunner` sets `stdin=subprocess.DEVNULL` to prevent
this. If you see this symptom, something bypassed `BaseRunner.run()`.

### A sandbox is more restrictive than the AgentSpec asked for

`--full-auto` is a **deprecated alias for `--sandbox workspace-write`** and silently overrides a
broader `--sandbox`. Passing it alongside `danger-full-access` downgrades the sandbox and strips
network access. It is therefore applied only to `workspace-write`.

To verify a sandbox is what you think it is, have the agent run
`curl -s -o /dev/null -w '%{http_code}' https://example.com` — `000` means network-blocked,
`200` means not.

### `failed to parse a JSON object from agent stdout`

The agent wrapped its output in prose or a code fence, or didn't emit JSON at all. `extract_json`
is deliberately forgiving (string-aware balanced-brace scan, preferring the *last* object), so
this usually means the agent genuinely didn't comply. Check `RunnerResult.raw_stdout` — it is
always retained. If a role produces this repeatedly, the output contract in
`prompts/loader.py` needs strengthening.

This is not fatal by design: reviewer nodes convert it into a rejecting verdict, so it costs one
loop iteration rather than the run.

### `'claude' not found on PATH` / auth failures

`BaseRunner` catches `FileNotFoundError` and returns `ok=False` with a clear message. For auth,
run the CLI once interactively. Note `--system-prompt-file` is a **real but undocumented** Claude
flag — it does not appear in the `--help` option block.

---

## LangGraph problems

These are the four recurring ones. All have bitten this codebase.

### A phase re-runs from the beginning after I resume a gate

Expected: resuming re-runs the node **from the top**. When a subgraph interrupts, the *parent*
node re-executes too.

The bug is not the re-run — it's non-idempotent work in the replayed path. Check that
`interrupt()` is the first statement in its node and that nothing before it mutates anything.
`setup_worktree` seeds every field with `state.get(...)` for exactly this reason; resetting the
iteration counters there silently re-ran whole investigations.

### Two nodes run when I expected one

A static `add_edge` out of a node that also returns `Command(goto=…)`. **Both** fire. Gate and
`exhausted_*` nodes route only via `Command` and deliberately have no static outgoing edge.

### Earlier iterations vanish from `artifacts`

A list field written across iterations or parallel branches needs a reducer. `artifacts` and
`results` use `Annotated[list, operator.add]`. Without it the last write wins. Nodes must return
a **list** for those fields, never a scalar.

### The graph appears stuck, or a child restarts instead of resuming

Invoking a thread that has a pending interrupt **with an input dict** restarts it from `START`.
To resume, pass `Command(resume=<decision>)` with the same `thread_id`. Also: never pass
`Command(update=…)` as invoke input.

---

## A loop won't converge

Symptoms: `investigation_iteration` or `implementation_iteration` climbs to `max_iterations` and
you get a `loop_exhausted` interrupt.

Read `review.v1.json` → `review.v2.json` → `review.v3.json` side by side and ask **whether the
blocking items are the same ones**:

- **Same items, repeatedly** — the producer isn't addressing them. Look at whether
  `prior_verdict` is actually reaching its prompt, and whether the reviewer's `where` references
  are precise enough to act on.
- **Different items each round** — the reviewer is moving the goalposts. Every verdict after
  iteration 1 must populate `resolved_from_prior` for each earlier blocking item, and must not
  introduce new non-blocking issues. If those fields are empty, the reviewer is ignoring its
  prompt; if the prompt is missing that instruction, fix `prompts/*_review.md`.
- **Verdicts approve while listing blocking items** — `Verdict.advances` treats `blocking` as
  authoritative and refuses to advance. That is intended; the reviewer is contradicting itself.

Non-convergence is a signal, not just a failure. Sometimes the right answer at the interrupt is
"re-scope this work item" rather than granting more rounds.

---

## Registry looks wrong or empty

The registry is a **projection**; the checkpointer is the source of truth. If they disagree,
believe the checkpointer.

- **Empty `list_items()`** — nothing upserted work items. `work_item.py` writes them on phase
  transitions, but only when a `Store` is injected into `build_work_item_graph(store=…)`.
- **`IntegrityError: NOT NULL constraint failed`** — a partial upsert hit a `NOT NULL` column.
  SQLite evaluates the constraint before conflict resolution, so a phase-transition write like
  `upsert_run(run_id=…, status="done")` fails. Those constraints were removed for this reason;
  if one reappears, that's the cause.
- **Duplicate rows** — something used `INSERT` instead of upsert. Every write must be an upsert,
  because nodes re-run on resume.

---

## Worktree problems

### `fatal: '…' is a missing but already registered worktree`

The worktree directory was removed behind git's back — a crashed run, or manual cleanup.
`ensure_worktree` runs `git worktree prune` first specifically to survive this. Seeing it means
something called `git worktree add` directly.

### Work disappeared from a worktree

`ensure_worktree` must never destroy existing work; it returns the existing worktree untouched
when one is present. `remove_worktree` deliberately does **not** delete the branch, so work stays
recoverable and `ensure_worktree` reattaches to it.

### A stray index change in a worktree

`capture_diff` runs `git add -A` — the only way to include untracked files in a diff. Harmless on
disposable worktrees, but worth knowing if you inspect the index.

---

## Prompt changes aren't taking effect

Prompts are hot-read on every `render()`, so a saved edit applies to the *next* node execution —
no restart needed. If a change isn't landing:

- Check for a `<role>.<vendor>.md` file shadowing the generic one; `resolve_prompt_file` prefers
  the specific.
- Confirm you edited the right section: `# System` vs `# Task`.
- Remember `prompt_overrides[role]` in state is appended **after** the file's system content and
  will win a contradiction.
- Output contracts are generated from `schemas.py`, not the markdown — editing the markdown will
  not change them.

### `jinja2.exceptions.UndefinedError`

Templates use `StrictUndefined`, so a missing context key is a loud error rather than a silent
empty string. Required keys: `item`, `repo`, `worktree`, `iteration`, `paths`
(`investigation`/`diff`/`out`), `prior_verdict`.

Note `prior_verdict` is passed **only when the previous verdict did not advance**. Forwarding an
approving verdict would both crash the template (approving payloads have no `blocking` key) and
tell the next agent it was rejected when it wasn't.

---

## Tests

- **`RunnerError: StubRunner exhausted after N calls`** — the graph looped more times than the
  test scripted responses for. Usually a real routing bug, not a test problem. Read it as an
  assertion failure about loop control.
- **Slow tests aren't running** — they're `@pytest.mark.slow` and deselected by `addopts`. Use
  `uv run pytest -m slow`.
- **Import errors on `orchestra.*`** — `pythonpath = ["src"]` is set in `pyproject.toml`; run via
  `uv run` so the project venv is active.
