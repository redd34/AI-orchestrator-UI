# Notes channel, per-role prompts, and orchestrator-chosen review depth — design

**Date:** 2026-07-26
**Status:** approved in conversation; open question at the end

## Problem

Three gaps, one theme: the operator cannot steer a run without editing files, and the two
agents in the implementation loop cannot talk to each other.

1. **Per-role prompts have no UI.** `prompt_overrides` works end to end — it is appended to a
   role's system prompt (`loader.py:129`), settable from `[prompt_overrides]` in
   `orchestra.toml` or `--prompt-overrides` — but the new-run dialog has no field for it and
   `LaunchRequest` does not carry it.
2. **The implementer and reviewer cannot exchange anything but artifacts.** The reviewer reads
   the diff cold. There is no place for the implementer to record what it tried, what it was
   unsure about, or what it wants looked at — and no place for the reviewer to answer.
3. **Review depth is fixed.** `effort` is staffed once per run, so a one-line fix and a
   thousand-line change get the same review.

## Scope

- A `local/dev_notes.md` channel inside the worktree, written by **both** agents.
- Per-role prompt textareas in the new-run dialog.
- Orchestrator-chosen review depth, bounded by a ceiling set in the dialog.
- A Claude-specific `code_review` prompt that uses the `code-review` skill.

Out of scope: changing how verdicts are parsed, the investigation loop's depth (the depth
logic applies to `code_review` only), and any change to the prompt workbench.

## The notes channel

`local/dev_notes.md`, inside the item's worktree, so both agents reach it at a stable path
across every round of the loop.

**Kept out of git without touching the target repository.** `setup_worktree` appends `local/`
to the worktree's `.git/info/exclude`. That file is local to the worktree, is never tracked,
and is never committed — so the notes stay out of `diff.v*.patch` and out of the finalize
commit, and the operator's own `.gitignore` is untouched.

The orchestrator creates the file with a heading before the first `implement` call, so neither
agent has to handle the "does it exist yet" case. Both roles receive the path in prompt context
as `paths.dev_notes`, beside the existing `paths.investigation` and `paths.diff`.

**`code_review` moves to `sandbox: "workspace-write"`** so it can write its half.

> **Accepted risk, stated plainly.** A reviewer that can write to the worktree can also quietly
> fix what it is meant to be judging, and those edits land in the next `diff.v*.patch` as
> though the implementer made them. The role prompt forbids editing anything but
> `local/dev_notes.md`, but a prompt is not a sandbox. This was raised and accepted in favour
> of a genuine two-way channel. If it ever bites, the fallback is the orchestrator writing the
> reviewer's half from its verdict — which needs no sandbox change.

## Review depth

Depth **is** `AgentSpec.effort`. No parallel concept is introduced: it is the knob both
vendors already understand.

### The ladder

`low → medium → default`, where **`default` means no level is passed at all** — the vendor CLI
and the `code-review` skill use their own built-in defaults. **`high`, `xhigh` and `max` are
never named by the depth logic.**

This requires three changes:

- `AgentSpec.effort` becomes `Effort | None`, defaulting to `"high"` as today.
- `runners/claude_code.py` omits `--effort` when it is `None`;
  `runners/codex.py` omits `model_reasoning_effort` likewise.
- `EFFORT_TIMEOUTS` gains an explicit entry for the `None` rung: **1200 seconds**.

That last one is not incidental. `BaseRunner.run` computes
`spec.timeout_s or EFFORT_TIMEOUTS.get(spec.effort, 600)`, so a `None` effort would silently
fall back to 600s — and the comment above `timeout_s` in `schemas.py` records exactly this
failure already: *"every xhigh reviewer silently got 600s instead of the 1200s its effort asks
for — then died mid-review and cost a loop iteration."* `default` is the top rung and its
duration is unknowable in advance, so it gets the same allowance `xhigh` had.

### Choosing a level

The orchestrator computes the level before each `code_review` call and clamps it to a ceiling
set in the dialog (default: `default`). Two signals, both chosen deliberately:

**Diff size**, from the already-captured `diff.v*.patch`:

| Changed lines | Level |
|---|---|
| < 50 | `low` |
| 50–500 | `medium` |
| > 500 | `default` |

**The implementer's notes.** The implementer may emit a marker in `local/dev_notes.md`:

```
<!-- depth: medium -->
```

The marker may only **raise** the computed level, never lower it. The agent under review can
ask for more scrutiny and never less — without that rule, an implementer could mark its own
work as trivial and shrink its own review.

Rejection count and prior-verdict confidence are deliberately **not** used. Depth follows the
change, not the loop.

### Shipped defaults change

`DEFAULT_AGENT_SPECS` currently staffs `investigation_review` and `code_review` at
`effort: "xhigh"`. Both drop to `None` (the `default` rung). This changes the behaviour of
every existing run recipe, including plain CLI runs, which was accepted as the point.

`investigate` and `implement` keep `effort: "high"` — see the open question below.

## The `code-review` skill, and the contract conflict

**Verified:** `claude -p` invoked in an arbitrary directory can see `code-review:code-review`;
plugin skills from the operator's install are reachable. Checked on claude 2.1.220.

**The conflict:** the skill reports findings through a `ReportFindings` tool call, not stdout.
The orchestrator parses a JSON verdict *from stdout*. A reviewer that ran the skill in its
normal mode would print nothing parseable and hit the existing failure documented in
`TROUBLESHOOTING.md` as *`failed to parse a JSON object from agent stdout`*.

**The resolution:** a new `prompts/code_review.claude.md`. The loader already prefers
`<role>.<vendor>.md` over `<role>.md` (`loader.py:101`), so this is the hook the system was
built for, and Codex reviewers keep using `code_review.md` unchanged.

That prompt instructs the reviewer to use the skill at the given level for its *analysis*, and
then to translate the findings into the verdict JSON the output contract requires — stating
explicitly that the contract still governs the output and that `ReportFindings` is not how this
reviewer reports. The skill supplies the method; the orchestrator owns the format.

## Per-role prompts in the UI

The dialog gains a collapsed **Prompts** fieldset with one textarea per role, placeholder text
naming what that role does. Carried on `LaunchRequest.prompt_overrides: dict[str, str] | None`,
written by the server to a JSON file, and passed with the `--prompt-overrides` flag the CLI
already accepts. Nothing below the server changes.

Empty textareas are omitted rather than sent as empty strings, so an untouched field cannot
append a blank line to a role's system prompt.

## Testing

- `test_workspace.py` — `setup_worktree` writes `local/` into `.git/info/exclude`; a file at
  `local/dev_notes.md` does not appear in the captured diff.
- `test_work_item.py` — `paths.dev_notes` is in the render context for `implement` and
  `code_review`; the file exists with its heading before the first `implement` call.
- `test_runner_claude.py`, `test_runner_codex.py` — a `None` effort omits the flag entirely;
  a set effort still passes it.
- `test_runner_base.py` — a `None` effort resolves to a 1200s timeout, not 600s.
- New `test_depth.py` — the three diff-size bands; the marker raises a level; the marker
  cannot lower one; the ceiling clamps.
- `test_server.py` — `prompt_overrides` reaches the CLI as a file; empty values are dropped;
  the depth ceiling is passed.
- `test_prompts.py` — `code_review.claude.md` resolves for a claude reviewer and
  `code_review.md` for a codex one.

Manual: run one item through with a small diff and confirm the chosen level appears in the
invocation's `meta.json`; confirm `dev_notes.md` survives a rejection round and accumulates
both voices; confirm `git status` in the worktree is clean of it.

## Risks

- **A prompt is not a sandbox.** Covered above.
- **The skill's output shape is not ours to control.** If `code-review:code-review` changes how
  it reports, `code_review.claude.md` breaks. The vendor-specific file localises the blast
  radius to Claude reviewers; Codex reviewers keep working.
- **`None` effort spreading.** Making `effort` nullable means every consumer must handle it.
  The runner tests and the timeout test are what stop a silent 600s regression.

## Open question

`investigate` and `implement` remain at `effort: "high"`. The instruction was "never high and
all", but the decision to change shipped defaults was scoped to the two review roles. If `high`
should disappear everywhere, both producer roles change too and this spec needs one more line.
Reviewers capping at `default` while producers stay at `high` is defensible — a producer doing
the work is not the cost that was being capped — but it should be a decision, not an oversight.
