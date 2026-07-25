# Documentation

Start wherever matches what you're doing.

| I want to… | Read |
|---|---|
| Understand how the system works | [`ARCHITECTURE.md`](ARCHITECTURE.md) |
| Know why it was built this way | [`DECISIONS.md`](DECISIONS.md) |
| Fix something that's misbehaving | [`TROUBLESHOOTING.md`](TROUBLESHOOTING.md) |
| See the original design and its reasoning | [`specs/2026-07-25-agent-orchestra-design.md`](specs/2026-07-25-agent-orchestra-design.md) |
| Build the live TUI (streaming + Textual app) | [`specs/2026-07-25-tui-design.md`](specs/2026-07-25-tui-design.md) |
| Pick up unfinished implementation work | [`superpowers/plans/2026-07-25-agent-orchestra.md`](superpowers/plans/2026-07-25-agent-orchestra.md) |
| Work on this repo as an agent | [`../AGENTS.md`](../AGENTS.md) |

## How these differ

They overlap deliberately, but they answer different questions:

- **`ARCHITECTURE.md`** — what exists *now*, and the four LangGraph rules you will break if you
  don't read it. The document to hand someone new.
- **`DECISIONS.md`** — the reasoning, including reversals. Read this before overturning something
  that looks arbitrary; several choices that appear fussy are load-bearing.
- **`TROUBLESHOOTING.md`** — symptom-first. Every entry is a failure that actually happened.
- **`specs/…-design.md`** — the design as agreed *before* implementation. Historical intent; where
  it and `ARCHITECTURE.md` disagree, the architecture doc is current.
- **`superpowers/plans/…`** — the task-by-task build plan, with ticked steps and per-wave
  "as built" sections recording what the plan got wrong. The most honest record of what changed
  and why.

## Keeping them useful

- Every wave of implementation work appends an **"as built"** section to the plan: interface
  changes later tasks depend on, defects found, and open decisions. Do this even when nothing
  surprising happened — "no deviations" is itself information.
- New non-obvious failure modes go in `TROUBLESHOOTING.md` with the symptom as the heading, so
  it's greppable by what you'd actually search for.
- Reversing a decision means **appending to it**, marked `Revised:`, not editing history. The
  reason it changed is usually more valuable than the decision itself.
