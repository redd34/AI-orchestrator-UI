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

uv run orchestra runs            # every run and its status
uv run orchestra show RUN_ID     # one run, item by item, and what each is waiting on
```

A default run **pauses**: at the investigation gate and again at the final gate, per item. It
does not block waiting for you — it prints what is waiting and exits. Release a gate with:

```bash
uv run orchestra resume RUN_ID --item ITEM_ID --decision approve
```

## Run it from the GUI

```bash
uv run langgraph dev
```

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
runs/<run_id>/<item_id>/
  worktree/               git worktree on branch orchestra/<run_id>/<item_id>
  investigation.v1.md     review.v1.json
  investigation.v2.md     review.v2.json      ← v1 is never overwritten
  diff.v1.patch           code_review.v1.json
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

Working: both graphs, both runners, worktree isolation, the gates, the run registry, the CLI.

Deferred by design: the Cursor runner (`Vendor` already allows `"cursor"`, so it is additive),
real parallelism in `spawn_children` (`max_parallel` is accepted but items run sequentially),
auto-merging an approved branch, and the work-item queue UI.
