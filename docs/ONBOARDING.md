# Your first fifteen minutes

`ARCHITECTURE.md` explains how the system works. This page gets you to a state where you can
*run* it, and lists the environment facts that have cost people time.

Everything below was verified on macOS 15 (Darwin 24.6.0), Python 3.13, on 2026-07-26.

## 1. Install and prove the suite is green

```bash
uv sync
uv run pytest -q          # expect: 355 passed, 1 deselected
uv run ruff check .       # expect: All checks passed!
```

**If the count is not 355, stop and find out why before writing code.** That number is the
baseline every task in a plan is measured against; a task is done when the count has gone *up*
and nothing has gone red. The 1 deselected is the `slow` marker — real-CLI integration, run it
with `uv run pytest -m slow`.

## 2. Prove both agent CLIs work

The orchestrator shells out to vendor CLIs. If they are missing or unauthenticated, everything
up to the first agent call succeeds and then a run dies several minutes in.

```bash
claude --version          # verified working: 2.1.220
codex --version           # verified working: codex-cli 0.145.0
cursor-agent --version    # only if you plan to use cursor
```

**`codex` is not optional in a default run.** `DEFAULT_AGENT_SPECS` (`schemas.py:204`) staffs
*both* review roles with `vendor: "codex"`. Without it a run investigates, then dies at the
first review. Either install and authenticate the Codex CLI, or restaff those roles to
`claude` — at the cost of the cross-vendor independence that is the point of the design
(see `DECISIONS.md`).

### `claude --help` does not list every flag the runner uses

`runners/claude_code.py:28` builds:

```
claude -p --system-prompt-file <file> --effort <e> --permission-mode <plan|acceptEdits> --add-dir <cwd> -- <prompt>
```

`--system-prompt-file` **does not appear as its own entry** in `claude --help` — the help text
only mentions it in prose as `--system-prompt[-file]`. Grepping the help output for the literal
flag returns nothing, which looks exactly like the runner targeting a flag that no longer
exists. It works. Verified end to end:

```bash
echo "Reply with exactly: OK" > /tmp/sys.txt
claude -p --system-prompt-file /tmp/sys.txt --effort low --permission-mode plan -- "say OK"
# -> OK, exit 0
```

Before concluding a runner is broken, **run its argv by hand.** `grep`ping `--help` is not
evidence either way.

### `cursor-agent` is unverified

`runners/cursor.py` is written and registered, but its flags have never been run against a real
binary. Treat its behaviour as the plan's intent, not observed fact.

## 3. Run it

```bash
uv run orchestra serve                    # http://127.0.0.1:8321
uv run orchestra serve --port 9000        # if 8321 is taken
```

The page lists runs from `--runs-root` (default `./runs`). An empty `runs/` directory means
`/api/runs` returns `[]` — that is the correct empty state, not a failure.

For the graph-level view instead:

```bash
uv run langgraph dev                      # Studio, via studio.py
```

## 4. Know these before you debug

- **`claude -p` does not stream.** Output arrives in one burst when the process exits, so the
  web UI's live tail sits blank and then dumps everything. Expected, not broken.
- **`max_parallel` is accepted and ignored.** Items within a run are serial; parallelism is
  across runs, one detached process each.
- **macOS has no `timeout(1)`.** Debug one-liners copied from Linux notes will fail with
  `command not found`. Use `gtimeout` from coreutils, or let the runner's own
  `EFFORT_TIMEOUTS` handle it.
- **Prompt files are hot-read on every call** (`prompts/loader.py:38`). Editing one takes
  effect on the next iteration with no restart. If an edit seems to do nothing, you are
  probably editing a file that loses resolution — see *Prompt changes aren't taking effect* in
  `TROUBLESHOOTING.md`.
- **Never commit anything under `runs/`.** Those are agent artifacts, and they contain full
  checkouts of whatever repository was being worked on.

## 5. Security posture, so you do not widen it by accident

`orchestra serve` binds localhost with **no authentication**, and `/api/file` serves any path
under `runs_root` — which holds those full checkouts. Do not bind it to `0.0.0.0`, do not put
it behind a tunnel, and do not add an endpoint that writes outside a directory it has resolved
and containment-checked.

A malicious page in a browser can POST to `127.0.0.1` and, via DNS rebinding, defeat the CORS
preflight that would otherwise stop it. That makes `POST /api/runs` (launches an agent against
an arbitrary path) and `DELETE /api/runs/{id}` (destructive) reachable from a page the operator
merely visits. Host-header validation is the fix; it is specified in
`superpowers/specs/2026-07-26-prompt-workbench-design.md` and not yet implemented repo-wide.

## Where to go next

| You are… | Read |
|---|---|
| New to the system | [`ARCHITECTURE.md`](ARCHITECTURE.md) — start at *The mental model* |
| Picking up a task from a plan | [`../AGENTS.md`](../AGENTS.md), then your plan's **Files** and **Interfaces** blocks |
| About to overturn something odd-looking | [`DECISIONS.md`](DECISIONS.md) |
| Staring at a failure | [`TROUBLESHOOTING.md`](TROUBLESHOOTING.md) — symptom-first |
