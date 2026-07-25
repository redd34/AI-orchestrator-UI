# House rules

You are working on **agent-orchestra**, a LangGraph orchestrator that drives software work
items through an investigate ⇄ review loop, then an implement ⇄ code-review loop, using
Claude Code and Codex CLIs as interchangeable agents.

## Read first

1. `docs/ONBOARDING.md` — get it running, and the environment facts that have cost people
   time. Fifteen minutes, and it will save you more than that.
2. `docs/ARCHITECTURE.md` — how the system works as built, including the four LangGraph rules
   you will break if you skip it.
3. **Your plan.** There is more than one, so take the one your task came from and ignore the
   others. Find your task, read its **Files** and **Interfaces** blocks, and the per-wave
   "as built" sections (they supersede earlier code blocks where they differ).
   - `docs/superpowers/plans/2026-07-25-agent-orchestra.md` — the core orchestrator
   - `docs/superpowers/plans/2026-07-25-web-ui.md` — the web UI
   - `docs/superpowers/plans/2026-07-26-prompt-workbench.md` — the prompt workbench and the
     run-wide skip-investigation switch
4. `src/orchestra/schemas.py` — every shared type. This is the contract.

Also available: `docs/DECISIONS.md` (why things are this way — read before overturning something
that looks arbitrary), `docs/TROUBLESHOOTING.md` (symptom-first; every entry is a failure that
actually happened), and `docs/README.md` (index).

## Scope discipline

**Your task's `Files:` block is the complete list of files you may create or modify.** Several
agents work in this repo simultaneously against disjoint file sets. Editing outside your lane
causes conflicts that are expensive to unpick.

**Never add a dependency.** Every dependency is already declared in `pyproject.toml`. If you
believe one is genuinely missing, stop and say so rather than editing that file — parallel
agents editing `pyproject.toml` is exactly the collision the plan was written to avoid.

If your task turns out to be underspecified or wrong, say so explicitly in your result. Do not
silently redesign it — a later task probably depends on the interface as written.

## Non-negotiable correctness rules

These come from how LangGraph actually behaves and are the four ways this codebase breaks:

1. **`interrupt()` is always the first statement in its node.** Resuming re-runs the node from
   the top, so anything before the interrupt executes again on every resume.
2. **Anything that can re-run must be idempotent.** When a subgraph interrupts, the *parent*
   node re-executes too. Worktree creation is check-before-create; every registry write is an
   upsert. Never a bare `git worktree add`, never a bare `INSERT`.
3. **Loops use conditional edges OR `Command(goto=…)`, never both.** A static edge alongside a
   `Command` goto causes *both* targets to execute.
4. **Any list field written by parallel branches needs a reducer** (`Annotated[list, operator.add]`).
   Without one the last write silently wins.

## Testing

TDD, in this order, per the plan's steps: write the failing test → run it and confirm it fails
for the right reason → write the minimal implementation → run it and confirm it passes → commit.

- **The baseline is `355 passed, 1 deselected`.** Your task is done when that count has gone
  *up* and nothing has gone red. A falling count means you deleted or weakened a test.
- **Graph tests never spawn a real agent.** Use `StubRunner` from `orchestra.runners.base`. It
  returns scripted responses and raises a clear error if the graph loops more times than the
  test scripted for.
- Tests that hit real CLIs are marked `@pytest.mark.slow` and excluded from the default run.
- Never weaken a test to make it pass. If a test is wrong, say so and explain why.

```bash
uv run pytest              # fast suite — must be green before you commit
uv run pytest -m slow      # real CLI integration
uv run ruff check .        # must be clean
uv run ruff format .
```

## Conventions

- Python 3.12+, `from __future__ import annotations`, modern type syntax (`str | None`).
- Comments explain *why*, not *what*. Prefer no comment to a comment restating the code.
- Conventional commits: `feat:`, `fix:`, `test:`, `docs:`, `chore:`. Commit when your task's
  tests are green, not before.
- Never commit anything under `runs/` — those are agent artifacts and are gitignored.

## Reporting back

State plainly what you did, what you verified (with the command output that proves it), and
anything you could not finish. If tests fail, say so and show the failure. Do not report
success you have not observed.
