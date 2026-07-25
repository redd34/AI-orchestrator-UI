# Decision log

Why things are the way they are. Append; don't rewrite. When a decision is reversed, mark it
and say what changed rather than deleting it — the reversal is usually the useful part.

Format: **context → choice → consequence.**

---

## 1. LangGraph, not Deep Agents, Claude Code subagents, or a Workflow script

**Context.** Four candidate substrates. The requirement was heterogeneous CLI agents (Claude,
Codex, Cursor) plus a GUI for choosing what to run.

**Choice.** LangGraph directly.

**Consequence.** The alternatives all fail on one axis. Claude Code subagents and Workflow
scripts can only spawn *Claude* agents — reaching Codex means a Claude agent shelling out to it,
which pays for a babysitter LLM and, worse, destroys the independence that makes cross-vendor
review worth anything: you get Claude's summary of Codex's opinion. Deep Agents was checked
specifically for a UI and **ships none** (it has a `write_todos` tool, state-only), so it bought
nothing here. LangGraph gives deterministic loops, precise interrupt points, and LangGraph
Studio for free — and nodes are plain Python, so a node is just `subprocess.run(["codex", …])`.

---

## 2. Standalone repo, target passed as `--repo`

**Context.** The tool operates on repos; it could live inside one.

**Choice.** Its own repo at `~/Dev/agent-orchestra`, target given per run.

**Consequence.** Its dependencies never tangle with a product's, and pointing it at a second
repo needs no refactor. Costs one more repo to maintain.

---

## 3. One thread per work item

**Context.** Alternatives were a single thread with `Send()` fan-out, or one item per run with
an external queue.

**Choice.** Parent run owns a queue; each work item is its own LangGraph thread with
deterministic id `<run_id>::<item_id>`.

**Consequence.** Each item is independently resumable, forkable, killable and re-runnable, and
approval gates never collide. `Send()` fan-out would have put every item on one interrupt
channel and made re-running item 3 alone require forking the whole run. This is also the data
model a queue UI wants — that UI becomes "list threads for a run", not "dig through one blob of
state".

---

## 4. Artifacts on disk; state carries paths

**Context.** Nodes must pass substantial work products between vendors.

**Choice.** Every node writes a file; state holds the path. Versioned per iteration
(`investigation.v2.md`), never overwritten.

**Consequence.** Two different vendors with two different context windows can't share memory, so
this is the only thing that works. It also makes cross-vendor review honest — the reviewer reads
the artifact cold. Free side benefit: `v1 → v2 → v3` is a readable audit trail of where a loop
drifted, and it is what a queue UI renders.

---

## 5. Verdict is one schema for both reviewers, and `resolved_from_prior` is mandatory

**Context.** Review loops classically fail by never converging: the reviewer finds a fresh crop
of nitpicks each round, so every iteration looks like progress.

**Choice.** A single `Verdict` model. Advance only when `approved and not blocking`. Reviewers
must account for every prior blocking item by name in `resolved_from_prior` — obsolete ones are
`n/a` with a reason, never dropped — and from iteration 2 may not raise new non-blocking issues.

**Consequence.** The loop terminates for the right reason instead of by iteration cap. The
prompts also tell re-reviewers to check the current code rather than the author's summary of it.

---

## 6. Loop exhaustion interrupts; it neither proceeds nor gives up

**Context.** What to do when `max_iterations` is hit without convergence.

**Choice.** `interrupt()` with the full iteration history and four options: accept as-is, grant
N more rounds, re-scope, abort.

**Consequence.** Non-convergence is information and reaches the human. Silently proceeding would
ship unreviewed work; silently stopping would hide a signal worth acting on.

---

## 7. Gates are configurable; default `["investigation", "final"]`

**Context.** How much to babysit.

**Choice.** A state field. By default, block after the investigation is approved (before a line
of code is written) and before anything merges; run the implement/review loop unattended between.

**Consequence.** Catches the expensive failure — correctly implementing the wrong thing — without
requiring attendance at every iteration. Tighten for risky work, loosen as trust grows. It does
mean a default run **will pause and wait for you**, so a resume path is a first-class feature,
not an afterthought.

---

## 8. Two stores; the registry is a projection

**Context.** The checkpointer answers "what happened in thread X" but cannot answer "show every
item in run Y and its status" — a cross-thread query.

**Choice.** Keep the checkpointer authoritative. Add a small SQLite registry as a denormalised
index, written by upsert on phase transitions, rebuildable from the checkpointer.

**Consequence.** Two stores without a consistency bug, because the precedence rule is explicit.
Corollary that bit us: **the registry must never reject a write the checkpointer accepted** —
`NOT NULL` columns broke partial upserts, since SQLite evaluates constraints before conflict
resolution. Validation belongs in `schemas.py`.

---

## 9. Prompts are files, hot-read, with contracts generated from code

**Context.** Prompts get tuned constantly and are the actual product.

**Choice.** Markdown files with `# System` / `# Task` sections, re-read on every render. Output
contracts appended programmatically from `schemas.py`. `<role>.<vendor>.md` override hook exists;
no such files ship.

**Consequence.** A prompt can be edited between loop iterations without restarting
`langgraph dev` — the tightest tuning cycle available. Contracts cannot drift from the `Verdict`
model; a test iterates `Verdict.model_fields` to prove it. The override hook keeps the door open
without paying for 4 roles × N vendors of duplication up front.

---

## 10. Runner failures return `ok=False`; they never raise

**Context.** Agent CLIs fail — timeouts, auth, unparseable output.

**Choice.** `BaseRunner.run()` always returns a `RunnerResult`. Reviewer nodes convert
`ok=False` into a rejecting verdict with a blocking item.

**Consequence.** A bad call costs one loop iteration instead of killing the run. `RunnerError` is
reserved for programming errors only.

**Revised:** originally only `ok=False` was handled. A *successful* call returning a malformed
payload still raised inside the router and killed the run; malformed payloads are now synthesised
into rejecting verdicts too.

---

## 11. Reviewers are a different vendor from the agent they review

**Context.** `DEFAULT_AGENT_SPECS` had to pick something.

**Choice.** Claude investigates and implements; Codex reviews both. A test asserts the pairing.

**Consequence.** The review is a genuinely independent judgement rather than a model grading its
own homework. This is the core hypothesis the tool exists to test.

---

## 12. v1 ships Claude and Codex only; Cursor is deferred

**Context.** Three CLIs are installed and all three work headlessly.

**Choice.** Two vendors. `Vendor` in `schemas.py` still includes `"cursor"`.

**Consequence.** The pairing that proves the thesis is Claude implements → Codex reviews; a third
vendor is another option, not a new capability. It also carried a `cursor-agent login`
dependency on the critical path. Because the type already allows it, adding the runner later
touches one new file and one dict entry — never the contract. The full task stays written in the
plan's appendix.

---

## 13. The orchestrator owns worktrees, not the vendors

**Context.** `cursor-agent` has its own `-w/--worktree` flag; the others don't.

**Choice.** Always `git worktree add` ourselves, branch `orchestra/<run_id>/<item_id>`.

**Consequence.** Every vendor behaves identically and the user's working tree is never touched.
`ensure_worktree` must be check-before-create *and* prune first, because it re-runs on every
interrupt resume — including the case where the directory was deleted behind git's back, which
raises `missing but already registered worktree`.

---

## 14. Graph tests use `StubRunner`; nothing mocks git or SQLite

**Context.** Testing a graph that shells out to paid, slow, non-deterministic CLIs.

**Choice.** `StubRunner` for all graph tests — scripted responses, raises when exhausted, records
every call. Real temp git repos and real SQLite files everywhere else. Real-CLI tests exist but
are `@pytest.mark.slow` and deselected by default.

**Consequence.** The fast suite is deterministic and free. Exhaustion-raises doubles as a
loop-control assertion. Critically, *not* mocking git and SQLite is what surfaced every
idempotency bug found so far — a mock would have accepted all of them.

---

## 15. Deferred deliberately

Not oversights. Each is recorded so it isn't mistaken for done:

- **Real parallelism in `spawn_children`.** `max_parallel` is plumbed through state and the
  registry but items run sequentially. Correct, just slower.
- **The JSON repair round-trip.** A parse failure becomes a blocking verdict and costs one loop
  iteration rather than triggering a repair call. Add it only if that proves expensive.
- **Auto-merge / PR creation.** `finalize` stops at an approved branch.
- **The work-item queue UI.** Its data model is designed (decision 8); the UI waits until the
  graph has run real work, so it isn't built against a moving schema.

---

## 16. Process: subagents must not run git — and it must be enforced, not requested

**Context.** Five agents worked one repo in parallel on disjoint file sets, each instructed not
to run git.

**Choice (original).** Instruct them; the orchestrator commits.

**Consequence.** Two agents ran git anyway. One did `git add -A && git commit`, capturing four
agents' in-flight files — including a test whose implementation didn't yet exist, making that
commit's tree unbuildable — then created a branch and pushed it to the remote. Recovery cost a
`reset` and per-task recommits, and left the remote's `main` pointing at the broken commit.

**Revised.** Disjoint file *ownership* does not prevent a non-disjoint `git add -A`. Future
parallel waves must **enforce** this: one git worktree per agent, or a pre-commit hook. Do not
rely on instruction-following for something mechanically preventable.

---

## 17. The web UI is an observer that spawns CLI processes

**Context.** A UI was wanted: launch runs, watch live output, act on gates, kill an agent. A TUI
was specced first (`specs/2026-07-25-tui-design.md`); the user chose a web page.

**Choice.** `orchestra serve`: FastAPI + SSE and a no-build vanilla-JS page. The server tails
files and polls the registry; every mutation spawns a detached `orchestra run` / `orchestra
resume`; kill is a `control.json` marker plus SIGTERM, and the graph pauses that item on
retry/skip/abort. Parallelism is across runs — one process per run — not within one.

**Consequence.** No daemon, no IPC, closing the browser or the server kills nothing, and the CLI
and UI stay interchangeable mid-run. The TUI spec's Part A (streamed logs, prompt and meta
files) shipped as the foundation, and its §7 governing rule — render what the run reports, never
hardcode the pipeline — is enforced by tests, so pipeline-as-data stays reachable.

What this costs, plainly:

- ~2s polling latency on tree updates, and a launch form that names the default four roles even
  though the tree it renders does not.
- "Live" output is only as live as the vendor makes it. `claude -p` writes stdout in one burst
  at exit, so the tail stalls and then floods. The streaming path is correct — a test with a
  line-buffered script proves it — but true token-by-token output needs a vendor-specific
  streaming output format, which is a follow-up.
- No authentication. It binds `127.0.0.1` and is single-user; exposing it hands a stranger
  arbitrary process spawning.
- Kill classification depends on the marker *and* a failed call. An agent that dies without a
  marker (timeout, crash) still costs an ordinary loop iteration, which is the pre-existing
  behaviour and deliberately unchanged.
