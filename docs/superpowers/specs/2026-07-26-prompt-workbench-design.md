# Prompt workbench — design

**Date:** 2026-07-26
**Status:** approved, not yet implemented

## Problem

Prompts are the product of this orchestrator, but there is no way to see one before
spending an agent call on it.

Today the only prompt surface is post-hoc. Every invocation writes
`<role>.v<N>.prompt.md` (`runners/base.py:178`) and the detail pane's **prompt** tab
dumps that file into a `<pre>` (`app.js:378`). Three things are missing:

- **No pre-run view.** The file appears when the invocation starts. Tuning wording means
  launching a run to find out what you wrote.
- **No provenance.** A composed prompt is `base.md` + role system + `prompt_overrides` +
  the rendered task + a programmatic output contract. On screen it is one undifferentiated
  blob; you cannot tell which text came from which source.
- **No indication of which file won.** `resolve_prompt_file` searches
  `ORCHESTRA_PROMPTS` directories before the package and prefers `<role>.<vendor>.md`
  over `<role>.md`. Nothing surfaces the resolved path, so an override that is silently
  not being picked up looks identical to one that is.

## Scope

An **authoring** tool: see and tune what each role will be sent, without launching agents.
Editing happens in the browser and saves to the override directory.

Out of scope, deliberately — these belong to post-run forensics, which was deprioritised:

- Diffing a prompt against the previous iteration.
- Rendering against a real past invocation.
- Any change to the existing per-invocation prompt tab.

## Architecture

One seam in the loader, four endpoints, one new frontend module.

### The loader seam

`loader.render()` currently reads files and composes in a single function, so there is no
way to compose text that is not yet on disk — which is what live preview needs.

Extract a pure function:

```python
def compose(base_text: str, role_text: str, ctx: dict, override: str | None, role: str) -> PromptBundle
```

`render()` reduces to *resolve the files, read them, call `compose`*. Behaviour is
unchanged; `test_prompts.py` covers it already.

This matters beyond convenience. If preview reimplemented composition it would drift from
what runs actually send — the same class of duplication that `VERDICT_CONTRACT` exists to
prevent by being appended programmatically rather than written into four markdown files.
Preview must go through the code path the runs use.

### Endpoints

| Route | Behaviour |
|---|---|
| `GET /api/prompts` | Lists the five editable files — the four roles plus shared `base` — each with `name`, `resolved_path`, `origin` (`override` \| `package`) |
| `GET /api/prompts/{name}?vendor=` | Raw source of the file that currently wins resolution. `vendor` is ignored for `base` |
| `POST /api/prompts/preview` | Body: `{role, vendor, source, base_source, override, ctx_mode, item}`. Returns composed `{system, user}` |
| `PUT /api/prompts/{name}` | Body: `{vendor, source}`. Writes to the override directory |

Preview takes `source` and `base_source` from the request rather than from disk, so the
pane reflects the unsaved editor buffer.

### Write safety

The server binds localhost with **no authentication**, so writes get three independent
gates, each with its own test:

1. **Filename whitelist** — two patterns, because `base.md` and the role files resolve
   differently:
   - roles: `^(investigate|investigation_review|implement|code_review)(\.(claude|codex|cursor))?\.md$`
   - base: `^base\.md$` exactly.

   `resolve_base_file()` only ever looks for `base.md` — it has no vendor-variant branch,
   unlike `resolve_prompt_file()`. Permitting `base.codex.md` would let the UI write a
   file the loader will never read, which looks like a broken save. Anything not matching
   is `400`.
2. **Containment** — resolve the target path, then assert its parent equals the resolved
   override directory. Blocks traversal independently of the whitelist.
3. **No override dir, no writes** — `409` with an explanatory message, never a fallback to
   the package directory. Writing into the installed package is precisely what
   `ORCHESTRA_PROMPTS` exists to prevent: `pip install --upgrade` would silently discard
   the work.

### Configuration

The override directory comes from the existing `ORCHESTRA_PROMPTS` environment variable,
plus two additions:

- a `--prompts-dir` flag on `orchestra serve`
- a `prompts_dir` key added to `_SERVER_KEYS` in `config.py`

`_SERVER_KEYS` is an allow-list, so the key must be added explicitly or a config file
setting it raises `ConfigError`.

### Preview context

A `SAMPLE_CTX` constant supplies every key `work_item._ctx()` builds at runtime — `item`,
`repo`, `worktree`, `iteration`, `paths{investigation, diff, out, prior_investigation}`,
`prior_verdict` — in two variants:

- **first** — `prior_verdict` empty, `paths.prior_investigation` empty string.
- **after_rejection** — `prior_verdict` populated with blocking items,
  `paths.prior_investigation` set, so the `{% if prior_verdict %}` branch renders.

The sample item is editable in a side panel. `SAMPLE_CTX` must stay complete: templates
render with `StrictUndefined`, so a key present in `_ctx()` but absent here makes preview
fail on a prompt that would run fine.

**Template errors are shown, not thrown.** The preview endpoint catches Jinja errors and
returns the message as the preview body. Seeing `'item' has no attribute 'titel'` in the
pane is the point — it is the same error a real run would hit, surfaced before an agent
call is spent on it.

### Frontend

The sidebar gains a `runs / prompts` toggle.

New file `prompts.js`. `app.js` is already 500 lines of vanilla DOM code with no build
step; this view has its own state and lifecycle, and folding it in would bury the run view.

Layout: source editor left, composed output right, preview debounced on input. The
composed pane visually delimits its four sources — base system, role system, override,
task + contract — so provenance is readable at a glance. The save button is disabled when
no override directory is configured, showing that reason rather than failing silently.

## Testing

Python follows the existing per-module layout:

- `test_prompts.py` — `compose()` unit tests; `render()` still produces identical output;
  `SAMPLE_CTX` covers every key `_ctx()` returns.
- `test_server.py` — whitelist rejection, traversal rejection, the no-override-dir refusal,
  preview against both context variants, and preview returning a template error as body
  rather than a 500.
- `test_config.py` — `prompts_dir` accepted in `[server]`.

There is no JS test infrastructure in this repo and this design does not add any. The
frontend is verified by driving the running server.

## Risks

- **Jinja is not a sandbox.** Preview renders text the user typed, and
  `Template().render()` can reach Python internals. This grants no privilege the user does
  not already have — they can edit the same files directly — but it is another reason the
  port must never leave localhost, alongside `/api/file` serving anything under
  `runs_root`.
- **`SAMPLE_CTX` drifting from `_ctx()`.** A key added to `_ctx()` and not here makes
  preview fail on a prompt that runs fine. The test asserting the two agree is what keeps
  this honest.
