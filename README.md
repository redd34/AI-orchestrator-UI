# agent-orchestra

One screen for your coding agents. Claude Code, Codex and Cursor are interchangeable
processes behind a common runner seam, and **you decide the order they work in, per task,
and what each one is asked for.**

That order is a **pipeline**: a list of stages you write, not a shape baked into the code.

```
investigate(claude) → investigation_review(codex)⇄ → implement(claude) → code_review(codex)⇄
```

is the *default* pipeline, and nothing more special than that. So is this one, where the
same prompt is asked twice for two different parts of the job:

```
write_tests(claude)  "Write ONLY the failing tests. No production code."
implement(claude)    "The tests are the specification. Do not edit them."
code_review(codex)⇄  reviews implement
```

and so is this one, where two vendors each hold a veto over the same diff:

```
implement(claude)
correctness_review(codex)⇄   "Correctness and tests only."
security_review(cursor)⇄     "Security and data handling only."
```

A `⇄` stage is a **reviewer**: it names an earlier stage, is asked for a structured
`Verdict`, and a rejection sends the work back to that stage rather than forward. Any stage
can pause for you. Every stage picks its own vendor, model, effort and sandbox.

Build one in the web UI, or write the JSON — [Pipelines](#pipelines-the-order-is-yours).

## Setup

```bash
uv sync
claude --version && codex --version    # both CLIs must be on PATH and authenticated
```

## Run it from the terminal

```bash
# From a goal — a master agent decomposes it into work items
uv run orchestra run --repo ~/code/myproject --goal "improve retrieval recall"

# From a list you wrote yourself (WORK_ITEMS.md-style bullets)
uv run orchestra run --repo ~/code/myproject --items ~/code/myproject/WORK_ITEMS.md

# --items also takes a .json file: an array of work items. Use this when an item needs a
# per-item flag, which a markdown bullet cannot carry:
#   [{"title": "…", "description": "…", "skip_investigation": true}]
uv run orchestra run --repo ~/code/myproject --items ./items.json

uv run orchestra runs            # every run and its status
uv run orchestra show RUN_ID     # one run, item by item, and what each is waiting on
```

More options on `run`, mostly for callers that drive the CLI programmatically — the web UI
included:

- `--run-id ID` — use a caller-chosen run id instead of a generated one, so the caller knows
  where the artifacts will land before the process starts.
- `--agent-specs FILE` — a JSON object keyed by role (`{"implement": {"vendor": "codex", …}}`),
  merged over the defaults. A partial file is fine: every role you omit keeps its default
  runner.
- `--prompt-overrides FILE` — a flat JSON object of `{role: "extra prompt text"}`, appended to
  that role's system prompt for this run only. Anything nested is rejected at the command,
  because the loader concatenates the value straight into the prompt.
- `--pipeline NAME|FILE` — the stage list to drive every item through. See
  [Pipelines](#pipelines-the-order-is-yours).
- `--config FILE` — see [Configuration](#configuration).

A default run **pauses**: at the investigation gate and again at the final gate, per item. It
does not block waiting for you — it prints what is waiting and exits. Release a gate with:

```bash
uv run orchestra resume RUN_ID --item ITEM_ID --decision approve
```

Only one process may drive a run at a time. `run` and `resume` take an `flock` on
`runs/<id>/run.lock`; a second pass exits immediately with "already being driven by pid N"
rather than queueing behind an agent that may work for an hour.

## Pipelines: the order is yours

A pipeline is an ordered list of **stages**. Each stage says who runs, on which prompt, and
what you are asking that particular agent for:

| Field | Means |
|---|---|
| `id` | Names the stage. Its artifacts are `<id>.v1.md`, its logs `logs/<id>.v1.log`. Must be unique. |
| `role` | Which prompt file it runs — `investigate`, `investigation_review`, `implement`, `code_review`, or one of your own via `ORCHESTRA_PROMPTS`. |
| `agent` | `{vendor, model, effort, sandbox}`. This is where `claude` / `codex` / `cursor` is chosen. |
| `instruction` | **The specific part you are asking for.** Free text, reaching the agent as its own section immediately before the output contract. |
| `reviews` | An earlier stage id. Makes this a reviewer: it is asked for a `Verdict`, and a rejection returns to that stage. Omit for a producer. |
| `gate` | A gate name to pause at after this stage advances. It fires only if the run's `--gates` also lists the name. |
| `writes` | Whether the stage edits the worktree. A writer's diff is captured after it runs. |
| `max_iterations` | Overrides the run's value for this stage's loop only. |

### Start from a template

```bash
uv run orchestra pipelines              # every template, with its shape and its asks
uv run orchestra pipelines tdd          # one, as JSON, to edit
uv run orchestra pipelines tdd > mine.json
uv run orchestra run --repo . --goal "…" --pipeline mine.json
uv run orchestra run --repo . --goal "…" --pipeline quick      # or just name one
```

| Template | Shape |
|---|---|
| `standard` | The default: plan, review, build, review. |
| `quick` | `implement ⇄ code_review`. No plan, for work where a plan costs more than it saves. |
| `plan-only` | Stops at an approved plan. Decide whether the work is worth doing before paying for it. |
| `tdd` | Failing tests first, then an implementation told not to touch them. |
| `two-reviewers` | One diff, reviewed by two vendors with different briefs. Either can send it back. |
| `codex-builds` | The standard shape with the vendors swapped. |
| `cursor-builds` | Cursor implements. Its runner's flags are unverified — expect to fix them. |

### Or write one

```json
[
  {"id": "investigate", "role": "investigate",
   "agent": {"vendor": "claude", "effort": "high", "sandbox": "read-only"}},

  {"id": "plan_review", "role": "investigation_review", "reviews": "investigate",
   "gate": "investigation",
   "agent": {"vendor": "codex", "model": "gpt-5.6-sol", "effort": "xhigh", "sandbox": "read-only"},
   "instruction": "Check every file:line the plan cites actually says what it claims."},

  {"id": "implement", "role": "implement", "writes": true,
   "agent": {"vendor": "claude", "effort": "high", "sandbox": "workspace-write"}},

  {"id": "code_review", "role": "code_review", "reviews": "implement", "gate": "final",
   "agent": {"vendor": "codex", "model": "gpt-5.6-sol", "effort": "xhigh", "sandbox": "read-only"}}
]
```

A pipeline is checked **before anything is spawned** — at the command, at the launch form, and
as you type in the builder. A reviewer pointed at a stage that runs after it never converges;
a duplicate id makes two stages overwrite each other's artifacts; a writer under `read-only`
cannot create a file, so it produces an empty diff and a reviewer that rejects every round for
work that never happened. All of those are errors you get in a second, not five minutes and
one agent call later.

### A different pipeline per task

The reason the whole thing exists. `--items` takes JSON, and an item's own `pipeline` beats
the run's:

```json
[
  {"item_id": "bump", "title": "bump the pinned version",
   "pipeline": [{"id": "build", "role": "implement", "writes": true,
                 "agent": {"vendor": "claude", "sandbox": "workspace-write"}}]},

  {"item_id": "migration", "title": "move the store to postgres"}
]
```

One run: the version bump gets one stage, the migration gets the run's full pipeline. Item's
own → the run's → the default built from `agent_specs`.

A pipeline is resolved **once**, on an item's first pass, and stored on its thread. Editing a
pipeline between passes cannot change what a half-finished item is doing — its cursor indexes
the list it started with.

### Where the gate names live

The gate is on the **stage**; whether it fires is the **run's**. So one pipeline serves a
gated and an ungated run without being rewritten:

```bash
uv run orchestra run … --pipeline tdd --gates investigation,final   # pauses twice per item
uv run orchestra run … --pipeline tdd --gates ""                    # never pauses
```

## Throw work away: `reset` and `rm`

Two verbs, because "undo what the agents wrote" and "this run never happened" are different
requests and the second one is not reversible.

```bash
uv run orchestra reset RUN_ID              # every item's worktree
uv run orchestra reset RUN_ID --item ITEM_ID
uv run orchestra rm RUN_ID                 # delete the run entirely
uv run orchestra rm RUN_ID --keep-branch   # …but keep its branches
uv run orchestra rm --all                  # every run, including ones with no registry row
```

**`reset`** runs `git reset --hard <base_ref>` and `git clean -fd` in the worktree.

| Destroyed | Kept |
|---|---|
| Every change the agents made to the code, committed or not | The run, and its resumability |
| | `runs/<id>/` — investigations, reviews, diffs, logs, prompts |
| | The branch, the registry rows, the checkpoint history |
| | Ignored files: `.env`, virtualenvs, build caches (`-fd`, deliberately not `-fdx`) |

**`rm`** deletes the run.

| Destroyed | Kept |
|---|---|
| The worktrees | Nothing, unless you pass `--keep-branch` |
| The branches, and every commit only they pointed at | |
| `runs/<id>/` and every artifact in it | |
| The registry rows and the checkpointer threads | |

Both refuse while a pass is driving the run — resetting a worktree an agent is writing loses
that agent's work — and both confirm before acting unless you pass `--yes`. A `run_id` that
resolves outside the runs root is a parse error, not a deletion, because it reaches
`shutil.rmtree`.

`--runs-root` exists on both for the case `rm` is most needed in: cleaning up a run whose
checkpoint is already gone, so nothing on record can say where its worktrees were.

## Run it from the web UI

```bash
uv run orchestra serve          # http://127.0.0.1:8321
```

This is the primary GUI, and the one screen the whole thing is for. From the page you can:

- **Build the pipeline** — start from a template, then reorder, duplicate and delete stages;
  pick the vendor, model, effort and sandbox per stage; say which stage each reviewer reviews
  and where it pauses; and type what each agent is being asked for. The rules are checked as
  you type, and **launch stays disabled until the pipeline would actually run**.
- **Launch a run** — give it a goal for the master to decompose, or write one work item per
  line.
- **See where every item is** — a chip per stage, showing what has run and what is running
  now, with that stage's instruction and staffing on hover.
- **Watch live output** — every agent invocation is tailed to the page as it is written to
  disk, alongside the exact prompt that agent was given.
- **Approve gates inline** — a paused item shows the options it is waiting on; releasing one
  runs the same `orchestra resume` the CLI would.
- **Kill a running agent** — the item then pauses and asks for **retry / skip / abort**, rather
  than silently spending a loop iteration on the failed call.
- **Reset or delete a run** — the same `orchestra reset` and `orchestra rm` as above, behind a
  confirm that spells out which worktrees and branches it is about to destroy.

While a pass is driving a run, the resume buttons are disabled and the endpoint 409s anyway.
That is not belt-and-braces: `/pending` reads results that only commit when a pass *ends*, so
a stale row with live buttons used to sit on screen for the whole minutes-long duration of a
resume. Two concurrent passes were measured producing duplicate agent calls and two `implement`
agents writing the same worktree.

The server owns no run state. It tails files, polls the run registry, and spawns detached
`orchestra run` / `orchestra resume` processes — so closing the browser or stopping the server
kills nothing, and you can keep driving the same run from the CLI while the page is open.

It binds `127.0.0.1`, is single-user, and has **no authentication**. Do not expose it.

Claude agents run under `--output-format stream-json`, so the session pane fills in as the agent
works: its text as it says it, `▸ Tool path` for what it runs, `⤷` for what came back, and a
closing line with the duration and the cost. **Follow live** is on by default and opens whatever
is running; clicking an invocation turns it off, because that means you want to look at that one.
The `raw` toggle shows the transcript exactly as the CLI wrote it.

One thing to expect: parallelism is *across* runs — one detached process per run — never within
a run.

## LangGraph Studio, for graph-level state surgery

```bash
uv run langgraph dev
```

Still available, and still the right tool when you need to inspect or edit graph state
directly rather than drive a run.

`langgraph.json` points at `src/orchestra/studio.py`, not at the graph modules directly — the
API server counts a factory's *parameters* and ignores their defaults, so the builders' three
defaulted arguments are rejected. `studio.py` wraps them in zero-parameter functions.

Two graphs are served:

| Graph | What it drives |
|---|---|
| `run` | The orchestrator: decide on a list of work items, then drive one child thread per item. |
| `work_item` | A single work item in isolation — both loops, its own gates, nothing else. |

In the `run` input form, **`start_at` chooses the entry point**: `"goal"` runs the master
decomposition, `"items"` takes the list you supply. Gates surface in the interrupt panel and are
released from there.

## Reassigning vendors without writing a pipeline

If the default four-stage shape is what you want and you only need to change *who* does what,
`agent_specs` still does that on its own — a pipeline is built from it:

```json
{
  "investigate":          {"vendor": "claude", "effort": "high",  "sandbox": "read-only"},
  "investigation_review": {"vendor": "codex",  "model": "gpt-5.6-sol", "effort": "xhigh", "sandbox": "read-only"},
  "implement":            {"vendor": "claude", "effort": "high",  "sandbox": "workspace-write"},
  "code_review":          {"vendor": "codex",  "model": "gpt-5.6-sol", "effort": "xhigh", "sandbox": "read-only"}
}
```

Pass it with `--agent-specs`, put it in `[agent_specs.<role>]`, or edit it in the Studio form.
A `--pipeline` wins over it, because a pipeline already says who does what.

Keep each reviewer on a **different vendor from the agent it reviews**. That independence is the
entire point: the reviewer reads the artifact on disk cold rather than trusting the author's
account of its own work. Every shipped template obeys it, and a test enforces that.

## Configuration

Anything you would otherwise retype on every run goes in a TOML file. Most specific wins: a
command-line flag, then `./orchestra.toml` in the directory you launched from, then
`~/.orchestra/config.toml`, then the built-in defaults.

```toml
# ./orchestra.toml — a property of this repo, not of your shell history
[defaults]
repo           = "/Users/you/code/myproject"   # then `--repo` is optional
base_ref       = "develop"
gates          = ["investigation", "final"]
max_iterations = 4
runs_root      = "/var/tmp/orchestra-runs"
pipeline       = "tdd"                         # a template name, or a path to a JSON file

[agent_specs.code_review]          # merged per role: this leaves the other three alone
vendor = "codex"
model  = "gpt-5.6-sol"
effort = "xhigh"

# Or spell the pipeline out here, when its shape is a property of this repo. One
# [[pipeline]] table per stage, in order. This wins over `defaults.pipeline`; a
# `--pipeline` flag wins over both.
[[pipeline]]
id     = "implement"
role   = "implement"
writes = true
agent  = { vendor = "claude", effort = "high", sandbox = "workspace-write" }

[[pipeline]]
id          = "code_review"
role        = "code_review"
reviews     = "implement"
gate        = "final"
agent       = { vendor = "codex", model = "gpt-5.6-sol", effort = "xhigh" }
instruction = "This repo's tests are slow; check the test exists, do not run the suite."

[prompt_overrides]
implement = "This repo targets Python 3.10. Do not use match statements."

[server]
host = "127.0.0.1"
port = 9000
```

`--config FILE` (on both `run` and `serve`) replaces the search entirely rather than adding to
it — if you named a file, quietly falling back to a different one is worse than failing. A
missing config file is fine; an unparseable one, or an unknown key, is a bad-parameter error at
the command rather than a setting that silently does nothing.

`--gates ""` still means *no gates at all*, and beats a `gates` list in the file.

### Replacing prompts without editing the package

`ORCHESTRA_PROMPTS` is a `PATH`-style list of directories searched before the ones shipped
inside the package. Resolution is **per file**, so overriding one prompt does not mean copying
the other four:

```bash
ORCHESTRA_PROMPTS=~/my-prompts uv run orchestra run --repo . --goal "…"
```

`~/my-prompts/implement.md` wins for the `implement` role; every other role still uses the
packaged file. `base.md` follows the same path, so the house rules every agent receives are
replaceable wholesale and not merely appendable. `<role>.<vendor>.md` still beats `<role>.md`,
across the whole search path.

Use `prompt_overrides` (config file, `--prompt-overrides`, or graph state) when you want to
*add* a paragraph to a role's system prompt for one run; use `ORCHESTRA_PROMPTS` when you want
to own the prompt.

## Where things land

```
runs/<run_id>/
  run.lock                    flock'd for as long as a pass is driving this run; the kernel
                              releases it when the holder dies, crash included
  run.pid                     pid of the process currently driving this run; removed when
                              the pass ends, so its absence means nothing is working
  pipeline.json               the stage list the web UI launched this run with
  <item_id>/
    worktree/                 git worktree on branch orchestra/<run_id>/<item_id>
    investigate.v1.md         investigation_review.v1.json
    investigate.v2.md         investigation_review.v2.json   ← v1 is never overwritten
    implement.v1.md           code_review.v1.json
    implement.diff.v1.patch
    control.json              written when you kill an agent; the item pauses for
                              retry / skip / abort instead of looping
    logs/
      implement.v1.log        the agent's stdout, written as it arrives
      implement.v1.prompt.md  the exact prompt it was rendered
      implement.v1.meta.json  stage, role, iteration, vendor, model, effort, sandbox, pid,
                              argv, start/finish times, exit code
```

Everything is named after the **stage**, not the role, so reading the directory tells you which
pipeline produced it. A pipeline may run one role twice with different briefs — `write_tests`
and `implement` both use the `implement` prompt — and `(role, iteration)` stopped being unique
the moment it could.

Every artifact is versioned per iteration, so you can read `v1 → v2 → v3` and see where a loop
drifted. The version belongs to the **loop**: a reviewer shares the counter of the stage it
reviews, which is what pairs `implement.v2.md` with `code_review.v2.json`.

Each work item works inside **its own git worktree** on `orchestra/<run_id>/<item_id>` —
your working tree is never touched.

When an item reaches `finalize`, the orchestrator commits the worktree onto that branch. This is
new, and it is what makes the branch worth anything: no prompt asks an agent to commit, so until
now the branch tip stayed at `base_ref` and the whole change lived as uncommitted worktree state —
`git merge orchestra/<run>/<item>` was a no-op, and deleting the worktree destroyed the work. Work
from a run that never reached `finalize` is still uncommitted, and `orchestra rm` will take it
with the worktree.

## Documentation

| Read | For |
|---|---|
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | How it works, and the LangGraph rules you will break if you skip it |
| [`docs/DECISIONS.md`](docs/DECISIONS.md) | Why it is this way, including reversals |
| [`docs/TROUBLESHOOTING.md`](docs/TROUBLESHOOTING.md) | Symptom-first fixes for failures that actually happened |
| [`docs/README.md`](docs/README.md) | Index of the above, plus the design spec and build plan |
| [`AGENTS.md`](AGENTS.md) | House rules for agents working in this repo |

## Status

Working: both graphs, custom pipelines end to end (CLI, config, web builder, per item), the
Claude and Codex runners, worktree isolation, the gates, the run registry, the CLI, the web UI,
streamed agent logs, the kill → retry/skip/abort seam, `skip_investigation`, `reset` / `rm`,
the run lock, commit-on-finalize, and the config files.

Implemented but **unverified**: the Cursor runner. `RUNNERS["cursor"]` exists and is wired like
the others, but its flags have never been run against a real `cursor-agent` binary — none was
installed. Treat it as a starting point to check, not a vendor you can rely on.

Deferred by design: real parallelism *within* a run (`max_parallel` is accepted and not
honoured; parallelism is *across* runs, one detached process each), auto-merging an approved
branch, editing the item list from the UI, and authentication on the web server.

Fixed since the last release note, listed because their symptoms were memorable: a timeout that
never fired and a kill button that did nothing (the runner read stdout to EOF, which a helper
process holds open indefinitely); a kill marker that could turn a later, unrelated failure into
a deliberate-kill pause; `EFFORT_TIMEOUTS` being unreachable, so every `xhigh` reviewer got 600s
instead of 1200s; a crashed item re-driven by every subsequent pass forever; and a run reporting
`done` when it had no items at all or when every item had aborted.

Known rough edges: a crash between `implement` and `code_review` can re-enter on a stale verdict;
and a registry row still says `investigating` while `implement.v1` is running, because the node
writes its status when it finishes — the invocation tree shows the truth.

