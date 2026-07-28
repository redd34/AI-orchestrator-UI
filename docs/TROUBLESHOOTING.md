# Troubleshooting

Symptom-first. When a run misbehaves, start with the artifact trail — it usually tells you
exactly which component to look at.

---

## First move: read the artifacts in order

Every run leaves a versioned trail:

```
runs/<run_id>/<item_id>/
  investigate.v1.md         →  investigation_review.v1.json
  investigate.v2.md         →  investigation_review.v2.json
  implement.v1.md
  implement.diff.v1.patch   →  code_review.v1.json
  worktree/
```

Artifacts are named after the **stage id**, so a custom pipeline's names are the ones you gave
it. Those above are the default pipeline's; `orchestra show RUN_ID`, or the chip strip in the
web UI, tells you a run's actual stage order.

Read them **in pipeline order** and stop at the first one that looks wrong. Whichever artifact
stops matching its contract identifies the component at fault:

| First bad artifact | Look at |
|---|---|
| a producer's `<stage>.vN.md` missing or empty | that stage's runner, or the CLI itself (auth, timeout) |
| a producer's `<stage>.vN.md` present but vague | `prompts/<role>.md`, and the stage's `instruction` |
| a reviewer's `<stage>.vN.json` missing | the reviewer runner |
| a reviewer's `<stage>.vN.json` present but nonsense | `prompts/<role>.md`, and whether the stage really has a `reviews` target |
| `<stage>.diff.vN.patch` empty | the stage did nothing, `writes` is false, its sandbox is read-only, or `capture_diff` |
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

This is not fatal by design. From a *producer* a reviewer converts it into a rejecting verdict,
so it costs one loop iteration rather than the run. From a *reviewer* — nothing reviews a
reviewer — the item pauses with retry / skip / abort instead, because the verdict it would
produce ("reviewer did not return a usable verdict") would be sent to a producer that did nothing
wrong, and cost a full round.

### The kill button does nothing, or a timeout never fires

The agent process is dead and the call still has not returned, sometimes for many multiples of
its timeout. A 3s timeout was measured hanging past 45s.

An agent CLI spawns helpers — MCP servers, language servers, node daemons — and they inherit its
stdout. Reading that pipe to EOF waits for the *last* holder of the write end, not for the agent.
`BaseRunner.run` therefore waits on `proc.wait(timeout=…)` and joins the reader threads with a
bound (`_DRAIN_GRACE_S`, 10s), and a timeout kills the whole process group. If you see this
symptom, something is waiting on the pipe again — check that nothing iterates `proc.stdout` on
the calling thread.

The occasional cost of the fix is a lost trailing line of output when a descendant is still
writing at the grace deadline. That is the intended trade.

### Killing an agent took down the server, or the test suite

Symptom in the test suite is an unexplained exit 143 (SIGTERM). Signalling a process *group* is
only safe when the pid leads its own group; a pid this process did not spawn generally does not,
in which case its group is the server's own and `killpg` takes down everything.

`_terminate` (`server.py`) and `_kill_tree` (`runners/base.py`) both guard on
`os.getpgid(pid) == pid` and fall back to signalling the single pid. Agents are spawned with
`start_new_session=True` precisely so that guard passes for them. Anything that calls `killpg`
without that check is the bug.

### An `xhigh` reviewer dies at 600 seconds

`EFFORT_TIMEOUTS` maps `xhigh` to 1200s, and the runner picks
`spec.timeout_s or EFFORT_TIMEOUTS[spec.effort]`. `AgentSpec.timeout_s` therefore defaults to
`None`. A concrete default there is truthy and makes the whole effort table unreachable — which
is what used to happen, silently, to every reviewer in `DEFAULT_AGENT_SPECS`.

If a role is timing out at a number that matches no effort in the table, something set
`timeout_s` explicitly — a launch form, a config file, or an `--agent-specs` file.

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

Read a reviewer's `v1 → v2 → v3` verdicts side by side and ask **whether the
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

That last sentence is only true for work that was **committed**, and the only thing that commits
is `finalize`, via `workspace.commit_worktree`. An item that never reached `finalize` — aborted,
blocked, still mid-loop — has its change as uncommitted worktree state and nothing else, so
deleting the worktree deletes the work. `orchestra rm` on such a run is not recoverable from the
branch. Use `--keep-branch` if you want the branch, but do not expect it to carry uncommitted
work.

### A stray index change in a worktree

`capture_diff` runs `git add -A` — the only way to include untracked files in a diff. Harmless on
disposable worktrees, but worth knowing if you inspect the index.

### `orchestra rm` says "cannot delete branch 'x' used by worktree at …"

The worktree directory is gone but the *target repo* still has a registration for it, marked
`prunable` by `git worktree list`. Git refuses to delete a branch it believes is checked out
somewhere, so the branch delete fails even though nothing is checked out anywhere.

This is why `purge_item` goes through `remove_worktree` — which runs `git worktree prune` —
before `git branch -D`, and why both run before `shutil.rmtree` of the run directory. If you see
this message, something deleted the directory out from under git first: a hand-run `rm -rf`, or
a reordered cleanup. Recover with `git worktree prune` in the target repo, then re-run
`orchestra rm`; it is safe over partial state, and reports "no worktree at …" for what has
already gone.

`rm` never raises on this — it prints what it could not do and carries on, because the
alternative is a half-deleted run no one can name.

---

## Driving a run

### `run <id> is already being driven by pid N`, or the resume button 409s

Working as intended. Exactly one process may drive a run: `run` and `resume` hold an
`fcntl.flock` on `runs/<id>/run.lock` for the length of a pass, and the server's `/resume`,
`/reset` and `DELETE` refuse while it is held. Two concurrent passes were measured producing
duplicate agent calls and two `implement` agents writing the same git worktree.

A pass runs for as long as its agents do, which can be an hour. Wait for it, or stop the pid the
message names.

If you get this and nothing is actually running, the lock is genuinely held by a live process —
the kernel releases an flock the instant its holder dies, crash included, so a stale lock is not
a thing that happens. Check the named pid; a leftover `run.pid` with no lock behind it is normal
after a crash and blocks nothing.

The UI disables the pending buttons while a run is alive for a related reason: `/pending` reads
results that only commit when a pass *ends*, so a stale "waiting for you" row stays on screen for
the whole duration of a resume. The 409 is the backstop for the double-click that beats the poll.

### A run says `done` but produced nothing

Read the *item* rows, not the run row — and then check what `_run_status` actually said. Three
cases used to collapse into `done` and no longer do:

In precedence order, first match wins:

| Run status | Means |
|---|---|
| `empty` | no items at all — the item list was aborted, or the master decomposed the goal into nothing |
| `paused` | some item is waiting for a decision |
| `failed` | some item raised; see `failed_items` and the row's `error` |
| `done` | every item is terminal and at least one reached `finalize` |
| `aborted` | every item is terminal and every one of them aborted |
| `blocked` | something is neither terminal nor pending — usually a spent loop |

If you see `done` with an empty `<writer>.diff.v1.patch`, the pipeline ran and the writing
stage did nothing: read its `<writer>.v1.md` and the verdict that accepted it — a reviewer that approved an
empty change is a prompt problem, not a graph problem.

### An item fails, and every later pass re-reports the same failure without re-running it

Working as intended. A node that *raises* never commits its state update, so its iteration
counter never advances and `max_iterations` can never fire — an item that crashes deterministically
would otherwise be re-driven, and re-paid for, by every parent pass forever.
`RunState.failed_items` remembers it. Send that item any decision
(`orchestra resume RUN_ID --item ITEM_ID --decision retry`) to clear the entry and try again.

## Prompt changes aren't taking effect

Prompts are hot-read on every `render()`, so a saved edit applies to the *next* node execution —
no restart needed. If a change isn't landing:

- Check for a `<role>.<vendor>.md` file shadowing the generic one; `resolve_prompt_file` prefers
  the specific — and it prefers it *across the whole search path*, so a packaged
  `implement.claude.md` would beat your `implement.md` in an `ORCHESTRA_PROMPTS` directory.
- Check `ORCHESTRA_PROMPTS`. Directories on it are searched before the packaged prompts, per
  file, and `base.md` participates too — so an override you forgot about can shadow a file you
  are currently editing. `FileNotFoundError: no prompt file for role …` prints every directory
  it looked in.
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

---

## An item paused with "agent failed, nothing can absorb it"

Not a kill. A stage's call came back unusable — a crash, a timeout, a CLI that is not
authenticated — and no stage's `reviews` names it, so there is nothing to turn the failure into a
rejecting verdict and spend a round on. The item pauses rather than carrying the failure forward,
and offers **retry / skip / abort**.

Two stages reach this, and validation guarantees no third can:

- a **producer nobody reviews**. Read its artifact first — it contains `(no output — runner
  error: …)` with the actual reason — then `logs/<stage>.v<n>.log` for whatever the CLI printed.
  If you would rather this cost a round than stop the item, give the stage a reviewer.
- a **reviewer**, always, because a reviewer is never reviewed. `retry` re-runs the review; the
  artifact it never judged is still on disk and still current, so nothing upstream needs redoing.
  This is the common one in practice: reviewers run at `xhigh` and time out more than producers
  do.
