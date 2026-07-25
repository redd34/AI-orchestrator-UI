# agent-orchestra

Local multi-agent orchestrator. A master decomposes a goal into work items; each work item
runs **investigate ⇄ review**, then **implement ⇄ code-review**, with human gates between
phases. Claude Code and Codex are interchangeable agents behind a common runner seam.

> **Status: under construction.** Task 0 (foundation) is complete. See
> `docs/superpowers/plans/2026-07-25-agent-orchestra.md` for the remaining work.

## Documents

| Document | What it is |
|---|---|
| `docs/specs/2026-07-25-agent-orchestra-design.md` | The design. Read this first — it explains *why*. |
| `docs/superpowers/plans/2026-07-25-agent-orchestra.md` | The implementation plan. 11 tasks with tests and code. |
| `AGENTS.md` | House rules for any agent working in this repo. |

## Setup

```bash
uv sync
claude --version && codex --version    # both required at runtime
```

## Development

```bash
uv run pytest              # fast suite
uv run pytest -m slow      # integration tests that hit real agent CLIs
uv run ruff check .
uv run ruff format .
```

## Layout

```
src/orchestra/
  schemas.py        every shared type — the contract
  runners/          one module per agent CLI, behind BaseRunner
  prompts/          role prompts as markdown, hot-read at execution
  workspace.py      git worktree lifecycle
  store.py          cross-thread run registry
  work_item.py      child graph: the two review loops
  graph.py          parent graph: router, master, spawn
  cli.py            orchestra run
```
