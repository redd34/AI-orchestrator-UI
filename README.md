# agent-orchestra

A local orchestrator that drives software work items to completion. Each item runs
**investigate ⇄ investigation-review** until the plan is sound, then **implement ⇄ code-review**
until the change is sound, with human gates between the phases. Claude Code and Codex are
interchangeable agents behind a common runner seam, so the agent that reviews the work is a
different process — usually a different vendor — from the agent that did it.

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

Two more options on `run` exist mainly for callers that drive the CLI programmatically, the web
UI included:

- `--run-id ID` — use a caller-chosen run id instead of a generated one, so the caller knows
  where the artifacts will land before the process starts.
- `--agent-specs FILE` — a JSON object keyed by role (`{"implement": {"vendor": "codex", …}}`),
  merged over the defaults. A partial file is fine: every role you omit keeps its default
  runner.

A default run **pauses**: at the investigation gate and again at the final gate, per item. It
does not block waiting for you — it prints what is waiting and exits. Release a gate with:

```bash
uv run orchestra resume RUN_ID --item ITEM_ID --decision approve
```

## Run it from the web UI

```bash
uv run orchestra serve          # http://127.0.0.1:8321
```

This is the primary GUI. From the page you can:

- **Launch a run** — give it a goal for the master to decompose, or write one work item per
  line. Append `[skip]` to an item line to skip that item's investigation: it runs
  `implement ⇄ code_review` only, and its investigation gate never fires.
- **Staff each role** — pick `claude`, `codex` or `cursor` per role in the launch form. Roles
  you leave alone keep their defaults.
- **Watch live output** — every agent invocation is tailed to the page as it is written to
  disk, alongside the exact prompt that agent was given.
- **Approve gates inline** — a paused item shows the options it is waiting on; releasing one
  runs the same `orchestra resume` the CLI would.
- **Kill a running agent** — the item then pauses and asks for **retry / skip / abort**, rather
  than silently spending a loop iteration on the failed call.

The server owns no run state. It tails files, polls the run registry, and spawns detached
`orchestra run` / `orchestra resume` processes — so closing the browser or stopping the server
kills nothing, and you can keep driving the same run from the CLI while the page is open.

It binds `127.0.0.1`, is single-user, and has **no authentication**. Do not expose it.

Two things to expect before you watch output stream: with `claude -p`, stdout arrives in one
burst when the process exits, so a live tail shows a long stall and then everything at once —
the streaming machinery is fine, the vendor CLI is what does not emit incrementally. And
parallelism is *across* runs — one detached process per run — never within a run.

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

## Reassigning vendors

`agent_specs` is graph state, so who fulfils which role is an input, not a code change — edit it
in the Studio form or pass it from the CLI:

```json
{
  "investigate":          {"vendor": "claude", "effort": "high",  "sandbox": "read-only"},
  "investigation_review": {"vendor": "codex",  "model": "gpt-5.6-sol", "effort": "xhigh", "sandbox": "read-only"},
  "implement":            {"vendor": "claude", "effort": "high",  "sandbox": "workspace-write"},
  "code_review":          {"vendor": "codex",  "model": "gpt-5.6-sol", "effort": "xhigh", "sandbox": "read-only"}
}
```

Keep each reviewer on a **different vendor from the agent it reviews**. That independence is the
entire point: the reviewer reads the artifact on disk cold rather than trusting the author's
account of its own work.

## Where things land

```
runs/<run_id>/
  run.pid                     pid of the process currently driving this run; removed when
                              the pass ends, so its absence means nothing is working
  <item_id>/
    worktree/                 git worktree on branch orchestra/<run_id>/<item_id>
    investigation.v1.md       review.v1.json
    investigation.v2.md       review.v2.json      ← v1 is never overwritten
    implementation.v1.md      code_review.v1.json
    diff.v1.patch
    control.json              written when you kill an agent; the item pauses for
                              retry / skip / abort instead of looping
    logs/
      implement.v1.log        the agent's stdout, written as it arrives
      implement.v1.prompt.md  the exact prompt it was rendered
      implement.v1.meta.json  role, iteration, vendor, model, effort, sandbox, pid, argv,
                              start/finish times, exit code
```

Every artifact is versioned per iteration, so you can read `v1 → v2 → v3` and see where a loop
drifted. Each work item works inside **its own git worktree** on `orchestra/<run_id>/<item_id>` —
your working tree is never touched.

## Documentation

| Read | For |
|---|---|
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | How it works, and the LangGraph rules you will break if you skip it |
| [`docs/DECISIONS.md`](docs/DECISIONS.md) | Why it is this way, including reversals |
| [`docs/TROUBLESHOOTING.md`](docs/TROUBLESHOOTING.md) | Symptom-first fixes for failures that actually happened |
| [`docs/README.md`](docs/README.md) | Index of the above, plus the design spec and build plan |
| [`AGENTS.md`](AGENTS.md) | House rules for agents working in this repo |

## Status

Working: both graphs, the Claude and Codex runners, worktree isolation, the gates, the run
registry, the CLI, the web UI, streamed agent logs, the kill → retry/skip/abort seam, and
`skip_investigation`.

Implemented but **unverified**: the Cursor runner. `RUNNERS["cursor"]` exists and is wired like
the others, but its flags have never been run against a real `cursor-agent` binary — none was
installed. Treat it as a starting point to check, not a vendor you can rely on.

Deferred by design: real parallelism *within* a run (`max_parallel` is accepted and not
honoured), auto-merging an approved branch, and authentication on the web server.

Known rough edges: a run whose items were all aborted is still recorded with status `done`, so
trust the per-item status rather than the run row — this is why the web UI renders item rows at
all; a crash between `implement` and `code_review` can re-enter on a stale verdict; and
`EFFORT_TIMEOUTS` never applies, because `AgentSpec.timeout_s` defaults to 600.
