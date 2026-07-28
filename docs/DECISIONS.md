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
(`investigate.v2.md`), never overwritten.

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
`n/a` with a reason, never dropped — and once a reviewer has judged this loop before (see #30)
it may not raise new non-blocking issues.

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

**Revised again (see #31):** a synthesised verdict only makes sense when a reviewer is absorbing
some *other* stage's failure. A reviewer's own failed call now pauses instead, because the
verdict it would produce is addressed to a producer that did nothing wrong.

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
  streaming output format, which is a follow-up. **Done: see #32.**
- No authentication. It binds `127.0.0.1` and is single-user; exposing it hands a stranger
  arbitrary process spawning.
- Kill classification depends on the marker *and* a failed call. An agent that dies without a
  marker (timeout, crash) still costs an ordinary loop iteration, which is the pre-existing
  behaviour and deliberately unchanged.

---

## 18. `reset` and `rm` are two verbs, and `clean -fd` never `-fdx`

**Context.** Agents produce work you want to throw away. Two different requests hide behind
"throw it away": *undo what the agents wrote to the code*, and *this run never happened*. One
command with a flag would make the reversible case and the unrecoverable case one keystroke
apart.

**Choice.** `orchestra reset` does `git reset --hard <base_ref>` plus `git clean -fd` in the
worktree and touches nothing else — the run stays resumable, the artifacts stay readable, the
branch, registry rows and checkpoints all survive. `orchestra rm` deletes the lot: worktrees,
branches, `runs/<id>/`, registry rows, checkpointer threads. Both refuse while a pass is driving
the run, both confirm unless `--yes`, and a `run_id` that resolves outside `runs_root` is a
`BadParameter` — it reaches `shutil.rmtree`, so `../..` must be a parse error rather than a
deletion.

**Consequence.** The safe operation is the one people will reach for, and the destructive one
says out loud which worktrees and branches it is about to destroy.

`clean -fd` and deliberately not `-fdx`: `-x` also removes *ignored* files, which in a worktree
branched from a real repository means the `.env`, the virtualenv and the build cache the human
put there. Discarding the agent's work must not cost the user theirs. The consequence to accept
is that a reset worktree can still contain agent-written files that happen to be gitignored.

Ordering inside `rm` is load-bearing, and was verified against real git rather than reasoned
about: after a bare `rm -rf` of the worktree directory the *target repo* still lists the
worktree, marked `prunable`, and `git branch -D` refuses with "cannot delete branch 'x' used by
worktree at …". So `git worktree remove` + `prune` has to happen before the branch delete, and
both before `shutil.rmtree`. Cleanup also runs over whatever state is left — a crashed run has
directories with no registry rows, a hand-deleted directory leaves a row with nothing under it —
so item ids are collected from the registry *and* from disk, and "already gone" is success.

---

## 19. One driver per run, enforced by `flock` rather than by comparing pids

**Context.** `run.pid` existed as a liveness marker for the UI. It was also, implicitly, the
mutual exclusion — and it is not one. Two `orchestra resume` processes were measured driving a
single run at once, producing duplicate agent calls and *two* `implement` agents writing the
same git worktree.

**Choice.** `cli._pidfile` takes an `fcntl.flock(LOCK_EX | LOCK_NB)` on `runs/<id>/run.lock` for
the duration of a pass. `run.pid` stays, and stays best-effort.

**Consequence.** A pid comparison needs a liveness check, and a liveness check needs a reaper for
the stale file a crash leaves behind — and pid reuse makes the check wrong anyway. The kernel
releases an flock when the holder dies however it dies, so a crashed run leaves a stale `run.pid`
and an *unlocked* `run.lock`, and the next pass simply takes it. Nothing reaps anything.

`LOCK_NB`, so a second pass fails immediately and loudly instead of queueing behind an agent that
may run for an hour. `run.pid` is kept alongside because flock exposes no owner: it is the only
way to name the holder in the error message, and the only thing the UI's liveness probe and
`reset`/`rm`'s "is this run alive" check can read. The server's `/resume`, `/reset` and `DELETE`
409 on the same signal, so the failure surfaces as a refused button rather than as a spawned
process that exits 1 into a log.

---

## 20. Stop an agent by its process group — but only when the pid leads one

**Context.** An agent CLI is not one process. It spawns MCP servers, language servers and node
daemons, which inherit its stdout. `BaseRunner.run` read stdout to EOF, which never arrives while
any of them holds the pipe: a 3s timeout was measured hanging past 45s, and the UI's kill left
the run wedged rather than pausing it.

**Choice.** Spawn agents with `start_new_session=True`; wait on `proc.wait(timeout=…)` rather
than on the pipe; join the reader threads with a bound; and on timeout or kill signal the whole
process *group*, guarded on `os.getpgid(pid) == pid`.

**Consequence.** The timeout and the kill button are now enforceable, at the cost of possibly
losing a trailing line of output — the readers are abandoned after `_DRAIN_GRACE_S`, because what
a descendant is doing with the pipe is not that call's problem.

The group-leader guard is not a formality. `start_new_session` is what makes an agent its own
group leader, so its group is exactly its own tree and can never contain the orchestrator. A pid
this process did *not* spawn is generally not a leader, its group is the server's own, and
`killpg` on it takes down the UI and every run with it. That is not hypothetical: before the
guard landed, killing the wrong thing killed the test suite (exit 143). Both `_kill_tree` in
`runners/base.py` and `_terminate` in `server.py` check it and fall back to signalling the single
pid.

Related, same wave: the kill marker is now scoped to the invocation it aimed at (`role`,
`iteration`, `pid`). An unscoped `control.json` written for an agent that finished before the
signal landed used to sit in the item directory waiting to dress up some later, unrelated
failure as a deliberate kill. A marker naming a different invocation is stale by definition —
removed and ignored. A marker with no scope at all is still honoured, so a hand-written one keeps
working.

---

## 21. The orchestrator commits the work; the agent never does

**Context.** No prompt asks an agent to commit, and `base.md` forbids agents destructive git
precisely so the orchestrator can own the branch. The consequence went unnoticed: the branch tip
stayed at `base_ref` and the entire change lived as uncommitted worktree state. `git merge
orchestra/<run>/<item>` was a no-op, and `remove_worktree`'s documented promise that the branch
keeps the work recoverable was false in the normal case.

**Choice.** `finalize` calls `workspace.commit_worktree` — `git add -A`, then commit unless the
tree is clean — before marking the item done.

**Consequence.** The branch is now worth what the docs always claimed. This matters far more than
it did a week ago, because `orchestra rm` deletes worktrees for a living.

Committing in `finalize` rather than asking the agent keeps the orchestrator the only writer of
history, the same way it already owns branches and artifact paths — and it does not require every
future prompt to remember. It is idempotent (a clean tree commits nothing and returns False)
because `finalize` re-runs on replay, per rule 2. A commit failure logs a warning and does not
fail the item: the change is still on disk and still in the diff artifact, which beats a `failed`
row. Work from a run that never reaches `finalize` is still uncommitted, and `rm` will take it.

---

## 22. Config files: a flag beats a project file beats a user file, and unknown keys are errors

**Context.** A realistic invocation had grown to six or seven repeated flags, and "this repo
always reviews with codex at xhigh and branches off develop" is a property of the repo, not of
your shell history.

**Choice.** `./orchestra.toml`, then `~/.orchestra/config.toml`, then built-in defaults; an
explicit flag always wins. `--config FILE` replaces the search rather than adding to it.
`tomllib` is stdlib, so this cost no dependency (`AGENTS.md` forbids adding one). Sections are
allow-listed: `[defaults]`, `[agent_specs.<role>]`, `[prompt_overrides]`, `[server]`, with an
allow-list of keys inside `[defaults]` and `[server]`.

**Consequence.** Two costs, both accepted deliberately. Every config-backed CLI option had to
default to `None`, because `pick()` needs "not passed" to stay distinguishable from "passed the
default" — and `--gates ""` had to keep meaning *no gates at all*, so gates are parsed before
`pick` sees them. And a typo'd key is a loud `BadParameter` rather than a setting that silently
does nothing, which is the failure mode config files are notorious for.

Merging is one level deep, which is exactly what `[agent_specs.implement]` needs: restaffing one
role must not wipe the other three. `config.py` validates *shape* only; `AgentSpec` validates
specs, so a bad vendor fails at the command rather than five minutes into a run. Naming a file
that does not exist is an error rather than a silent fallback — if you named it, you meant it.

---

## 23. `ORCHESTRA_PROMPTS` is a per-file search path

**Context.** Decision 9 says prompts are the actual product and are tuned constantly. For anyone
who installs the package rather than working in this repo, the only way to tune one was to edit
the installed files — which the next `pip install --upgrade` overwrites.

**Choice.** A `PATH`-style env var of directories searched before the packaged ones. Resolution
is per *file*, and `base.md` participates.

**Consequence.** Overriding `implement.md` does not mean copying the other four, which is what a
whole-directory override would have forced. Because `base.md` is on the path too, the house rules
every agent receives are replaceable wholesale rather than only appendable — `prompt_overrides`
already covered "append a paragraph", and the two are now genuinely different tools.

Directories are searched in order, and both candidate names (`<role>.<vendor>.md`, then
`<role>.md`) are tried within each before moving on. Directory-first is the point: the other way
round, adding a vendor-specific file to the package in some later release would silently outrank
a user's `implement.md` that had been working until then, for no reason visible to them.

---

## 24. A crashed item is remembered, not re-driven

**Context.** A work item whose node raised was re-driven by every later parent pass, forever.
The `max_iterations` backstop cannot help: a node that raises never commits its state update, so
the child's iteration counter never advances.

**Choice.** `RunState.failed_items` maps `item_id -> error`. `spawn_children` skips a remembered
item and re-reports the stored row; sending that item any decision clears the entry and retries
it.

**Consequence.** A deterministic crash costs one agent call instead of one per pass forever, and
the failure stays visible in every subsequent pass's output rather than being rediscovered. The
retry path is deliberately "any decision" — the human is answering a `failed` row, and there is
no gate to be precise about. `RunnerError` is still re-raised rather than recorded, so a runaway
loop in a test surfaces as an exception instead of hiding behind a `failed` row.

---

## 25. The pipeline is data, and one node runs every stage

**Context.** The child graph had `investigate`, `investigation_review`, `implement` and
`code_review` as four named nodes wired into two loops. Which vendor filled a role was
configurable; the order, the number of stages, and what each agent was actually asked for were
not. "Run these three vendors in this order on this task, each on a specific part" — the thing
the tool is for — was a code change.

**Choice.** A pipeline is an ordered list of `Stage`s in graph state. `reviews` names the stage
a reviewer sends work back to; `instruction` is the part of the job this agent is asked for;
`gate` names a pause. `work_item.py` has **one** node that calls an agent, and reads all of
that out of `pipeline[cursor]`. The classic four are `pipeline.default_pipeline()`, built from
`agent_specs`, so nothing that worked before changed.

**Rejected: a graph compiled per pipeline.** A compiled graph is shared across every thread,
and pipelines differ *per item* — the whole point. Compiling one per item would mean a graph
cache keyed on pipeline shape, and the checkpointed node names would then depend on the
pipeline an item started with, which is exactly the thing that must survive an edit.

**Consequence.** Adding a kind of stage is a change to `pipeline.py` and a prompt file, never to
the topology. Nodes must compute their own destination into `next_node`, because a LangGraph
router cannot write state — which turned out to be the better design anyway: re-entry after a
replay became a lookup instead of a reconstruction from four counters, and the old
reconstruction had already been wrong twice.

Two things had to move with it. Artifacts are named after the **stage**, not the role, because
a pipeline may run `implement` twice with different briefs and `(role, iteration)` stopped being
unique. And the recursion limit is computed from the pipeline: LangGraph's default 25
super-steps fits four stages at three rounds only just, and a longer pipeline would have died
with `GraphRecursionError` — reported as a *failed* item — rather than pausing at the
exhausted-loop gate that exists to ask about it.

---

## 26. Iterations belong to a loop, keyed by the producer

**Context.** Two counters, `investigation_iteration` and `implementation_iteration`, named the
two phases that used to exist. With an arbitrary stage list there is no fixed set of phases —
but there is still a well-defined "round", because a producer and the reviewers pointed at it
form a loop.

**Choice.** `iterations: dict[str, int]`, keyed by the **producer's** stage id. A reviewer reads
its target's counter rather than owning one. `extra_iterations`, keyed the same way, holds a
`more` grant.

**Consequence.** `implement.v2.md` still pairs with `code_review.v2.json`, and two reviewers of
one producer share a round rather than inventing two. A `more` grant is separate from
`max_iterations` specifically because the parent re-sends `max_iterations` on a fresh
invocation: keeping the grant in the same field meant re-sending revoked it, which is the bug
that `_child_input`'s "omit it once the thread has one" was working around. Now it cannot
happen at all. `investigation_iteration` and `implementation_iteration` survive as display
mirrors for the registry and the UI, derived from the running stage's role.

---

## 27. Pipeline validation happens at the form, never mid-run

**Context.** A pipeline can be wrong in ways that are silent until an agent has already been
paid for: a reviewer pointed at a stage that runs after it never converges; a duplicate stage id
makes two stages overwrite each other's artifacts; a writer under `read-only` cannot create a
file, so it produces an empty diff and a reviewer that rejects every round for work that never
happened.

**Choice.** `pipeline.validate` is called by the CLI (`--pipeline`), by the launch request, by
`normalize_items` for a per-item pipeline, and by `POST /api/pipeline/validate` on every
keystroke in the builder. Launch stays disabled while it fails. `PipelineError` names the stage
by id, because a pipeline is edited by id and an index is not actionable.

**Consequence.** Every one of those mistakes costs a second rather than one agent call and five
minutes. One asymmetry is deliberate: `default_pipeline` *upgrades* a read-only sandbox on its
writing stage instead of rejecting it, because there `writes` is orchestra's own claim about the
stage and the launch form's `{"implement": {"vendor": "codex"}}` carries no sandbox at all. In an
authored pipeline the sandbox is a field you set, and the contradiction is an error.

There is deliberately no "at least one producer" rule: the reviewer rules already guarantee one,
so it would be an unreachable branch. `tests/test_pipeline.py` pins that reasoning instead.

---

## 28. The page holds no vocabulary of its own

**Context.** The old launch form hardcoded `ROLES_HINT` and `VENDORS` in `app.js`, with a comment
admitting it. Adding a vendor to `schemas.py` left the form offering the old three.

**Choice.** `GET /api/vocabulary` returns vendors, efforts, sandboxes, roles, gate names,
templates and the default pipeline, read off the `Literal`s in `schemas.py`. The page renders
whatever it gets. `"stub"` is filtered out — it is a test runner, and offering it in a launch
form would be offering a no-op run.

**Consequence.** The builder cannot go stale, and the same endpoint documents the vocabulary for
anything else driving the API. The cost is one request on first opening the dialog, cached for
the page's lifetime.

---

## 29. A verdict belongs to the reviewer that wrote it

**Context.** State held one `last_verdict`, from when there was one reviewer per loop. A
pipeline may point two at one producer — that is what the `two-reviewers` template is — and they
share the producer's counter, so they shared the slot too. The correctness reviewer's second
round therefore opened with the security reviewer's blocking list and `resolved_from_prior`'s
demand that every prior item be accounted for by name: findings outside its brief, which it could
not judge and had never raised.

**Choice.** `verdicts: {reviewer stage id -> its newest verdict}`, plus `last_verdict_stage`
naming who wrote the newest one. A reviewer reads its own; a producer reads `last_verdict` only
when a reviewer *of its own loop* wrote it.

**Consequence.** Two reviewers stop answering for each other, and a verdict stops walking out of
the loop that produced it: "accept anyway" at an exhausted investigation loop used to leave that
rejection as the newest verdict, so the implementer opened on "a reviewer rejected your previous
attempt" — about a plan, for work it had not started. A synthesised verdict from a call that
never judged anything is deliberately *not* recorded, or a retry would have to account for
"reviewer did not return a usable verdict" as its own prior finding.

A thread checkpointed before either key existed falls back to what the graph read then, so a run
resumed across the upgrade keeps behaving as it did rather than losing a round's accounting.

---

## 30. The re-review clause keys on the reviewer's own history, not on the round number

**Context.** Decision 26 put iterations on the *loop*, keyed by the producer. Decision 5's
convergence clause — no new non-blocking issues, no new blocking issue unless the revision
introduced it — was keyed on `iteration > 1`, written when a loop had exactly one reviewer and
the two were the same question.

**Choice.** The prompts branch on `reviewed_before`: has *this* stage judged this loop before.

**Consequence.** They are not the same question the moment a producer has two reviewers. The
first can reject at round 1, sending work back before the second ever runs; the second then first
sees the work at round 2 and, keyed on the round, was told not to raise anything new on the only
look it gets. A security pass that cannot raise a security issue is worse than no security pass,
because the verdict says approved.

---

## 31. A failed call nothing can absorb pauses and asks

**Context.** Decision 10 makes a failed call cost one loop iteration: the reviewer turns it into
a rejecting verdict. That works because something downstream converts the failure into feedback.
Nothing reviews a reviewer — validation forbids it — so a failed *review* call synthesised a
verdict reading "reviewer did not return a usable verdict" and sent it to the producer as a
blocking item to fix. A full producer round then went on re-deriving work nobody had found fault
with, against feedback nobody could act on.

**Choice.** One rule: a failed call at a stage no other stage reviews pauses at `killed_stage`
with `reason: "failed"` and the same retry / skip / abort. That is the rule a producer with no
reviewer already followed; it now covers reviewers, which is every other case it can apply to.

**Consequence.** `retry` re-runs the reviewer, which is what the situation calls for — the
artifact it never judged is still on disk and still current — instead of paying an implementer to
rewrite it. Decision 10 is unchanged where it applies. The cost is that an unattended run now
stops on a reviewer that timed out, rather than grinding through a wasted round; it stops
*visibly*, in the pane that exists to be answered, which is the trade this project keeps making.

---

## 32. Claude runs under `stream-json`, and `reduce_output` is the seam

**Context.** The follow-up #17 recorded. `claude -p` writes its whole answer in one flush at
exit, so the invocation pane showed nothing for the length of a call and then everything — the
one thing a live UI exists to avoid, at exactly the moment someone is watching.

**Choice.** `--output-format stream-json --verbose` (the CLI refuses `--print` with the former
without the latter), plus `BaseRunner.reduce_output(stdout) -> (text, error)`, which defaults to
the identity and which the Claude runner overrides.

**Consequence.** The log becomes a transcript, and the artifact must not. A reviewer handed the
transcript would review a screenful of tool calls instead of the report, so every caller reads
`RunnerResult.answer` and the reduction happens once, in the runner. `text is None` means nobody
reduced anything and reads back as `raw_stdout`; an empty *string* is a real answer of nothing —
what a transcript cut off before the agent spoke reduces to — and collapsing the two would
resurrect the transcript as the artifact in precisely that case.

The error half of the tuple is not symmetry. A Claude session can end unhappily — a hit turn
limit, a refused tool — and still exit 0, and the exit code was the only other thing checked, so
that failure would have been saved as an answer.

Output that is not a transcript is returned untouched, which is what keeps a spec pointed at an
older CLI, and every test that scripts plain stdout, working. Verified against claude 2.1.220 end
to end, not reasoned about: transcript in the log, answer in the artifact, verdict parsed from
the answer.
