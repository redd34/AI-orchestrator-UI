# Architecture

How agent-orchestra actually works, as built. For *why* these choices were made, see
[`specs/2026-07-25-agent-orchestra-design.md`](specs/2026-07-25-agent-orchestra-design.md)
and [`DECISIONS.md`](DECISIONS.md).

---

## The mental model

A **work item** is a unit of software work. Each one is driven through two loops:

```
investigate  ⇄  investigation_review      until the plan is sound
implement    ⇄  code_review               until the change is sound
```

Both loops are mechanical: the reviewer returns a structured `Verdict`, and the loop exits
only when `approved and not blocking`. Human gates sit between the phases.

The point of the project is that **the agents doing this work are separate CLI processes from
different vendors.** Claude Code implements, Codex reviews. That separation is what makes the
review meaningful — Codex reads the artifact on disk cold, not Claude's summary of its own work.

---

## Three concepts, deliberately separate

| Concept | What it is | Where it lives |
|---|---|---|
| **Role** | `investigate`, `investigation_review`, `implement`, `code_review`. A prompt plus an output contract. Knows nothing about vendors. | `prompts/*.md` |
| **AgentSpec** | Which vendor/model/effort/sandbox fulfils a role *right now*. | Graph state — editable per run |
| **Runner** | Turns an AgentSpec + prompt + cwd into a subprocess and parses the result. | `runners/*.py` |

Recasting `code_review` from Claude to Codex is a state edit, not a code change:

```python
{"code_review": {"vendor": "codex", "model": "gpt-5.6-sol",
                 "effort": "xhigh", "sandbox": "read-only"}}
```

### The runner seam

`BaseRunner` owns everything shared — process spawning, timeouts, `stdin=DEVNULL`, JSON
extraction, error shaping. A vendor module implements **only** `build_argv()`. Adding a vendor
is one small file.

The seam exists because the CLIs are genuinely different:

| | native system prompt | read-only mode | effort |
|---|---|---|---|
| `claude -p` | ✅ `--system-prompt-file` | `--permission-mode plan` | `--effort` |
| `codex exec` | ❌ none — fold into positional prompt | `--sandbox read-only` | `--config model_reasoning_effort=` |

`render()` returns `{system, user}`; the Claude runner maps `system` to a file, and Codex
concatenates the two into one positional argument. One authored prompt, two transports.

**`run()` never raises on agent failure.** It returns `ok=False`, and the reviewer node turns
that into a rejecting verdict — so a failed call costs one loop iteration instead of killing
the run.

### Stopping an agent: wait on the process, signal the group

An agent CLI is not one process. It spawns MCP servers, language servers and node daemons, and
they inherit its stdout. Two consequences shape this code:

**Never wait on the pipe.** Reading stdout to EOF waits for the *last* holder of the write end,
which can outlive the agent by minutes or forever. `run()` waits on `proc.wait(timeout=…)` and
runs the readers on threads it joins with a bound (`_DRAIN_GRACE_S`), so a lingering descendant
costs at most a trailing line rather than the call. Before this, a 3s timeout was measured
hanging past 45s, and the UI's kill left the run wedged instead of pausing it.

**Signal the group, and only when the pid leads it.** Agents are spawned with
`start_new_session=True`, so an agent's pgid is its own pid and its group is exactly its own
tree. `_kill_tree` (timeouts, `runners/base.py`) and `_terminate` (the kill endpoint,
`server.py`) both check `os.getpgid(pid) == pid` before `killpg`, falling back to signalling the
single pid. That guard is load-bearing: a pid the orchestrator did *not* spawn is generally not a
group leader, its group is the server's own, and `killpg` on it takes down the server and every
run with it — it killed the test suite (exit 143) before the guard existed.

**Timeouts come from effort.** `spec.timeout_s or EFFORT_TIMEOUTS[spec.effort]`, so
`AgentSpec.timeout_s` defaults to `None`. A concrete default there is truthy and made the effort
table unreachable, which silently gave every `xhigh` reviewer 600s instead of 1200s.

---

## Two graphs

### Child graph — one work item (`work_item.py`)

```
setup_worktree
     │  (re-entry router: a replayed thread lands back where it was)
     ▼
┌─► investigate ──► investigation_review ─┐
│                                         │ not advancing, iter < max
└─────────────────────────────────────────┘
     │ advances                            │ iter >= max
     ▼                                     ▼
gate_investigation ⏸              exhausted_investigation ⏸
     │                                     │ accept / more / abort
     ▼                                     │
┌─► implement ──► code_review ─────────────┤
│                                          │
└──────────────────────────────────────────┘
     │ advances                  │ iter >= max
     ▼                           ▼
gate_final ⏸            exhausted_implementation ⏸
     │
     ▼
finalize
```

Each work item is **its own thread** with its own checkpoint history, so it is independently
resumable, forkable, killable and re-runnable. Gates never collide between items.

Two paths are not in the diagram. A **killed** agent routes to `killed_investigation` or
`killed_implementation` — interrupt nodes offering **retry / skip / abort** — instead of
looping. What distinguishes a kill from an ordinary failure is the pair of a `control.json`
marker in the item directory *and* a call that actually failed: the node consumes the marker
only on failure, so a timeout or a crash with no marker still costs one normal loop iteration,
and a marker left behind by an agent that finished anyway is harmless. Choosing `skip` at a
phase still honours whatever gate is configured for it. Separately, an item with
`skip_investigation` set enters at `implement` after `setup_worktree`: it never investigates,
and its investigation gate never fires.

### Parent graph — a run (`graph.py`)

```
START → router on start_at
          ├─ "goal"  → master_decompose   (LLM decomposes the goal)
          └─ "items" → load_items         (a list you supply, or WORK_ITEMS.md)
                          │
                    approve_items ⏸  (if "items" in gates)
                          │
                    spawn_children  → one child thread per item
                          │
                         END
```

Child thread ids are deterministic — `f"{run_id}::{item_id}"` — which is what makes
`spawn_children` safe to re-execute.

`spawn_children` catches a child's exception, records a `failed` row and remembers it in
`RunState.failed_items` (`item_id -> error`). Later passes skip a remembered item unless a
decision names it, which clears the entry and retries. Without that memory a crashed item is
re-driven — and re-paid for — by every subsequent parent pass forever: a node that *raises* never
commits its state update, so the child's iteration counter never advances and `max_iterations`
has no way to fire. `RunnerError` is deliberately re-raised rather than recorded, so a runaway
loop in a test does not hide behind a `failed` row.

`_run_status` turns the rows into the run's status. It distinguishes `empty` / `paused` /
`failed` / `done` / `aborted` / `blocked`, because three cases used to collapse into `done`:
`all([])` is True, so a run with no items reported success, and so did a run whose every item was
aborted.

---

## Four rules that are not optional

These come from how LangGraph actually behaves. They are the four ways this codebase breaks,
and every one of them has already caused a real bug here.

**1. `interrupt()` is always the first statement in its node.** Resuming re-runs the node from
the top, so anything before the interrupt executes again on every resume.

**2. Anything that can re-run must be idempotent.** When a subgraph interrupts, the *parent*
node re-executes too. Hence:
- `ensure_worktree` is check-before-create and prunes first — never a bare `git worktree add`
- every registry write is an upsert — never an `INSERT`
- `setup_worktree` seeds state with `state.get(...)`, so a replay does not reset the iteration
  counters and silently re-run the whole investigation *(this was a real bug)*

**3. Conditional edges OR `Command(goto=…)`, never both for the same node.** A static edge
alongside a `Command` goto executes *both* destinations.

**4. List fields written by parallel branches need a reducer** (`Annotated[list, operator.add]`).
Without one, the last write silently wins. `artifacts` and `results` both carry one.

---

## Data flow: artifacts on disk, paths in state

Two vendors cannot share memory, and each has its own context window. So every node writes a
file and state carries the **path**.

```
runs/<run_id>/
  run.lock                       flock held for the duration of a pass; the exclusion, as
                                 opposed to the advertisement
  run.pid                        pid of the process driving this run, removed when the pass
                                 ends; `cli.pid_alive()` is the liveness probe
  <item_id>/
    worktree/                    git worktree on branch orchestra/<run_id>/<item_id>
    investigation.v1.md          review.v1.json
    investigation.v2.md          review.v2.json      ← v1 is never overwritten
    implementation.v1.md         code_review.v1.json
    diff.v1.patch
    control.json                 a kill marker, naming the invocation it aimed at:
                                 {"action": "interrupt", "role", "iteration", "pid"}
    logs/
      implement.v1.log           the agent's stdout, teed as it arrives
      implement.v1.prompt.md     the exact rendered prompt
      implement.v1.meta.json     role, iteration, vendor, model, effort, sandbox, pid, argv,
                                 started_at, finished_at, exit_code
```

Versioning per iteration is what lets you read `v1 → v2 → v3` and see exactly where a loop
drifted. It is also what the web UI renders.

The `logs/` triplet is what makes a run watchable. `BaseRunner.run()` uses `Popen` and tees
stdout to the `.log` as it arrives; `.meta.json` is written **twice** — once on spawn with null
outcome fields, so a viewer knows a call is in flight and which pid to signal, and again on
exit with the exit code and timings. Those paths are built by string concatenation, never
`with_suffix()`: `Path("investigate.v1").with_suffix(".log")` is `investigate.log`, which would
fold every iteration into one file.

`run.pid` answers the question a log tail cannot: whether "no new output for five minutes"
means an agent is thinking or the driving process died.

### One driver per run: `run.lock`

`run.pid` advertises; `run.lock` enforces. `cli._pidfile` takes an
`fcntl.flock(LOCK_EX | LOCK_NB)` on `runs/<id>/run.lock` for the duration of a `run` or `resume`
pass, and a second pass exits non-zero with the holder's pid rather than proceeding. A plain
pidfile was not enough: two `orchestra resume` processes were observed driving one run, producing
duplicate agent calls and *two* `implement` agents writing the same git worktree.

`flock` rather than comparing pids because the kernel drops it when the holder dies, however it
dies — a crashed run leaves a stale `run.pid` and an *unlocked* `run.lock`, so the next pass just
takes it and nothing has to reap anything. `LOCK_NB` because the alternative is blocking behind
an agent that may run for an hour. `run.pid` stays, because flock exposes no owner and the UI's
liveness probe needs a pid to signal.

### Committing the work

`finalize` calls `workspace.commit_worktree` before marking the item done. Nothing else ever
commits: no prompt asks an agent to, so until this existed the branch tip stayed at `base_ref`
and the entire change lived as uncommitted worktree state — `git merge` was a no-op and
`remove_worktree`'s promise that the branch keeps the work recoverable was false in the normal
case. It is idempotent (a clean tree commits nothing and returns False) because `finalize`
re-runs on replay, and a commit failure logs a warning instead of failing the item: the change is
on disk and in the diff artifact either way, which beats a `failed` row.

Committing here rather than in a prompt keeps the orchestrator the only writer of history, the
same way it already owns branches and artifact paths — and `base.md` forbids agents destructive
git in the first place.

**Investigation and implementation iterations are tracked separately.** Conflating them pointed
the implementer at the *rejected* investigation after a two-round review *(also a real bug)*.

---

## Where state lives — two stores, on purpose

| Store | Answers | Authority |
|---|---|---|
| **Checkpointer** (SQLite) | "What happened in thread `t-002`?" Resume, fork, time-travel, interrupt/resume. | ✅ source of truth |
| **Run registry** (SQLite, `store.py`) | "Show every work item in run X and its status." A cross-thread query the checkpointer cannot serve. | projection only |

**The registry is a projection, not a second source of truth.** Nodes upsert to it on phase
transitions. If the two ever disagree, the checkpointer wins and the registry is rebuildable.
That rule is what stops two stores from becoming a consistency bug.

Consequence, learned the hard way: the registry must never reject a write the checkpointer
already accepted. `NOT NULL` columns broke partial upserts, because SQLite evaluates the
constraint before conflict resolution — so `upsert_run(run_id=…, status="done")` on a phase
transition raised `IntegrityError`. Validation belongs in `schemas.py`.

---

## The web server: an observer that spawns processes

`orchestra serve` (`server.py`) is FastAPI + uvicorn serving a no-build vanilla-JS page from
`static/`. It holds **no run state of its own**. Everything it shows it reads back off disk —
tailing log files, polling the run registry, reading the checkpointer — and everything it
changes it does by spawning a detached `orchestra run` or `orchestra resume`, exactly as a human
at a terminal would. Stopping the server therefore kills nothing, and a run can be driven from
the CLI and the page interchangeably.

| Endpoint | Does |
|---|---|
| `GET /` | The page |
| `GET /api/runs` | Every run and its status, from the registry |
| `GET /api/runs/{run_id}` | One run: its items, and the invocation tree discovered from disk |
| `GET /api/runs/{run_id}/pending` | What the run and its items are interrupted on |
| `GET /api/file?path=…` | One artifact's contents, jailed to `runs_root` |
| `GET /api/tail?path=…` | SSE live tail of a log file |
| `POST /api/runs` | Launch: writes `items.json` / `agent_specs.json`, spawns `orchestra run` |
| `POST /api/runs/{run_id}/resume` | Release a gate — spawns `orchestra resume`. **409** while a pass is running |
| `POST /api/runs/{run_id}/reset` | Spawns `orchestra reset --yes`. **409** while alive, **400** on a path escape |
| `DELETE /api/runs/{run_id}` | Spawns `orchestra rm --yes`. Same two guards |
| `POST /api/runs/{run_id}/items/{item_id}/kill` | Write `control.json`, then SIGTERM the agent |

Every spawned command carries `--runs-root`: the CLI's own default root is not necessarily the
one the server was pointed at, and on `reset` or `rm` getting that wrong is unrecoverable.
`rm`'s launch log goes to `runs/rm.log`, not `runs/<id>/launch.log`, because `rm` deletes that
directory and recreating it would leave the run showing as `starting` forever.

The kill endpoint writes the marker **before** the signal. That order is what guarantees the
node classifies the death as deliberate rather than as a timeout when it observes the failed
call. The marker names the invocation it aimed at (`role`, `iteration`, `pid`), and
`_consume_control` ignores — and removes — a marker naming a different one. Without that scoping,
a kill whose agent happened to finish first left a marker lying in wait to dress up some later,
unrelated failure as a deliberate kill. An unscoped marker (hand-written, or from an older
server) is still honoured.

Three things stop the 2s poll from being wasteful. `/pending` keeps one compiled graph for the
server's lifetime instead of rebuilding it per request — compiling was 77% of a 21.9ms request;
25.4ms → 1.15ms — cached against the checkpoint db's **inode**, so a db deleted and recreated
underneath is not served from a connection to the dead file. Parsed `meta.json` is memoised on
`(path, mtime_ns, size)`, which is what makes skipping the re-parse safe rather than merely fast.
And `GET /api/runs/{id}` carries an ETag over the registry timestamps, liveness and the newest
meta mtime — deliberately *not* the logs, whose every append would bust it, and whose bytes reach
the browser over `/api/tail` — so an unchanged ~21KB body becomes a 304.

The invocation tree is discovered from the `logs/` directory rather than derived from a known
pipeline shape, so it assumes nothing about which roles exist. The launch form is the one place
that still names the default four roles.

It binds `127.0.0.1`, is single-user and has no authentication. Do not expose it.

---

## Isolation

One **git worktree per work item**, on branch `orchestra/<run_id>/<item_id>`. The orchestrator
creates them itself rather than using a vendor's own worktree flag, so every vendor behaves
identically. Your working tree is never touched.

Only the `implement` role gets write access. Everything else runs read-only
(`--sandbox read-only` / `--permission-mode plan`).

---

## Prompts

Three layers concatenated into `PromptBundle.system`:

1. `base.md` — house rules every agent gets
2. `<role>.md` — the role
3. `prompt_overrides[role]` from state — a per-run tweak, editable in Studio

Output contracts are appended **programmatically from `schemas.py`**, never hand-written into
the markdown, so they cannot drift from the `Verdict` model. A test iterates
`Verdict.model_fields` to enforce that.

Files are **hot-read on every render**, so a prompt can be edited between loop iterations while
`langgraph dev` stays up. `resolve_prompt_file` prefers `<role>.<vendor>.md` when present,
falling back to `<role>.md` — the hook exists; no vendor-specific files ship.

### The prompt search path

`ORCHESTRA_PROMPTS` is a `PATH`-style list of directories searched *before* the ones packaged
with `orchestra`. Without it the only way to change a prompt is to edit the installed package,
which the next `pip install --upgrade` overwrites — unacceptable for the thing that is actually
the product (DECISIONS #9).

Resolution is per **file**, not per directory: overriding `implement.md` alone leaves the other
four resolving to the packaged copies. Each *candidate name* is tried across the whole path
before the next, so a user's `implement.claude.md` beats the packaged `implement.claude.md`, and
both beat any `implement.md`. `base.md` follows the same path — the house rules are replaceable
wholesale, not merely appendable, which is what `prompt_overrides` already offered.

The path is read per call, never cached, for the same reason the files are.

### What the prompt hands an agent

A rejected investigator is told the path of its **previous** report
(`paths.prior_investigation`, empty on round 1) and asked to revise it. Every rejection round
used to re-read the repository cold — the single largest token line-item in the system —
because `investigate.md` said "revise the existing investigation" without naming a file, `_ctx`
supplied a path that did not exist yet, and `base.md` forbade reading under `runs/` at all.
`base.md` now permits exactly the paths the prompt names: your output path, and any prior
artifact it hands you.

### Why the review loop converges

The classic failure of a review loop is a reviewer finding a *fresh* crop of nitpicks every
round: each iteration looks like progress and it never terminates. Three things prevent it:

- `Verdict.resolved_from_prior` forces the reviewer to account for **every** prior blocking
  item by name — an obsolete one is `n/a` with a reason, never silently dropped.
- From iteration 2, the prompts forbid raising new non-blocking issues, and new blocking issues
  only if the revision introduced them.
- Re-review prompts say to check the current code, not the author's summary of it.

---

## Module map

| Module | Responsibility | Status |
|---|---|---|
| `schemas.py` | Every shared type. The contract. | ✅ |
| `runners/base.py` | `BaseRunner`, JSON extraction, `StubRunner` | ✅ |
| `runners/codex.py`, `runners/claude_code.py` | Per-vendor argv | ✅ |
| `runners/cursor.py` | Per-vendor argv for `cursor-agent` | ⚠️ unverified |
| `workspace.py` | Worktree lifecycle, diff capture, commit, reset, purge | ✅ |
| `store.py` | Run registry (upsert-only, plus `delete_run`) | ✅ |
| `prompts/` | Role prompts + Jinja loader + `ORCHESTRA_PROMPTS` search path | ✅ |
| `config.py` | `orchestra.toml` / `~/.orchestra/config.toml`: layering and validation only | ✅ |
| `work_item.py` | Child graph: the two loops | ✅ |
| `graph.py` | Parent graph: router, master, spawn | ✅ |
| `cli.py` | `orchestra run / runs / show / resume / reset / rm / serve` | ✅ |
| `server.py` | `orchestra serve`: HTTP + SSE over the runs directory | ✅ |
| `static/` | `index.html`, `app.css`, `app.js` — the page, no build step | ✅ |
| `studio.py` | Zero-parameter graph factories for `langgraph dev` | ✅ |
| `langgraph.json` | Studio wiring | ✅ |

`config.py` deliberately validates nothing about agent specs — that is `AgentSpec`'s job, and
the CLI already runs every merged spec through it so a typo fails at the command rather than
five minutes into a run. It decides only *which* values are in play. It does allow a
`defaults.repo` key that no command currently reads; `--repo` is still required.

`studio.py` exists because the API server classifies a graph factory by counting its
*parameters* and ignoring defaults, accepting only 0, 1 or 2. The builders take three
(`checkpointer`, `runner_factory`, `store`), so pointing `langgraph.json` at them directly
fails at startup. Wrapping was preferred over collapsing signatures that every other module
and test already depends on.

`runners/cursor.py` is written and registered in `RUNNERS`, but its flags have never been run
against a real `cursor-agent` binary, so it is implemented, not working. Deferred by design:
real parallelism *within* a run (`spawn_children` still runs items serially; parallelism is
across runs, one detached process each), and auth on the server.

---

## Testing

**Graph tests never spawn a real agent.** `StubRunner` returns scripted responses in order,
raises when exhausted (which usefully means "the graph looped more than the test expected"), and
records `.calls` so a test can assert *which role ran with which prompt*.

Tests that hit real CLIs are marked `@pytest.mark.slow` and excluded from the default run:

```bash
uv run pytest           # fast, deterministic, no CLI calls
uv run pytest -m slow   # real Claude and Codex invocations
```

Worktree and registry tests use real temporary git repos and real SQLite files — no mocks.
Mocking either would have hidden every idempotency bug found so far.
