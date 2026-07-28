# Architecture

How agent-orchestra actually works, as built. For *why* these choices were made, see
[`specs/2026-07-25-agent-orchestra-design.md`](specs/2026-07-25-agent-orchestra-design.md)
and [`DECISIONS.md`](DECISIONS.md).

---

## The mental model

A **work item** is a unit of software work, and a **pipeline** is the ordered list of stages
it is driven through. The pipeline is data, not topology:

```
pipeline = [stage, stage, stage, …]      run in order
stage.reviews = "<earlier stage id>"     makes it a reviewer of that stage
                                         rejection → back to that stage; approval → carry on
```

The four-role shape the project started with is exactly `pipeline.default_pipeline()`:

```
investigate  ⇄  investigation_review      until the plan is sound
implement    ⇄  code_review               until the change is sound
```

Nothing downstream special-cases it. A pipeline of six stages across three vendors takes the
same code path, which is the whole design: there is one node that calls an agent, and which
agent, on which prompt, asked for what, and where the item goes next are all read out of the
stage.

Review loops are mechanical: the reviewer returns a structured `Verdict`, and the loop exits
only when `approved and not blocking`. Human gates are stage properties, armed per run.

The point of the project is that **the agents doing this work are separate CLI processes from
different vendors.** Claude Code implements, Codex reviews. That separation is what makes the
review meaningful — Codex reads the artifact on disk cold, not Claude's summary of its own work.

---

## Four concepts, deliberately separate

| Concept | What it is | Where it lives |
|---|---|---|
| **Role** | A prompt file. `investigate`, `investigation_review`, `implement`, `code_review` ship; `ORCHESTRA_PROMPTS` adds yours. Knows nothing about vendors. | `prompts/*.md` |
| **AgentSpec** | Which vendor/model/effort/sandbox fulfils a stage. | Inside the stage |
| **Stage** | One step: an id, a role, an agent, an `instruction`, optionally what it `reviews` and a `gate`. | `schemas.py`, graph state |
| **Runner** | Turns an AgentSpec + prompt + cwd into a subprocess and parses the result. | `runners/*.py` |

Recasting `code_review` from Claude to Codex is a state edit, not a code change — either
through `agent_specs`, which the default pipeline is built from:

```python
{"code_review": {"vendor": "codex", "model": "gpt-5.6-sol",
                 "effort": "xhigh", "sandbox": "read-only"}}
```

…or by writing the stage directly, which is also how you ask it for a *part* of the job:

```python
{"id": "security_review", "role": "code_review", "reviews": "implement",
 "gate": "final", "agent": {"vendor": "cursor", "effort": "xhigh"},
 "instruction": "Security and data handling only. Block only on something exploitable."}
```

### Pipeline resolution and validation (`pipeline.py`)

`pipeline.py` is pure — no LangGraph, no subprocesses, no filesystem. Every question about
*shape* is a question about a list, and keeping them here is what makes them testable without
compiling a graph.

Resolution, most specific first: **the item's own pipeline → the run's → the default built
from `agent_specs`**. It happens **once**, in the parent, on an item's first pass, and the
result is stored on the child's thread: the cursor indexes the list the item started with, so
a pipeline edited between passes must not change what a half-finished item is doing.

Validation runs at the command, at the launch form, and on every keystroke in the builder.
Each rule is a mistake that would otherwise cost a real agent call before showing itself:

- a reviewer pointed **forwards** would send work back to a stage that has not run — it never
  converges
- a **duplicate id** makes two stages overwrite each other's artifacts
- a reviewer **of a reviewer** has no producer to send work back to
- a **writer under `read-only`** cannot create a file: an empty diff, and a reviewer rejecting
  every round for work that never happened
- a **role with no prompt file** dies on its first call

There is deliberately no "at least one producer" rule: the four above already guarantee one,
so a fifth check would be an unreachable branch. `tests/test_pipeline.py` pins that reasoning
instead of the branch.

`default_pipeline` is the one place that *upgrades* a sandbox rather than rejecting it.
Staffing a role replaces its whole spec — `{"implement": {"vendor": "codex"}}` from the launch
form carries no sandbox at all — and `writes` there is orchestra's own claim about the stage,
so orchestra owns the sandbox that makes it true. In an authored pipeline the sandbox is a
field you set, and the contradiction is an error.

### Iterations belong to a loop, not a stage

The counter is keyed by the **producer's** id; a reviewer reads its target's counter rather
than owning one. That is what pairs `implement.v2.md` with `code_review.v2.json`, what makes
two reviewers of one producer share a round, and why granting `more` at an exhausted loop
raises one number. The grant lands in `extra_iterations`, keyed the same way, so the parent
re-sending the run's `max_iterations` can never silently revoke it.

### The runner seam

`BaseRunner` owns everything shared — process spawning, timeouts, `stdin=DEVNULL`, JSON
extraction, error shaping. A vendor module implements **only** `build_argv()`. Adding a vendor
is one small file.

The seam exists because the CLIs are genuinely different:

| | native system prompt | read-only mode | effort | watchable output |
|---|---|---|---|---|
| `claude -p` | ✅ `--system-prompt-file` | `--permission-mode plan` | `--effort` | `--output-format stream-json --verbose` |
| `codex exec` | ❌ none — fold into positional prompt | `--sandbox read-only` | `--config model_reasoning_effort=` | ✅ by default |

`render()` returns `{system, user}`; the Claude runner maps `system` to a file, and Codex
concatenates the two into one positional argument. One authored prompt, two transports.

**`reduce_output` is the second half of that seam.** Plain `claude -p` writes its whole answer
in one flush at exit, so a live tail shows nothing for the length of a call and then everything;
`stream-json` writes one JSON event per line as the agent works, which is what makes a run
followable. But the artifact the next agent reads has to be the *answer*, not the log of how it
was reached — a reviewer handed a transcript would review a screenful of tool calls. So
`BaseRunner.reduce_output(stdout) -> (text, error)` splits the two, defaults to the identity,
and `RunnerResult.answer` is what every caller reads. `text is None` means nobody reduced
anything and reads back as `raw_stdout`; an empty *string* is a real answer of nothing, which is
what a transcript cut off before the agent spoke reduces to, and the two must stay
distinguishable or that case would resurrect the transcript as the artifact.

The error half exists because a Claude session can end unhappily — a hit turn limit, a refused
tool — and still exit 0. The exit code is the only other thing checked, so without the flag that
failure would be saved as an answer.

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

Six nodes, regardless of how many stages the pipeline has:

```
setup_worktree ──► run_stage ◄──────────────────┐
   (re-entry:        │  │  │  │                 │
    a replayed       │  │  │  └─► gate ⏸ ───────┤  approve → next stage
    thread lands     │  │  │                    │
    back where       │  │  └────► exhausted ⏸ ──┤  more → the producer
    it was)          │  │                       │  accept → past the whole loop
                     │  └───────► killed ⏸ ─────┘  retry → this stage
                     │                              skip → past the whole loop
                     └──► finalize ──► END
```

`run_stage` is the only node that spends money. It reads `pipeline[cursor]`, calls that
stage's agent, writes the artifact its kind implies (a `Verdict` for a reviewer, a report for a
producer, plus a captured diff for a writer), and then decides where the item goes:

| Situation | Goes to |
|---|---|
| the call failed *and* a kill marker named it | `killed` |
| the call failed and **no stage reviews this one** | `killed`, reason `failed` |
| a reviewer rejected, rounds left | the stage it `reviews` |
| a reviewer rejected, rounds spent | `exhausted` |
| otherwise, and this stage's gate is armed | `gate` |
| otherwise | the next stage, or `finalize` |

**Routers cannot write state**, so every node computes where it is going, stores it in
`next_node` (with `cursor`), and the router reads it back. That is not only plumbing: it makes
re-entry after a replay the same lookup. The previous version reconstructed the position from
four counters and got it wrong twice — and got it wrong a third time here, until the corrected
version resumed at the *reviewer* holding an unjudged report rather than re-paying for the
report it already had.

Each work item is **its own thread** with its own checkpoint history, so it is independently
resumable, forkable, killable and re-runnable. Gates never collide between items.

**"Past the whole loop" is load-bearing.** `skip` at a killed stage, and `accept` at an
exhausted one, both move past every stage of that producer's loop — not merely past the stage
that happened to be running, which drops the item straight back into the reviewer it was just
released from, reviewing an artifact that was never rewritten. `skip` still honours the gate at
the end of that loop; `accept` deliberately does not, because the human deciding here would
only be asked the same question again.

What distinguishes a kill from an ordinary failure is the pair of a `control.json` marker in
the item directory *and* a call that actually failed: the node consumes the marker only on
failure, so a timeout or a crash with no marker still costs one normal loop iteration, and a
marker left behind by an agent that finished anyway is harmless. The marker is scoped to the
**stage**, because a pipeline may run one role twice and `role` stopped identifying an
invocation then; an unscoped marker, or one naming only a role, is still honoured.

**The `killed` pause has a second cause, and says which.** A failed call is normally absorbed by
the reviewer turning it into a rejecting verdict — which costs one round and nothing else. A
stage that *no stage reviews* has nothing to do that, so it pauses too, with `reason: "failed"`
rather than `"killed"` and the same retry / skip / abort. One rule covers two shapes, because
validation forbids reviewing a reviewer:

- a **producer nothing reviews** — without the pause the item advances on an artifact reading
  `(no output — runner error: …)`, reaches `finalize`, and reports `done`, the exact class of bug
  `_run_status` exists to prevent;
- a **reviewer**, always — the verdict it would otherwise synthesise reads "reviewer did not
  return a usable verdict", and that reaches the *producer* as a blocking item to fix. A whole
  producer round then goes on re-deriving work nobody found fault with, against feedback nobody
  can act on. `retry` re-runs the reviewer, which is what the situation actually calls for: the
  artifact it never judged is still on disk and still current.

Decision 10 is unchanged where it applies — a failed *producer* call that a reviewer can absorb
still costs one loop iteration and nothing else.

`skip_investigation` on an item is now shorthand: the default pipeline with its two
investigation stages dropped.

**The recursion limit is computed from the pipeline** (`pipeline.recursion_limit`, applied by
the parent). LangGraph's default is 25 super-steps, which four stages at three rounds fits
inside only just. A six-stage pipeline at five rounds does not, and it would have died with
`GraphRecursionError` — recorded as a *failed* item — instead of pausing at the exhausted-loop
gate that exists to ask about exactly that.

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
  pipeline.json                  the stage list the web UI launched with, kept beside the
                                 artifacts it produced
  <item_id>/
    worktree/                    git worktree on branch orchestra/<run_id>/<item_id>
    investigate.v1.md            investigation_review.v1.json
    investigate.v2.md            investigation_review.v2.json   ← v1 is never overwritten
    implement.v1.md              code_review.v1.json
    implement.diff.v1.patch
    control.json                 a kill marker, naming the invocation it aimed at:
                                 {"action": "interrupt", "stage", "role", "iteration", "pid"}
    logs/
      implement.v1.log           the agent's stdout, teed as it arrives
      implement.v1.prompt.md     the exact rendered prompt
      implement.v1.meta.json     stage, role, reviews, iteration, vendor, model, effort,
                                 sandbox, pid, argv, started_at, finished_at, exit_code
```

Every name is the **stage id**, not the role. A pipeline may run `implement` twice with
different briefs (`write_tests`, then `implement`), so a role-named artifact would have one
stage overwriting the other's, and `(role, iteration)` stopped being a unique key for anything
— including the UI's artifact lookup, which now matches on stage.

Versioning per iteration is what lets you read `v1 → v2 → v3` and see exactly where a loop
drifted. It is also what the web UI renders. The version is the *loop's*: a reviewer shares the
counter of the stage it reviews.

The `logs/` triplet is what makes a run watchable. `BaseRunner.run()` uses `Popen` and tees
stdout to the `.log` as it arrives; `.meta.json` is written **twice** — once on spawn with null
outcome fields, so a viewer knows a call is in flight and which pid to signal, and again on
exit with the exit code and timings. For Claude the `.log` holds the stream-json transcript
rather than the answer — the answer is the artifact beside it, and the page renders the
transcript as a session. Those paths are built by string concatenation, never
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
| `GET /api/vocabulary` | Vendors, efforts, sandboxes, roles, gates, templates, the default pipeline — read off the `Literal`s in `schemas.py` |
| `POST /api/pipeline/validate` | Check a pipeline without launching. Called per keystroke by the builder, so a broken one is a 200 with `ok: false`, never a 500 |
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
pipeline shape, so it assumes nothing about which stages exist.

### Following a session

The session pane renders the tailed log a line per event: the agent's text as it says it,
`▸ Tool path` for what it runs, `⤷` for what came back, and a closing line with the duration and
the cost. Events are matched by name and anything unrecognised is **dropped** rather than the
reverse — a single `commands_changed` event is a screenful of skill descriptions, and these CLIs
gain event types regularly. The `raw` toggle is the escape hatch, so nothing is unreachable,
only quiet; output that is not a transcript at all — `codex exec`, a launch log — falls through
and is printed verbatim.

A tail arrives in whatever chunks the reader happens to produce, so the partial line at the end
of one is held back rather than parsed as two broken halves. `eof` flushes it, because the last
line of a finished log has no newline after it.

**Follow live**, on by default, opens whatever is running, so watching a run costs no clicks.
Clicking an invocation turns it off: it means "I want to look at this one", and the next poll
would otherwise drag you back two seconds later. Re-selecting the invocation already being
watched is skipped, or the tail would restart from byte 0 and replay the whole session.

The launch form used to be the one place that named the default four roles. It now holds no
vocabulary of its own at all: vendors, efforts, sandboxes, roles, gate names and templates all
come from `/api/vocabulary`, which reads them off the `Literal`s in `schemas.py`. A second copy
in the page is a copy that goes stale the moment a vendor is added, which is precisely what the
old form did.

In the builder, `state.stages` is the single source of truth rather than the DOM. Reordering a
stage has to carry its instruction, its staffing and its `reviews` target with it, and reading
those back out of inputs at submit time is how that goes wrong. Handlers therefore *ask* for a
re-render rather than doing one: replacing the stage list blurs whatever input the user is in,
and a blur can re-enter the `change` handler that asked — which throws inside `replaceChildren`.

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

And one in `PromptBundle.user`, after the role's task section and **before** the output
contract: the stage's `instruction`. It goes there rather than into the system prompt because
it is task-specific rather than a house rule, and because the end of the user message is the
last thing an agent reads before it starts — the one place a specific ask cannot get buried
under two screens of rules. It is templated like everything else, so an instruction can name
`{{ paths.out }}` or `{{ item.title }}`.

Output contracts are appended **programmatically from `schemas.py`**, never hand-written into
the markdown, so they cannot drift from the `Verdict` model. A test iterates
`Verdict.model_fields` to enforce that.

Which contract a stage gets is decided by its `reviews` field, passed to `render` as
`reviewer=`. It defaults to "is this one of the two packaged review roles", which is how the
four shipped roles have always behaved — but a stage answering from its own configuration is
what lets a `security_review.md` of your own get the `Verdict` contract without this module
keeping a list of every role anybody might invent.

### What the prompt context names

`_ctx` builds `paths` for the stage that is running. Two entries are *named* rather than
positional, because the packaged prompts ask for "the plan" and "the change under review", and
in a custom pipeline those are whichever stages produced them:

| Key | Is |
|---|---|
| `paths.out` | where this stage's output will be saved |
| `paths.prior` | this stage's own previous artifact, so a rejected agent revises rather than re-deriving. Empty on round 1, and empty when the file was never written — a second reviewer first runs at whatever round the first one let through, and naming a file that does not exist sends an agent hunting for it |
| `paths.investigation` | the newest artifact of the newest `investigate`-role stage, or `""` |
| `paths.diff` | the newest captured diff |
| `paths.inputs` | the general form: every stage's newest artifact, keyed by stage id |
| `reviewed_before` | whether *this* stage has judged this loop before. Not the same question as "is this round 2" — see below |

`implement.md` and `code_review.md` branch on `paths.investigation` being empty, which is what a
pipeline with no investigation stage produces — rather than pointing an agent at a file that was
never going to exist.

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
- Once a reviewer has judged this loop before, the prompts forbid raising new non-blocking
  issues, and new blocking issues only if the revision introduced them.
- Re-review prompts say to check the current code, not the author's summary of it.

### A verdict belongs to the reviewer that wrote it, and to the loop that produced it

State keeps `verdicts: {reviewer stage id -> its newest verdict}` alongside `last_verdict` and
the `last_verdict_stage` that wrote it, and `_prior_verdict` reads whichever applies:

- a **reviewer** answers its own previous verdict. Two reviewers of one producer share a round
  but not a blocking list, and `resolved_from_prior` demands an entry for every prior item by
  name — so one slot for both made the correctness reviewer account for the security reviewer's
  findings, outside its brief and unjudgeable.
- a **producer** answers the reviewer that sent it back, and only a reviewer of its own loop.
  "Accept anyway" at an exhausted investigation loop otherwise leaves that rejection as the
  newest verdict, and the implementer opens on "a reviewer rejected your previous attempt" —
  about a plan, for work it has not started.

An *advancing* verdict is never passed on at all, because the prompts read `prior_verdict` as
"you were rejected".

The same distinction is why the re-review clause keys on `reviewed_before` rather than on the
round number. Iterations belong to the producer's loop, so the second reviewer of one producer
first runs at whatever round the first one let through — at iteration 2, on work it has never
seen. Keyed on the round, the clause that exists to stop a reviewer inventing new objections
instead silences it on the only look it gets.

A thread checkpointed before `verdicts` existed has neither key; both fall back to what the
graph read then, so a run resumed across the upgrade keeps behaving as it did.

---

## Module map

| Module | Responsibility | Status |
|---|---|---|
| `schemas.py` | Every shared type, `Stage` included. The contract. | ✅ |
| `pipeline.py` | Pipeline resolution, validation, naming, counters, routing rules. Pure. | ✅ |
| `templates.py` | The shipped pipeline templates, and the launch form's starting points | ✅ |
| `runners/base.py` | `BaseRunner`, JSON extraction, `StubRunner` | ✅ |
| `runners/codex.py`, `runners/claude_code.py` | Per-vendor argv | ✅ |
| `runners/cursor.py` | Per-vendor argv for `cursor-agent` | ⚠️ unverified |
| `workspace.py` | Worktree lifecycle, diff capture, commit, reset, purge | ✅ |
| `store.py` | Run registry (upsert-only, plus `delete_run`) | ✅ |
| `prompts/` | Role prompts + Jinja loader + `ORCHESTRA_PROMPTS` search path | ✅ |
| `config.py` | `orchestra.toml` / `~/.orchestra/config.toml`: layering and validation only | ✅ |
| `work_item.py` | Child graph: one generic stage executor and three pauses | ✅ |
| `graph.py` | Parent graph: router, master, spawn, per-item pipeline resolution | ✅ |
| `cli.py` | `orchestra run / runs / show / resume / reset / rm / pipelines / serve` | ✅ |
| `server.py` | `orchestra serve`: HTTP + SSE over the runs directory | ✅ |
| `static/` | `index.html`, `app.css`, `app.js` — the page and the builder, no build step | ✅ |
| `studio.py` | Zero-parameter graph factories for `langgraph dev` | ✅ |
| `langgraph.json` | Studio wiring | ✅ |

`pipeline.py` and `work_item.py` are split on a hard line: `pipeline.py` decides *what a list
of stages means* and `work_item.py` does the LangGraph. Anything that can be answered by
looking at the list belongs in the former, and is tested without compiling a graph.

Registry columns for the pipeline and the current stage are added by **`ALTER TABLE` as well as
`CREATE`**. `CREATE TABLE IF NOT EXISTS` is a no-op against a database that already has the
table, so without the ALTER every registry created before pipelines existed would fail on
`upsert_run(pipeline=…)` with "no such column".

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
