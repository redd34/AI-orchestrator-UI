# Prompt workbench — design

**Date:** 2026-07-26
**Status:** approved; revised after staff review, ready for an implementation plan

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

The per-task **Files** and **Interfaces** blocks that `AGENTS.md` requires belong to the
implementation plan, not here: `AGENTS.md:11` locates them in `docs/superpowers/plans/`,
and duplicating file lanes across two documents invites the two to drift.

## Architecture

One seam in the loader, four endpoints, one new frontend module.

### The loader seam

`loader.render()` currently reads files and composes in a single function, so there is no
way to compose text that is not yet on disk — which is what live preview needs.

Extract a pure function returning a **structured composition**, not a bare bundle:

```python
@dataclass(frozen=True)
class Composition:
    segments: tuple[Segment, ...]   # ordered; each carries channel + source
    bundle: PromptBundle            # exactly what a runner sends

@dataclass(frozen=True)
class Segment:
    source: Literal["base_system", "role_system", "override_system", "task", "contract"]
    channel: Literal["system", "user"]
    text: str

def compose(base_text: str, role_text: str, ctx: dict,
            override: str | None, role: str) -> Composition
```

`render()` reduces to *resolve the files, read them, call `compose`, return
`composition.bundle`*. Behaviour is unchanged; `test_prompts.py` covers it already.

Returning only `PromptBundle` would leave the frontend to reconstruct provenance by
string-matching the composed text against its inputs — fragile, and wrong the moment a
prompt legitimately contains a substring of another. The five sources are the API model.
The programmatic contract is a **fifth source**, distinct from the role task: it comes from
`VERDICT_CONTRACT`/`REPORT_CONTRACT` in code, not from any file the user can edit, and
labelling it as part of the task would tell the user to go looking for text they cannot
find.

This matters beyond convenience. If preview reimplemented composition it would drift from
what runs actually send — the same class of duplication that `VERDICT_CONTRACT` exists to
prevent by being appended programmatically rather than written into four markdown files.
Preview must go through the code path the runs use.

### Template sandboxing

`compose()` renders through `jinja2.sandbox.SandboxedEnvironment(undefined=StrictUndefined)`
— in the **shared** path, so preview and production are identical.

This is not defence-in-depth; it is the trust boundary. Preview renders template text
arriving over HTTP on an unauthenticated port, and `Template().render()` can reach Python
internals. The argument that "the user could edit these files anyway" is wrong: the
requestor is not proven to be the user. A malicious page in the user's browser can POST to
`127.0.0.1:8321`, and while a JSON body normally triggers a CORS preflight that fails, DNS
rebinding makes the attacker's origin *be* localhost and defeats CORS entirely. The payoff
is remote code execution, so localhost binding buys nothing.

`StrictUndefined` is preserved so a typo'd variable stays a loud error. Every construct the
shipped prompts use — `item.title`, `item.acceptance`, `paths.get(...)`,
`prior_verdict.blocking` — is legal under the sandbox.

Additional gates on the mutating and preview routes: **Host-header validation** (reject a
`Host` that is not localhost, which is what actually stops DNS rebinding), and **bounded
request and response sizes**.

> **Pre-existing exposure, out of scope for this design.** The same rebinding vector already
> reaches `POST /api/runs` (launches an agent against an arbitrary repo path) and
> `DELETE /api/runs/{run_id}` (destructive), with no preview endpoint involved. Host-header
> validation applied server-wide would close all of it. Recorded here because this review
> surfaced it; it is not introduced by this feature.

### Resource model

One model, used everywhere. The earlier draft mixed a logical role with a literal filename,
which left `{name}` ambiguous:

- **Logical role** — `investigate`, `investigation_review`, `implement`, `code_review`,
  plus `base`. Used for reads, always paired with a vendor, because a role has no single
  resolved path independent of vendor.
- **Literal filename** — `implement.codex.md`. Used for writes, so "save the generic file"
  versus "save a vendor-specific variant" is an explicit choice in the UI rather than an
  inference from a `vendor` parameter.

### Endpoints

| Route | Behaviour |
|---|---|
| `GET /api/prompts?vendor=` | For each of the five logical prompts: `role`, `resolved_name`, `resolved_path`, `origin` (`override` \| `package`), `digest`, and the candidate filenames that could be written |
| `GET /api/prompts/{role}?vendor=` | Raw source of the file that wins resolution for that vendor, plus `resolved_name` and `digest`. `vendor` is ignored for `base` |
| `POST /api/prompts/preview` | Typed body; returns a discriminated result |
| `PUT /api/prompts/file/{filename}` | Body: `{source, digest}`. Writes to the writable root. Takes no `vendor` |

Preview takes `source` and `base_source` from the request rather than from disk, so the
pane reflects the unsaved editor buffer.

Request and response models are typed, with enum validation for `role`, `vendor` and
`ctx_mode`, and bounded source length:

```python
class PreviewRequest(BaseModel):
    role: Role                      # enum
    vendor: Vendor                  # enum
    source: str                     # bounded
    base_source: str                # bounded
    override: str | None = None
    ctx_mode: Literal["first", "after_rejection"]
    item: dict | None = None        # validated as WorkItem

# response: {"ok": true, "system": ..., "user": ..., "segments": [...]}
#        or {"ok": false, "error": "..."}
```

The endpoint catches **`jinja2.TemplateError` subclasses only**. A `KeyError` or
`AttributeError` from our own code is a bug and must surface as a 500, not be dressed up as
a successful preview whose body happens to contain an error message.

### Write safety

The server binds localhost with **no authentication**, so writes get four independent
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
   writable root. Blocks traversal independently of the whitelist.
3. **No writable root, no writes** — `409` with an explanatory message, never a fallback to
   the package directory. Writing into the installed package is precisely what
   `ORCHESTRA_PROMPTS` exists to prevent: `pip install --upgrade` would silently discard
   the work. A writable root that resolves to the packaged `PROMPTS_DIR` is **rejected even
   when explicitly configured**, for the same reason.
4. **Stale-write conflict** — `GET` returns a content digest; `PUT` must send it back and is
   rejected with `409` if the file changed underneath. Prevents two browser tabs silently
   overwriting each other.

**Saves are atomic.** Write a UTF-8 temporary file in the same directory, flush, then
`os.replace`. The loader hot-reads prompt files on every call (`loader.py:38`), so a live
run can read a file mid-write; an in-place `write_text()` can hand a truncated prompt to an
agent.

### Configuration

Precedence for the single **writable root**, highest first:

1. `--prompts-dir` on `orchestra serve`
2. `[server].prompts_dir` in the config file
3. the first entry of `ORCHESTRA_PROMPTS`

That root is prepended to the existing search path and de-duplicated, so it also wins
resolution. `_SERVER_KEYS` in `config.py` is an allow-list, so `prompts_dir` must be added
explicitly or a config file setting it raises `ConfigError`.

**The effective value must reach spawned agents.** `_spawn_detached` (`server.py:56`) calls
`Popen` with no `env=`, so children inherit the server's environment. The existing
`ORCHESTRA_PROMPTS` route therefore propagates already — but `--prompts-dir` and
`[server].prompts_dir` set nothing in the environment, so a run launched from the web UI
would render *different prompts* from the ones the workbench previewed and saved, with no
error anywhere. Whichever route wins, the server writes the effective value into the
environment its children inherit. This is the single most important correctness property in
this design: without it the feature silently lies.

### Preview context

A **per-request factory**, not a module-level dict — the sample item is user-editable, and a
shared mutable constant would leak one request's edits into the next.

It supplies every key `work_item._ctx()` builds at runtime — `item`, `repo`, `worktree`,
`iteration`, `paths{investigation, diff, out, prior_investigation}`, `prior_verdict` — in
two variants:

- **first** — `prior_verdict` empty, `paths.prior_investigation` empty string.
- **after_rejection** — `prior_verdict` populated with a **complete `Verdict.model_dump()`**,
  `paths.prior_investigation` set, so the `{% if prior_verdict %}` branch renders.

The full verdict matters: `_ctx()` supplies one, so a future template reading `confidence`,
`rationale` or `resolved_from_prior` would work in production and fail only in preview if
the sample carried `blocking` alone.

The editable item is validated as a `WorkItem` before rendering, so a malformed sample is a
clear `400` rather than a confusing template error.

A test compares the sample and runtime context **shapes recursively**, including every
`paths` key. Templates render with `StrictUndefined`, so a key present in `_ctx()` but
absent here makes preview fail on a prompt that would run fine.

**Template errors are shown, not thrown.** Preview returns `{ok: false, error}` and the pane
displays it. Seeing `'item' has no attribute 'titel'` is the point — it is the same error a
real run would hit, surfaced before an agent call is spent on it.

### Frontend

The sidebar gains a `runs / prompts` toggle.

New file `prompts.js`, loaded **after** `app.js` as a classic script. `app.js` is a classic
script with private run-view state, not an ES module; converting both to modules is a
larger change than this feature warrants and would touch every line of run-view wiring. The
two share nothing but the DOM and the `/api` prefix. If a shared helper is genuinely needed,
it gets promoted to a third file both load — not exported across an ad-hoc boundary.

`app.js` is already 500 lines; folding this view's state and lifecycle into it would bury
the run view.

Layout: source editor left, composed output right, preview debounced on input. The composed
pane renders one delimited block per `segment` returned by the API — base system, role
system, override, task, contract — so provenance is read from the response, never inferred.

The prompt list and the supported vendor variants are rendered from `GET /api/prompts`.
They are not restated as a constant in JavaScript: a second copy of the role list is a
second thing to forget when a role is added.

The save button is disabled when no writable root is configured, showing that reason rather
than failing silently.

## Testing

Python follows the existing per-module layout.

`test_prompts.py`:
- `compose()` unit tests; `render()` still produces identical output.
- **Preview output is byte-identical to production `render()` for every role and vendor.**
  This is the anti-drift guarantee the whole design rests on.
- Segment concatenation per channel equals the returned `system` / `user`.
- Sample and runtime context shapes agree recursively.
- Sandbox regression: known Python-internals payloads cannot access or call unsafe
  attributes.
- Generic versus vendor-specific resolution across multiple search directories.

`test_server.py`:
- Whitelist rejection, traversal rejection, no-writable-root refusal, packaged-directory
  refusal.
- Stale-digest conflict.
- Atomic replacement while a reader is active.
- Save, then resolve/render sees the new file.
- Preview against both context variants; template error returns `{ok: false}`, not a 500;
  a non-template error still raises.
- Host-header rejection on mutating and preview routes.
- Spawned `run` / `resume` inherit the effective `ORCHESTRA_PROMPTS`.

`test_config.py` — `prompts_dir` accepted in `[server]`.
`test_cli.py` — `--prompts-dir` flag, and flag > config > env precedence.

There is no JS test infrastructure in this repo and this design does not add any. The
frontend is covered by a repeatable manual checklist, which is its only coverage:

1. Switch role and vendor; the resolved path and origin badge change to match.
2. Edit without saving; the preview updates and the file on disk does not.
3. Introduce a template typo; the error appears in the pane and is recoverable.
4. Save; reload; the source persists and origin flips to `override`.
5. Edit the same file in a second tab and save; the stale tab's save is rejected.
6. Launch a run and confirm its `*.prompt.md` matches the preview exactly.

## Risks

- **`SAMPLE_CTX` drifting from `_ctx()`.** A key added to `_ctx()` and not to the factory
  makes preview fail on a prompt that runs fine. The recursive shape test is what keeps
  this honest.
- **Sandbox rejecting a legitimate construct.** `SandboxedEnvironment` blocks attribute
  access the plain environment allows. Nothing in the shipped prompts is affected, but a
  user's own template could be. The failure is loud and appears in preview, which is the
  right place for it.
- **Two sources of truth for the writable root.** Flag, config and env all feed one value.
  The precedence test and the child-environment test are what stop them diverging.
