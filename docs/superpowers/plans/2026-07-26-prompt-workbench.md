# Prompt Workbench + Run-wide Skip Investigation — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give the operator a run-wide switch to skip the investigation loop, and a browser workbench that shows exactly what each agent will be sent — before an agent call is spent.

**Architecture:** One pure `compose()` seam in `prompts/loader.py` serves both production `render()` and the preview endpoint, so the workbench can never display a prompt that differs from what a runner sends. Four read/write endpoints in `server.py` sit on top of it. The frontend is a second classic script, `static/prompts.js`, loaded after `app.js` and sharing only the DOM and the `/api` prefix.

**Tech Stack:** Python 3.13, FastAPI, Pydantic v2, Jinja2 (`SandboxedEnvironment`), LangGraph, Typer, pytest. Vanilla DOM JavaScript, no build step, no framework.

## Global Constraints

- **Never add a dependency.** Everything needed is already in `pyproject.toml`; `jinja2.sandbox` ships with Jinja2. `pyproject.toml` is not modified by any task in this plan.
- **`schemas.py` is modified only by Task 1.** Every later task consumes its types and must not edit it.
- **Prompt files are hot-read on every call** (`loader.py:38`). Any write to one must be atomic.
- **Preview output must be byte-identical to production `render()`.** This is the property the whole design rests on; Task 5 tests it and no later task may weaken it.
- **The server binds localhost with no authentication.** Mutating and preview routes validate the `Host` header.
- **Existing behaviour is preserved.** `uv run pytest -q` currently reports `355 passed, 1 deselected`. Every task ends green, with the count rising and never falling.
- **Commit after every task.** Message style follows the repo: lowercase `type: summary`, body explaining *why*.

---

# Design direction (Waves 3–6)

The existing UI is a disciplined dark terminal: `#11141a` ground, monospace everywhere, one blue accent, semantic green/amber/red. The workbench extends that language rather than competing with it.

**The signature element is the provenance stack.** A composed prompt is five layers of text from five different origins. The composed pane renders them as continuous strata — not cards, not boxes — each with a persistent 2px left rule in its own hue and a small label in the gutter. It reads as one prompt while showing every seam.

**Structure encodes something true.** The two layers the operator cannot edit — the programmatic output contract, and anything resolved from the shipped package — carry a *dashed* left rule. Solid means yours; dashed means generated or inherited. That distinction is the one thing a person tuning prompts most needs to know, so it earns the only structural device on the page.

**Type does the chrome/content split.** Content stays monospace, because it is code-adjacent text being edited. Chrome — gutter labels, origin badges, the role list — switches to `system-ui` at 11px, uppercase, with letter-spacing. Two faces, one job each.

**Palette** — five source hues, added as CSS variables, all desaturated into the existing family so nothing shouts:

```
--src-base:     #7c8598   slate      the foundation everyone inherits
--src-role:     #6ea8fe   blue       the role file (reuses --accent)
--src-override: #f5a524   amber      your override, the thing you changed
--src-task:     #b48ead   mauve      the rendered task
--src-contract: #4cc38a   green      generated, never editable (dashed rule)
```

**The one risk worth taking:** focusing a stratum in the composed pane dims the others to 45% and highlights the editor region that produced it. Tuning a prompt means asking "which of these five things do I change?" — this answers it directly. It is the memorable interaction and it is genuinely useful, which is the bar.

**Quality floor, unannounced:** visible keyboard focus on every control, `prefers-reduced-motion` respected on the dim transition, the split pane collapsing to stacked at narrow widths.

---

# Wave 1 — Run-wide skip investigation

**You can test this at the end of Wave 1.** Restart the server, open the new-run dialog, tick *Skip investigation*, launch against a scratch repo, and watch items go straight to `implement` with no investigation gate.

### Task 1: `skip_investigation` default on the run

**Files:**
- Modify: `src/orchestra/schemas.py` (add one field to `RunState`)
- Modify: `src/orchestra/graph.py:110-144` (`normalize_items`), `:282`, `:330`, `:352`
- Test: `tests/test_graph.py`

**Interfaces:**
- Consumes: `WorkItem` (`schemas.py:104`), which already has `skip_investigation: bool = False`.
- Produces: `normalize_items(raw: Any, *, default_skip: bool = False) -> list[dict]`, and `RunState["skip_investigation"]: bool`. Wave 1 Tasks 2–3 depend on both.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_graph.py
from orchestra.graph import normalize_items


def test_default_skip_applies_when_item_is_silent():
    items = normalize_items([{"title": "a"}], default_skip=True)
    assert items[0]["skip_investigation"] is True


def test_default_skip_is_false_by_default():
    items = normalize_items([{"title": "a"}])
    assert items[0]["skip_investigation"] is False


def test_explicit_item_value_beats_the_run_default():
    # An operator who skips the whole run but wants one item investigated must win.
    items = normalize_items(
        [{"title": "a", "skip_investigation": False}, {"title": "b"}],
        default_skip=True,
    )
    assert items[0]["skip_investigation"] is False
    assert items[1]["skip_investigation"] is True


def test_explicit_true_survives_a_false_default():
    items = normalize_items([{"title": "a", "skip_investigation": True}], default_skip=False)
    assert items[0]["skip_investigation"] is True
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_graph.py -k skip -v`
Expected: FAIL — `normalize_items() got an unexpected keyword argument 'default_skip'`

- [ ] **Step 3: Implement**

In `src/orchestra/graph.py`, change the signature and the one line that sets the flag:

```python
def normalize_items(raw: Any, *, default_skip: bool = False) -> list[dict]:
    """Coerce anything item-shaped into valid `WorkItem` dicts with unique ids.

    `default_skip` is the run-wide setting. An item that says nothing takes it; an item
    that carries an explicit value keeps it, so "skip everything except this one" works.
    """
```

Inside the loop, replace `skip_investigation=bool(entry.get("skip_investigation")),` with:

```python
            explicit = entry.get("skip_investigation")
            skip = default_skip if explicit is None else bool(explicit)
```

and pass `skip_investigation=skip` to the `WorkItem(...)` call.

Thread the run setting through all three call sites:

```python
# graph.py:282, in load_items
items = normalize_items(raw, default_skip=bool(state.get("skip_investigation")))

# graph.py:330, in master_decompose
items = normalize_items(
    (result.parsed or {}).get("items"),
    default_skip=bool(state.get("skip_investigation")),
)

# graph.py:352, at the items gate
return {"items": normalize_items(edited, default_skip=bool(state.get("skip_investigation")))}
```

In `src/orchestra/schemas.py`, add one field to `RunState` beside `max_iterations`:

```python
    skip_investigation: bool
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/test_graph.py -v` — Expected: PASS
Run: `uv run pytest -q` — Expected: full suite green, count up by 4

- [ ] **Step 5: Commit**

```bash
git add src/orchestra/schemas.py src/orchestra/graph.py tests/test_graph.py
git commit -m "feat: run-wide skip_investigation default

The per-item flag already existed; this is the run-level default that
feeds it. An explicit per-item value still wins, so 'skip everything
except this one' is expressible."
```

### Task 2: CLI flag and config key

**Files:**
- Modify: `src/orchestra/cli.py` (the `run` command)
- Modify: `src/orchestra/config.py:36` (`_DEFAULT_KEYS`)
- Test: `tests/test_cli.py`, `tests/test_config.py`

**Interfaces:**
- Consumes: `RunState["skip_investigation"]` from Task 1.
- Produces: `orchestra run --skip-investigation`; `[defaults] skip_investigation` in `orchestra.toml`. Task 3 mirrors the flag from the web UI.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_config.py
def test_defaults_accepts_skip_investigation(tmp_path):
    cfg = tmp_path / "orchestra.toml"
    cfg.write_text("[defaults]\nskip_investigation = true\n", encoding="utf-8")
    assert load_config(cfg)["defaults"]["skip_investigation"] is True
```

```python
# tests/test_cli.py — follow the invocation style already used by the run-command tests
def test_run_flag_sets_skip_investigation(monkeypatch, tmp_path):
    captured = {}
    monkeypatch.setattr("orchestra.cli._invoke_run", lambda state, **kw: captured.update(state))
    invoke_run_cli(["--repo", str(tmp_path), "--goal", "g", "--skip-investigation"])
    assert captured["skip_investigation"] is True


def test_run_without_flag_falls_back_to_config(monkeypatch, tmp_path):
    (tmp_path / "orchestra.toml").write_text(
        "[defaults]\nskip_investigation = true\n", encoding="utf-8")
    captured = {}
    monkeypatch.setattr("orchestra.cli._invoke_run", lambda state, **kw: captured.update(state))
    invoke_run_cli(["--repo", str(tmp_path), "--goal", "g",
                    "--config", str(tmp_path / "orchestra.toml")])
    assert captured["skip_investigation"] is True
```

> Match the existing monkeypatch target and helper names in `tests/test_cli.py` rather than
> introducing new ones — read the neighbouring run-command tests first and mirror them.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_cli.py tests/test_config.py -k skip -v`
Expected: FAIL — `ConfigError: unknown key 'skip_investigation'`, and `No such option: --skip-investigation`

- [ ] **Step 3: Implement**

In `config.py:36`, extend the allow-list:

```python
_DEFAULT_KEYS = frozenset(
    {"base_ref", "gates", "max_iterations", "max_parallel", "runs_root", "repo",
     "skip_investigation"}
)
```

In `cli.py`, add the option to the `run` command, following the shape of `--max-iterations`:

```python
    skip_investigation: Annotated[
        bool | None,
        typer.Option(
            "--skip-investigation/--no-skip-investigation",
            help="Send every item straight to implement, skipping the investigation loop.",
        ),
    ] = None,
```

`None` means "unset", so the config file can supply it. Resolve it where the other defaults
are resolved and put it into the graph state:

```python
    state["skip_investigation"] = bool(
        skip_investigation
        if skip_investigation is not None
        else defaults.get("skip_investigation", False)
    )
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/test_cli.py tests/test_config.py -v` — Expected: PASS
Run: `uv run pytest -q` — Expected: green

- [ ] **Step 5: Commit**

```bash
git add src/orchestra/cli.py src/orchestra/config.py tests/test_cli.py tests/test_config.py
git commit -m "feat: --skip-investigation flag and [defaults] key

Tri-state flag: unset lets the config file decide, so --no-skip-investigation
can override a project default that turns it on."
```

### Task 3: The checkbox in the new-run dialog

**Files:**
- Modify: `src/orchestra/server.py` (`LaunchRequest:94-107`, `launch_run:438-470`)
- Modify: `src/orchestra/static/index.html` (the `#new-run-form`)
- Modify: `src/orchestra/static/app.js` (the launch payload)
- Test: `tests/test_server.py`

**Interfaces:**
- Consumes: `orchestra run --skip-investigation` from Task 2.
- Produces: `LaunchRequest.skip_investigation: bool = False`. Nothing later depends on it.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_server.py
def test_launch_passes_skip_investigation_to_the_cli(client, spawned):
    client.post("/api/runs", json={
        "repo": "/tmp/x", "goal": "g", "skip_investigation": True,
    })
    assert "--skip-investigation" in spawned.argv


def test_launch_omits_the_flag_when_not_asked(client, spawned):
    client.post("/api/runs", json={"repo": "/tmp/x", "goal": "g"})
    assert "--skip-investigation" not in spawned.argv
```

> `client` and `spawned` are the fixtures the existing server tests use — `SPAWN` is already
> monkeypatchable at `server.py:59`. Reuse them; do not invent new fixtures.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_server.py -k skip_investigation -v`
Expected: FAIL — `--skip-investigation` not in argv

- [ ] **Step 3: Implement**

Add the field to `LaunchRequest`:

```python
    skip_investigation: bool = False
```

In `launch_run`, beside the other flags:

```python
        if request.skip_investigation:
            argv.append("--skip-investigation")
```

In `index.html`, add the control inside `#new-run-form`, directly after the Gates field:

```html
        <label class="check"><input name="skip_investigation" type="checkbox">
          Skip investigation — every item goes straight to implement</label>
```

In `app.css`, so a checkbox does not inherit the full-width input rule:

```css
dialog label.check { display: flex; gap: 8px; align-items: center; }
dialog label.check input { width: auto; margin: 0; }
```

In `app.js`, in the launch payload builder:

```js
    skip_investigation: form.skip_investigation.checked,
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/test_server.py -v` — Expected: PASS
Run: `uv run pytest -q` — Expected: green

- [ ] **Step 5: Verify in the browser**

```bash
uv run orchestra serve
```

Open http://127.0.0.1:8321, click **+ new run**, confirm the checkbox renders and sits with
the other fields. Launch against a scratch repo with one item and confirm the item's first
invocation is `implement`, not `investigate`, and that no investigation gate appears.

- [ ] **Step 6: Commit**

```bash
git add src/orchestra/server.py src/orchestra/static/index.html \
        src/orchestra/static/app.js src/orchestra/static/app.css tests/test_server.py
git commit -m "feat: skip investigation from the new-run dialog"
```

---

# Wave 2 — The composition seam

**Nothing visible changes in this wave.** It is the foundation every later wave stands on, and its tests are what stop the workbench ever showing a prompt that differs from what runs.

### Task 4: `compose()` returning structured segments

**Files:**
- Modify: `src/orchestra/prompts/loader.py`
- Test: `tests/test_prompts.py`

**Interfaces:**
- Consumes: `PromptBundle` (`schemas.py:51`).
- Produces, all imported from `orchestra.prompts.loader` by Tasks 5, 7, 9:

```python
SegmentSource = Literal["base_system", "role_system", "override_system", "task", "contract"]

@dataclass(frozen=True)
class Segment:
    source: SegmentSource
    channel: Literal["system", "user"]
    text: str

@dataclass(frozen=True)
class Composition:
    segments: tuple[Segment, ...]
    bundle: PromptBundle

def compose(base_text: str, role_text: str, ctx: dict,
            override: str | None, role: str) -> Composition
```

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_prompts.py
from orchestra.prompts.loader import compose, render


def test_segments_carry_their_source_in_order():
    c = compose("# System\nBASE", "# System\nROLE\n# Task\nTASK",
                {}, "OVERRIDE", "implement")
    assert [s.source for s in c.segments] == [
        "base_system", "role_system", "override_system", "task", "contract"]


def test_segment_text_concatenates_to_the_bundle():
    c = compose("# System\nBASE", "# System\nROLE\n# Task\nTASK",
                {}, "OVERRIDE", "implement")
    system = "\n\n".join(s.text for s in c.segments if s.channel == "system")
    assert system == c.bundle.system
    user = "".join(s.text for s in c.segments if s.channel == "user")
    assert user == c.bundle.user


def test_override_segment_is_absent_when_there_is_no_override():
    c = compose("# System\nBASE", "# System\nROLE\n# Task\nTASK", {}, None, "implement")
    assert "override_system" not in [s.source for s in c.segments]


def test_review_roles_get_the_verdict_contract():
    c = compose("# System\nB", "# System\nR\n# Task\nT", {}, None, "code_review")
    contract = next(s for s in c.segments if s.source == "contract")
    assert "Output contract" in contract.text
    assert '"approved"' in contract.text


def test_producer_roles_get_the_report_contract():
    c = compose("# System\nB", "# System\nR\n# Task\nT", {}, None, "implement")
    contract = next(s for s in c.segments if s.source == "contract")
    assert "markdown and nothing else" in contract.text
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_prompts.py -k segment -v`
Expected: FAIL — `ImportError: cannot import name 'compose'`

- [ ] **Step 3: Implement**

In `loader.py`, add the types and the pure function, then reduce `render()` to a caller.
The `_split_sections`, `_tpl` and `_read` helpers are unchanged.

```python
from dataclasses import dataclass
from typing import Literal

SegmentSource = Literal[
    "base_system", "role_system", "override_system", "task", "contract"
]


@dataclass(frozen=True)
class Segment:
    """One contiguous piece of a composed prompt, labelled with where it came from."""

    source: SegmentSource
    channel: Literal["system", "user"]
    text: str


@dataclass(frozen=True)
class Composition:
    """`bundle` is exactly what a runner sends. `segments` is the same text, labelled.

    The UI must never reconstruct provenance by string-matching the composed output
    against its inputs: a prompt may legitimately contain a substring of another.
    """

    segments: tuple[Segment, ...]
    bundle: PromptBundle


def compose(
    base_text: str,
    role_text: str,
    ctx: dict,
    override: str | None,
    role: str,
) -> Composition:
    """Compose a prompt from text already in hand. No filesystem access.

    Reading files is `render`'s job. Keeping this pure is what lets the workbench
    preview an unsaved editor buffer through the identical code path a run uses.
    """
    base_system, _ = _split_sections(base_text)
    role_system, role_task = _split_sections(role_text)

    segments: list[Segment] = []
    rendered_base = _tpl(base_system, ctx)
    if rendered_base:
        segments.append(Segment("base_system", "system", rendered_base))
    rendered_role = _tpl(role_system, ctx)
    if rendered_role:
        segments.append(Segment("role_system", "system", rendered_role))
    if override and override.strip():
        segments.append(Segment("override_system", "system", override.strip()))

    contract = VERDICT_CONTRACT if role in _REVIEW_ROLES else REPORT_CONTRACT
    task_text = _tpl(role_task, ctx).strip() + "\n"
    segments.append(Segment("task", "user", task_text))
    segments.append(Segment("contract", "user", contract))

    return Composition(
        segments=tuple(segments),
        bundle=PromptBundle(
            system="\n\n".join(s.text for s in segments if s.channel == "system"),
            user="".join(s.text for s in segments if s.channel == "user"),
        ),
    )


def render(role: str, vendor: str, ctx: dict, override: str | None = None) -> PromptBundle:
    """Compose the prompt for `role` as executed by `vendor`, reading from disk."""
    return compose(
        _read(resolve_base_file()),
        _read(resolve_prompt_file(role, vendor)),
        ctx,
        override,
        role,
    ).bundle
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/test_prompts.py -v` — Expected: PASS, including every pre-existing
`render()` test unchanged. If any pre-existing test fails, `compose` has changed behaviour —
fix `compose`, never the test.

Run: `uv run pytest -q` — Expected: green

- [ ] **Step 5: Commit**

```bash
git add src/orchestra/prompts/loader.py tests/test_prompts.py
git commit -m "refactor: extract compose() from render()

render() now reads files and delegates. The pure seam is what lets preview
compose an unsaved buffer through the exact code path a run uses, instead
of reimplementing composition and drifting from it."
```

### Task 5: Sandbox the template environment

**Files:**
- Modify: `src/orchestra/prompts/loader.py:172-177` (`_tpl`)
- Test: `tests/test_prompts.py`

**Interfaces:**
- Consumes: `compose()` from Task 4.
- Produces: no new signature. `_tpl` renders through `SandboxedEnvironment`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_prompts.py
import pytest
from jinja2.exceptions import SecurityError

from orchestra.prompts.loader import compose


def test_sandbox_blocks_python_internals():
    with pytest.raises(SecurityError):
        compose("# System\n{{ item.__class__.__mro__ }}", "# System\nR\n# Task\nT",
                {"item": {"title": "t"}}, None, "implement")


@pytest.mark.parametrize("snippet", [
    "{{ item.title }}",
    "{% for a in item.acceptance %}{{ a }}{% endfor %}",
    '{{ paths.get("prior_investigation") }}',
    "{% if prior_verdict %}{{ prior_verdict.blocking[0].what }}{% endif %}",
])
def test_sandbox_allows_every_construct_the_shipped_prompts_use(snippet):
    ctx = {
        "item": {"title": "t", "acceptance": ["a"]},
        "paths": {"prior_investigation": "p"},
        "prior_verdict": {"blocking": [{"what": "w"}]},
    }
    c = compose(f"# System\n{snippet}", "# System\nR\n# Task\nT", ctx, None, "implement")
    assert c.bundle.system
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_prompts.py -k sandbox -v`
Expected: FAIL — `DID NOT RAISE SecurityError`

- [ ] **Step 3: Implement**

In `loader.py`, replace the direct `Template` use. Delete the `Template` import and add:

```python
from jinja2 import StrictUndefined
from jinja2.sandbox import SandboxedEnvironment

# Preview renders template text that arrived over HTTP on an unauthenticated port, and a
# plain jinja2.Template can reach Python internals. "The user could edit the file anyway"
# is not a trust boundary: the requestor is not proven to be the user, and DNS rebinding
# defeats the CORS preflight that would otherwise stop a malicious page. The environment is
# shared with production so preview stays byte-identical.
_ENV = SandboxedEnvironment(undefined=StrictUndefined, keep_trailing_newline=True)


def _tpl(text: str, ctx: dict) -> str:
    """StrictUndefined: a missing context key is a loud error, not a silent blank."""
    rendered = _ENV.from_string(text).render(**ctx)
    # A skipped {% if %} block leaves its surrounding newlines behind; collapse the gaps
    # so a prompt with no prior verdict does not arrive full of holes.
    return _BLANK_RUN.sub("\n\n", rendered)
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/test_prompts.py -v` — Expected: PASS
Run: `uv run pytest -q` — Expected: green. Every existing prompt test passing here is the
evidence that the sandbox accepts all four shipped prompt files.

- [ ] **Step 5: Commit**

```bash
git add src/orchestra/prompts/loader.py tests/test_prompts.py
git commit -m "fix: render prompts in a Jinja sandbox

Preview will render HTTP-supplied templates on an unauthenticated port.
Shared with production so the two cannot diverge; StrictUndefined kept so
a typo stays a loud error."
```

---

# Wave 3 — The workbench, read-only

**You can test this at the end of Wave 3.** A `prompts` view listing all five files, showing which one wins for each vendor and whether it came from your override directory or the package, with its source on screen. No preview and no editing yet.

### Task 6: Resolution metadata in the loader

**Files:**
- Modify: `src/orchestra/prompts/loader.py`
- Test: `tests/test_prompts.py`

**Interfaces:**
- Consumes: `prompt_search_path()`, `resolve_prompt_file()`, `resolve_base_file()` (existing).
- Produces:

```python
PROMPT_NAMES: tuple[str, ...] = (
    "base", "investigate", "investigation_review", "implement", "code_review")

def describe_prompt(name: str, vendor: str) -> dict
# {"role", "resolved_name", "resolved_path", "origin": "override"|"package",
#  "digest", "source", "candidates": [str, ...]}
```

Task 7 serves this verbatim; Task 13 re-reads `digest` to detect stale writes.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_prompts.py
from orchestra.prompts.loader import PROMPT_NAMES, describe_prompt


def test_describe_reports_package_origin_with_no_override(monkeypatch):
    monkeypatch.delenv("ORCHESTRA_PROMPTS", raising=False)
    d = describe_prompt("implement", "claude")
    assert d["origin"] == "package"
    assert d["resolved_name"] == "implement.md"
    assert d["source"].startswith("# System")
    assert d["candidates"] == ["implement.md", "implement.claude.md"]


def test_describe_reports_override_origin_and_new_digest(tmp_path, monkeypatch):
    before = describe_prompt("implement", "claude")
    (tmp_path / "implement.md").write_text("# System\nMINE\n# Task\nT", encoding="utf-8")
    monkeypatch.setenv("ORCHESTRA_PROMPTS", str(tmp_path))
    after = describe_prompt("implement", "claude")
    assert after["origin"] == "override"
    assert after["source"] == "# System\nMINE\n# Task\nT"
    assert after["digest"] != before["digest"]


def test_vendor_specific_file_wins_within_a_directory(tmp_path, monkeypatch):
    (tmp_path / "implement.md").write_text("# System\nGENERIC\n# Task\nT", encoding="utf-8")
    (tmp_path / "implement.codex.md").write_text("# System\nCODEX\n# Task\nT", encoding="utf-8")
    monkeypatch.setenv("ORCHESTRA_PROMPTS", str(tmp_path))
    assert describe_prompt("implement", "codex")["resolved_name"] == "implement.codex.md"
    assert describe_prompt("implement", "claude")["resolved_name"] == "implement.md"


def test_base_ignores_vendor_and_offers_one_candidate():
    d = describe_prompt("base", "codex")
    assert d["resolved_name"] == "base.md"
    assert d["candidates"] == ["base.md"]


def test_prompt_names_covers_every_role_plus_base():
    assert PROMPT_NAMES == (
        "base", "investigate", "investigation_review", "implement", "code_review")
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_prompts.py -k describe -v`
Expected: FAIL — `ImportError: cannot import name 'describe_prompt'`

- [ ] **Step 3: Implement**

```python
import hashlib

PROMPT_NAMES: tuple[str, ...] = (
    "base", "investigate", "investigation_review", "implement", "code_review",
)


def digest_of(text: str) -> str:
    """Content digest, so a save can be rejected when the file moved underneath."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def describe_prompt(name: str, vendor: str) -> dict:
    """Which file actually wins for (name, vendor), where it came from, and its text.

    `origin` is the question the UI exists to answer: an override that is silently not
    being picked up looks identical to one that is.
    """
    if name == "base":
        path = resolve_base_file()
        candidates = [BASE_FILE]
    else:
        path = resolve_prompt_file(name, vendor)
        candidates = [f"{name}.md", f"{name}.{vendor}.md"]
    source = _read(path)
    return {
        "role": name,
        "resolved_name": path.name,
        "resolved_path": str(path),
        "origin": "package" if path.parent == PROMPTS_DIR else "override",
        "digest": digest_of(source),
        "source": source,
        "candidates": candidates,
    }
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/test_prompts.py -v` — Expected: PASS
Run: `uv run pytest -q` — Expected: green

- [ ] **Step 5: Commit**

```bash
git add src/orchestra/prompts/loader.py tests/test_prompts.py
git commit -m "feat: describe_prompt() reports resolution and origin"
```

### Task 7: Read endpoints

**Files:**
- Modify: `src/orchestra/server.py`
- Test: `tests/test_server.py`

**Interfaces:**
- Consumes: `PROMPT_NAMES`, `describe_prompt` from Task 6.
- Produces: `GET /api/prompts?vendor=` → `{"vendor": str, "prompts": [describe_prompt(...) minus "source"]}`; `GET /api/prompts/{role}?vendor=` → the full `describe_prompt` dict. Tasks 8 and 14 consume both.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_server.py
def test_list_prompts_returns_all_five_without_bodies(client):
    body = client.get("/api/prompts?vendor=claude").json()
    assert [p["role"] for p in body["prompts"]] == [
        "base", "investigate", "investigation_review", "implement", "code_review"]
    assert "source" not in body["prompts"][0]
    assert body["prompts"][0]["origin"] in {"override", "package"}


def test_get_one_prompt_returns_its_source_and_digest(client):
    body = client.get("/api/prompts/implement?vendor=claude").json()
    assert body["resolved_name"] == "implement.md"
    assert body["source"].startswith("# System")
    assert len(body["digest"]) == 16


def test_unknown_prompt_name_is_404(client):
    assert client.get("/api/prompts/nope?vendor=claude").status_code == 404


def test_unknown_vendor_is_422(client):
    assert client.get("/api/prompts?vendor=hal9000").status_code == 422
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_server.py -k prompts -v`
Expected: FAIL — 404 on `/api/prompts`

- [ ] **Step 3: Implement**

```python
from orchestra.prompts.loader import PROMPT_NAMES, describe_prompt
from orchestra.schemas import Vendor

    @app.get("/api/prompts")
    def list_prompts(vendor: Vendor = "claude") -> dict:
        """Every prompt file, and which one wins for this vendor.

        Bodies are omitted: the list is a navigation aid, and five full prompts is a
        payload the sidebar has no use for.
        """
        prompts = []
        for name in PROMPT_NAMES:
            described = describe_prompt(name, vendor)
            described.pop("source")
            prompts.append(described)
        return {"vendor": vendor, "prompts": prompts}

    @app.get("/api/prompts/{role}")
    def get_prompt(role: str, vendor: Vendor = "claude") -> dict:
        if role not in PROMPT_NAMES:
            raise HTTPException(status_code=404, detail=f"unknown prompt {role!r}")
        return describe_prompt(role, vendor)
```

`Vendor` is a `Literal`, so FastAPI returns 422 for an unknown value with no extra code.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/test_server.py -v` — Expected: PASS
Run: `uv run pytest -q` — Expected: green

- [ ] **Step 5: Commit**

```bash
git add src/orchestra/server.py tests/test_server.py
git commit -m "feat: read endpoints for the prompt workbench"
```

### Task 8: The prompts view

**Files:**
- Create: `src/orchestra/static/prompts.js`
- Modify: `src/orchestra/static/index.html`, `src/orchestra/static/app.css`
- Test: manual, per the checklist below

**Interfaces:**
- Consumes: `GET /api/prompts`, `GET /api/prompts/{role}` from Task 7.
- Produces: `window.OrchestraPrompts = {mount(), show(), hide()}` — the only global it defines. Task 10 extends the same object; Task 14 adds the save path.

`prompts.js` is a classic script loaded **after** `app.js`. It shares nothing with `app.js`
but the DOM and the `/api` prefix, and defines exactly one global.

- [ ] **Step 1: Add the view scaffold to `index.html`**

Insert the nav toggle as the first child of `#sidebar > header`:

```html
        <nav id="view-switch">
          <button data-view="runs" class="active" type="button">runs</button>
          <button data-view="prompts" type="button">prompts</button>
        </nav>
```

Add the view itself as a sibling of `#main`, before the closing `</div>` of `#app`:

```html
    <section id="prompts-view" hidden>
      <header id="prompt-head">
        <div id="prompt-ident"></div>
        <label id="vendor-pick">vendor
          <select id="prompt-vendor">
            <option value="claude">claude</option>
            <option value="codex">codex</option>
            <option value="cursor">cursor</option>
          </select>
        </label>
      </header>
      <div id="prompt-panes">
        <section id="prompt-source"><textarea id="prompt-editor" spellcheck="false"></textarea></section>
        <section id="prompt-composed"><div id="composed-stack"></div></section>
      </div>
    </section>
```

Load the script after `app.js`:

```html
  <script src="/static/prompts.js"></script>
```

- [ ] **Step 2: Write `prompts.js`**

```js
/* The prompt workbench. A classic script, loaded after app.js; the two share only the
   DOM and the /api prefix. One global, so nothing here can collide with the run view. */
(() => {
  const $ = (sel) => document.querySelector(sel);
  const api = (path) => fetch(path).then((r) => {
    if (!r.ok) throw new Error(`${r.status} ${path}`);
    return r.json();
  });

  const state = { vendor: "claude", role: "implement", digest: null, list: [] };

  async function loadList() {
    const body = await api(`/api/prompts?vendor=${state.vendor}`);
    state.list = body.prompts;
    const ul = $("#run-list");
    ul.replaceChildren(...state.list.map((p) => {
      const li = document.createElement("li");
      li.className = p.role === state.role ? "selected" : "";
      const name = document.createElement("span");
      name.textContent = p.role;
      const badge = document.createElement("small");
      badge.className = `origin ${p.origin}`;
      badge.textContent = p.origin;
      li.append(name, badge);
      li.onclick = () => selectRole(p.role);
      return li;
    }));
  }

  async function selectRole(role) {
    state.role = role;
    const body = await api(`/api/prompts/${role}?vendor=${state.vendor}`);
    state.digest = body.digest;
    $("#prompt-editor").value = body.source;
    $("#prompt-ident").replaceChildren(
      Object.assign(document.createElement("strong"), { textContent: body.resolved_name }),
      Object.assign(document.createElement("small"), { textContent: body.resolved_path }),
    );
    loadList();
  }

  function show() {
    $("#main").hidden = true;
    $("#prompts-view").hidden = false;
    loadList();
    selectRole(state.role);
  }

  function hide() {
    $("#prompts-view").hidden = true;
    $("#main").hidden = false;
  }

  function mount() {
    for (const button of document.querySelectorAll("#view-switch button")) {
      button.onclick = () => {
        for (const other of document.querySelectorAll("#view-switch button")) {
          other.classList.toggle("active", other === button);
        }
        button.dataset.view === "prompts" ? show() : hide();
      };
    }
    $("#prompt-vendor").onchange = (event) => {
      state.vendor = event.target.value;
      selectRole(state.role);
    };
  }

  window.OrchestraPrompts = { mount, show, hide };
  mount();
})();
```

- [ ] **Step 3: Style it**

```css
/* Chrome is system-ui; content stays monospace. Two faces, one job each. */
#view-switch { display: flex; gap: 2px; }
#view-switch button {
  background: none; border: none; color: var(--dim); cursor: pointer;
  font: 600 11px/1 system-ui, sans-serif; letter-spacing: .08em; text-transform: uppercase;
  padding: 4px 6px; border-bottom: 2px solid transparent;
}
#view-switch button.active { color: var(--accent); border-bottom-color: var(--accent); }
#view-switch button:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
#run-list li .origin {
  margin-left: auto; font: 600 10px/1 system-ui, sans-serif; letter-spacing: .06em;
  text-transform: uppercase; padding: 2px 5px; border-radius: 3px;
}
#run-list li { display: flex; align-items: center; gap: 6px; }
#run-list li .origin.override { color: var(--warn); border: 1px solid var(--warn); }
#run-list li .origin.package { color: var(--dim); border: 1px solid var(--line); }
#prompts-view { flex: 1; display: flex; flex-direction: column; min-width: 0; }
#prompt-head {
  display: flex; justify-content: space-between; align-items: center; gap: 12px;
  padding: 10px 14px; border-bottom: 1px solid var(--line);
}
#prompt-ident { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
#prompt-ident small { color: var(--dim); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
#vendor-pick { color: var(--dim); font: 600 11px/1 system-ui, sans-serif;
  letter-spacing: .08em; text-transform: uppercase; display: flex; gap: 6px; align-items: center; }
#prompt-vendor { background: var(--panel); color: var(--fg); border: 1px solid var(--line);
  border-radius: 6px; padding: 3px 6px; font: inherit; }
#prompt-panes { flex: 1; display: flex; min-height: 0; }
#prompt-source { width: 42%; border-right: 1px solid var(--line); display: flex; }
#prompt-editor {
  flex: 1; background: var(--bg); color: var(--fg); border: none; resize: none;
  padding: 14px; font: inherit; line-height: 1.55;
}
#prompt-editor:focus-visible { outline: 2px solid var(--accent); outline-offset: -2px; }
#prompt-composed { flex: 1; overflow: auto; padding: 14px; min-width: 0; }
@media (max-width: 900px) {
  #prompt-panes { flex-direction: column; }
  #prompt-source { width: auto; border-right: none; border-bottom: 1px solid var(--line); min-height: 40vh; }
}
```

- [ ] **Step 4: Verify in the browser**

```bash
uv run orchestra serve
```

Confirm: the `runs / prompts` toggle switches views; all five prompts list with an origin
badge; clicking one loads its source and shows the resolved filename and full path; changing
the vendor to `codex` keeps the badge at `package` (no override exists yet).

- [ ] **Step 5: Commit**

```bash
git add src/orchestra/static/prompts.js src/orchestra/static/index.html src/orchestra/static/app.css
git commit -m "feat: prompts view — file list, origin badges, source"
```

---

# Wave 4 — Live preview and the provenance stack

**You can test this at the end of Wave 4.** Type in the editor and watch the composed prompt rebuild, with each of its five sources labelled and colour-ruled, and a toggle that makes the prior-verdict block appear.

### Task 9: Sample context factory

**Files:**
- Create: `src/orchestra/prompts/sample.py`
- Test: `tests/test_prompts.py`

**Interfaces:**
- Consumes: `Verdict`, `WorkItem` (`schemas.py`).
- Produces: `sample_ctx(mode: Literal["first", "after_rejection"], item: dict | None = None) -> dict`. Task 10 calls it.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_prompts.py
from orchestra.prompts.sample import sample_ctx


def test_first_mode_has_no_prior_verdict():
    ctx = sample_ctx("first")
    assert not ctx["prior_verdict"]
    assert ctx["paths"]["prior_investigation"] == ""


def test_after_rejection_carries_a_complete_verdict():
    verdict = sample_ctx("after_rejection")["prior_verdict"]
    # _ctx() supplies a full Verdict; a template reading `confidence` must not work in
    # production and fail only in preview.
    for field in ("approved", "confidence", "blocking", "non_blocking",
                  "resolved_from_prior", "rationale"):
        assert field in verdict
    assert verdict["blocking"]


def test_the_factory_returns_independent_objects():
    a, b = sample_ctx("first"), sample_ctx("first")
    a["item"]["title"] = "mutated"
    assert b["item"]["title"] != "mutated"


def test_sample_shape_matches_the_runtime_context():
    from orchestra.work_item import _ctx
    runtime = _ctx(
        {"item": {"item_id": "i", "title": "t", "description": "d"},
         "target_repo": "/r", "worktree_path": "/w"},
        iteration=1, out_name="o.md", inv_iteration=1, impl_iteration=1,
    )
    sample = sample_ctx("first")
    assert set(sample) == set(runtime)
    assert set(sample["paths"]) == set(runtime["paths"])


def test_a_malformed_item_raises():
    import pytest
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        sample_ctx("first", item={"title": None})
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_prompts.py -k sample -v`
Expected: FAIL — `ModuleNotFoundError: orchestra.prompts.sample`

- [ ] **Step 3: Implement**

```python
"""Stand-in context for previewing a prompt with no run behind it.

A factory, not a module-level dict: the item is user-editable, and a shared mutable
constant would leak one request's edits into the next.
"""

from __future__ import annotations

from typing import Literal

from orchestra.schemas import Verdict, WorkItem

CtxMode = Literal["first", "after_rejection"]

_ITEM = {
    "item_id": "item-1",
    "title": "Retry failed uploads instead of dropping them",
    "description": "Uploads that fail on a 5xx are discarded silently.",
    "acceptance": ["A 500 is retried three times", "A 400 is not retried"],
}

_VERDICT = Verdict(
    approved=False,
    confidence="high",
    blocking=[{"what": "No test for the 400 case", "where": "tests/test_upload.py:1",
               "why": "The acceptance criterion is unproven."}],
    non_blocking=[],
    resolved_from_prior=[],
    rationale="The plan is sound but one acceptance criterion has no test.",
)


def sample_ctx(mode: CtxMode, item: dict | None = None) -> dict:
    """Every key `work_item._ctx()` builds, so a prompt previews exactly as it renders.

    Templates use StrictUndefined: a key present at runtime but missing here would fail
    in preview on a prompt that runs fine.
    """
    work_item = WorkItem(**{**_ITEM, **(item or {})})
    rejected = mode == "after_rejection"
    return {
        "item": work_item.model_dump(),
        "repo": "/Users/you/code/project",
        "worktree": "/Users/you/code/project/runs/demo/item-1/worktree",
        "iteration": 2 if rejected else 1,
        "paths": {
            "investigation": "runs/demo/item-1/investigation.v2.md",
            "diff": "runs/demo/item-1/diff.v1.patch",
            "out": "runs/demo/item-1/investigation.v2.md",
            "prior_investigation": "runs/demo/item-1/investigation.v1.md" if rejected else "",
        },
        "prior_verdict": _VERDICT.model_dump() if rejected else None,
    }
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/test_prompts.py -v` — Expected: PASS
Run: `uv run pytest -q` — Expected: green

- [ ] **Step 5: Commit**

```bash
git add src/orchestra/prompts/sample.py tests/test_prompts.py
git commit -m "feat: sample context factory for prompt preview"
```

### Task 10: The preview endpoint

**Files:**
- Modify: `src/orchestra/server.py`
- Test: `tests/test_server.py`, `tests/test_prompts.py`

**Interfaces:**
- Consumes: `compose` (Task 4), `describe_prompt` (Task 6), `sample_ctx` (Task 9).
- Produces: `POST /api/prompts/preview` → `{"ok": true, "system", "user", "segments": [{source, channel, text}]}` or `{"ok": false, "error"}`. Task 11 renders it.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_server.py
def _preview(client, **over):
    body = {"role": "implement", "vendor": "claude",
            "source": "# System\nS\n# Task\nT {{ item.title }}",
            "base_source": "# System\nBASE", "ctx_mode": "first"}
    body.update(over)
    return client.post("/api/prompts/preview", json=body)


def test_preview_returns_labelled_segments(client):
    body = _preview(client).json()
    assert body["ok"] is True
    assert [s["source"] for s in body["segments"]] == [
        "base_system", "role_system", "task", "contract"]
    assert "Retry failed uploads" in body["user"]


def test_preview_after_rejection_renders_the_prior_verdict_block(client):
    source = "# System\nS\n# Task\n{% if prior_verdict %}REDO{% endif %}"
    assert "REDO" in _preview(client, source=source, ctx_mode="after_rejection").json()["user"]
    assert "REDO" not in _preview(client, source=source, ctx_mode="first").json()["user"]


def test_a_template_error_is_a_result_not_a_500(client):
    response = _preview(client, source="# System\nS\n# Task\n{{ item.titel }}")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert "titel" in body["error"]


def test_a_sandbox_violation_is_reported_the_same_way(client):
    body = _preview(client, source="# System\nS\n# Task\n{{ item.__class__ }}").json()
    assert body["ok"] is False


def test_a_malformed_sample_item_is_400(client):
    assert _preview(client, item={"title": None}).status_code == 400


def test_an_oversized_source_is_422(client):
    assert _preview(client, source="x" * 200_001).status_code == 422
```

```python
# tests/test_prompts.py — the anti-drift guarantee
import pytest
from orchestra.prompts.loader import PROMPT_NAMES, compose, describe_prompt, render
from orchestra.prompts.sample import sample_ctx


@pytest.mark.parametrize("role", [n for n in PROMPT_NAMES if n != "base"])
@pytest.mark.parametrize("vendor", ["claude", "codex", "cursor"])
def test_preview_composition_is_byte_identical_to_production(role, vendor):
    ctx = sample_ctx("first")
    produced = compose(
        describe_prompt("base", vendor)["source"],
        describe_prompt(role, vendor)["source"],
        ctx, None, role,
    ).bundle
    expected = render(role, vendor, ctx)
    assert produced.system == expected.system
    assert produced.user == expected.user
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_server.py -k preview -v`
Expected: FAIL — 404 on `/api/prompts/preview`

- [ ] **Step 3: Implement**

```python
from jinja2 import TemplateError
from pydantic import Field, ValidationError

from orchestra.prompts.loader import compose
from orchestra.prompts.sample import CtxMode, sample_ctx

MAX_SOURCE = 200_000


class PreviewRequest(BaseModel):
    role: str
    vendor: Vendor = "claude"
    source: str = Field(max_length=MAX_SOURCE)
    base_source: str = Field(max_length=MAX_SOURCE)
    override: str | None = Field(default=None, max_length=MAX_SOURCE)
    ctx_mode: CtxMode = "first"
    item: dict | None = None


    @app.post("/api/prompts/preview")
    def preview_prompt(request: PreviewRequest) -> dict:
        """Compose the editor buffer through the exact path a run uses.

        Only TemplateError is caught. A KeyError from our own code is a bug and must
        surface as a 500, not be dressed up as a preview whose body is an error message.
        """
        if request.role not in PROMPT_NAMES:
            raise HTTPException(status_code=404, detail=f"unknown prompt {request.role!r}")
        try:
            ctx = sample_ctx(request.ctx_mode, request.item)
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail=f"sample item: {exc}") from exc

        role = "implement" if request.role == "base" else request.role
        try:
            composition = compose(
                request.base_source, request.source, ctx, request.override, role)
        except TemplateError as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {
            "ok": True,
            "system": composition.bundle.system,
            "user": composition.bundle.user,
            "segments": [
                {"source": s.source, "channel": s.channel, "text": s.text}
                for s in composition.segments
            ],
        }
```

> Editing `base.md` previews it against `implement`, because `base.md` has no task half of
> its own and a composed prompt always needs a role to sit in. The UI labels this.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/test_server.py tests/test_prompts.py -v` — Expected: PASS
Run: `uv run pytest -q` — Expected: green

- [ ] **Step 5: Commit**

```bash
git add src/orchestra/server.py tests/test_server.py tests/test_prompts.py
git commit -m "feat: preview endpoint, with the byte-identity guarantee under test"
```

### Task 11: The provenance stack

**Files:**
- Modify: `src/orchestra/static/prompts.js`, `src/orchestra/static/index.html`, `src/orchestra/static/app.css`
- Test: manual, per the checklist below

**Interfaces:**
- Consumes: `POST /api/prompts/preview` from Task 10.
- Produces: no new interface; extends `window.OrchestraPrompts`.

- [ ] **Step 1: Add the context controls to `index.html`**

Inside `#prompt-head`, after `#vendor-pick`:

```html
        <label id="ctx-pick">context
          <select id="prompt-ctx">
            <option value="first">first iteration</option>
            <option value="after_rejection">after a rejection</option>
          </select>
        </label>
```

- [ ] **Step 2: Render the stack in `prompts.js`**

Add inside the IIFE, and call `schedulePreview()` at the end of `selectRole`:

```js
  const LABELS = {
    base_system: "base", role_system: "role", override_system: "override",
    task: "task", contract: "contract",
  };
  // The two the operator cannot edit read as dashed; solid means yours.
  const GENERATED = new Set(["contract"]);

  let timer = null;
  function schedulePreview() {
    clearTimeout(timer);
    timer = setTimeout(runPreview, 180);
  }

  async function runPreview() {
    const response = await fetch("/api/prompts/preview", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        role: state.role,
        vendor: state.vendor,
        source: state.role === "base" ? state.roleSource : $("#prompt-editor").value,
        base_source: state.role === "base" ? $("#prompt-editor").value : state.baseSource,
        ctx_mode: $("#prompt-ctx").value,
      }),
    });
    const body = await response.json();
    const stack = $("#composed-stack");
    if (!body.ok) {
      stack.replaceChildren(
        Object.assign(document.createElement("p"), {
          className: "compose-error", textContent: body.error,
        }));
      return;
    }
    stack.replaceChildren(...body.segments.map((segment) => {
      const block = document.createElement("section");
      block.className = `stratum ${segment.source}`;
      block.classList.toggle("generated", GENERATED.has(segment.source));
      const label = document.createElement("span");
      label.className = "gutter";
      label.textContent = LABELS[segment.source];
      const text = document.createElement("pre");
      text.textContent = segment.text;
      block.append(label, text);
      block.onmouseenter = () => stack.classList.add("focusing");
      block.onmouseleave = () => stack.classList.remove("focusing");
      return block;
    }));
  }
```

Editing `base` needs the other file's text too, so cache both in `selectRole`:

```js
    if (role === "base") { state.baseSource = body.source; }
    else { state.roleSource = body.source; }
    const other = role === "base" ? state.role : "base";
    if (other === "base" && state.baseSource === undefined) {
      state.baseSource = (await api(`/api/prompts/base?vendor=${state.vendor}`)).source;
    }
```

Wire the inputs in `mount()`:

```js
    $("#prompt-editor").oninput = schedulePreview;
    $("#prompt-ctx").onchange = schedulePreview;
```

- [ ] **Step 3: Style the stack**

```css
:root {
  --src-base: #7c8598; --src-role: #6ea8fe; --src-override: #f5a524;
  --src-task: #b48ead; --src-contract: #4cc38a;
}
#ctx-pick { color: var(--dim); font: 600 11px/1 system-ui, sans-serif;
  letter-spacing: .08em; text-transform: uppercase; display: flex; gap: 6px; align-items: center; }
#prompt-ctx { background: var(--panel); color: var(--fg); border: 1px solid var(--line);
  border-radius: 6px; padding: 3px 6px; font: inherit; }
/* One prompt, five strata. The rule is the seam; nothing else decorates it. */
.stratum { display: grid; grid-template-columns: 68px 1fr; gap: 12px;
  padding: 10px 0 10px 12px; border-left: 2px solid var(--line); transition: opacity .18s ease; }
.stratum .gutter { font: 600 10px/1.6 system-ui, sans-serif; letter-spacing: .08em;
  text-transform: uppercase; color: var(--dim); }
.stratum pre { white-space: pre-wrap; word-break: break-word; margin: 0; }
.stratum.base_system { border-left-color: var(--src-base); }
.stratum.role_system { border-left-color: var(--src-role); }
.stratum.override_system { border-left-color: var(--src-override); }
.stratum.task { border-left-color: var(--src-task); }
.stratum.contract { border-left-color: var(--src-contract); }
.stratum.generated { border-left-style: dashed; }
.stratum.generated .gutter::after { content: " ·gen"; opacity: .6; }
#composed-stack.focusing .stratum { opacity: .45; }
#composed-stack.focusing .stratum:hover { opacity: 1; }
.compose-error { color: var(--bad); white-space: pre-wrap; }
@media (prefers-reduced-motion: reduce) { .stratum { transition: none; } }
```

- [ ] **Step 4: Verify in the browser**

Confirm: typing rebuilds the composed pane within ~200ms; five labelled strata with distinct
left rules; the contract stratum is dashed and marked `·gen`; hovering one dims the rest;
switching context to *after a rejection* makes the prior-verdict block appear in `investigate`;
typing `{{ item.titel }}` shows the error in red and recovers when corrected.

- [ ] **Step 5: Commit**

```bash
git add src/orchestra/static/prompts.js src/orchestra/static/index.html src/orchestra/static/app.css
git commit -m "feat: live preview rendered as a labelled provenance stack"
```

---

# Wave 5 — Saving

**You can test this at the end of Wave 5.** Edit a prompt, save it, watch its badge flip from `package` to `override`, and confirm a run launched from the UI uses exactly what you saved.

### Task 12: The writable root and its precedence

**Files:**
- Modify: `src/orchestra/config.py:38`, `src/orchestra/cli.py` (`serve`), `src/orchestra/server.py`
- Test: `tests/test_config.py`, `tests/test_cli.py`

**Interfaces:**
- Consumes: `PROMPTS_DIR` (`loader.py:24`).
- Produces: `build_app(..., prompts_dir: Path | None = None)`; `orchestra serve --prompts-dir`; `[server] prompts_dir`. Tasks 13–14 consume the resolved root.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_config.py
def test_server_accepts_prompts_dir(tmp_path):
    cfg = tmp_path / "orchestra.toml"
    cfg.write_text(f'[server]\nprompts_dir = "{tmp_path}"\n', encoding="utf-8")
    assert load_config(cfg)["server"]["prompts_dir"] == str(tmp_path)
```

```python
# tests/test_cli.py
def test_prompts_dir_flag_beats_config_and_env(tmp_path, monkeypatch):
    flag, cfg_dir, env_dir = (tmp_path / n for n in ("flag", "cfg", "env"))
    for d in (flag, cfg_dir, env_dir):
        d.mkdir()
    monkeypatch.setenv("ORCHESTRA_PROMPTS", str(env_dir))
    cfg = tmp_path / "orchestra.toml"
    cfg.write_text(f'[server]\nprompts_dir = "{cfg_dir}"\n', encoding="utf-8")
    assert resolve_prompts_dir(flag=flag, config_path=cfg) == flag
    assert resolve_prompts_dir(flag=None, config_path=cfg) == cfg_dir
    assert resolve_prompts_dir(flag=None, config_path=None) == env_dir


def test_the_packaged_directory_is_never_writable():
    from orchestra.prompts.loader import PROMPTS_DIR
    assert resolve_prompts_dir(flag=PROMPTS_DIR, config_path=None) is None


def test_the_resolved_root_reaches_spawned_children(tmp_path, monkeypatch):
    # Without this the workbench previews one prompt while the agent renders another.
    captured = {}
    monkeypatch.setattr("orchestra.server.subprocess.Popen", _fake_popen(captured))
    app = build_app(runs_root=tmp_path, prompts_dir=tmp_path / "p")
    TestClient(app).post("/api/runs", json={"repo": str(tmp_path), "goal": "g"})
    assert captured["env"]["ORCHESTRA_PROMPTS"].startswith(str(tmp_path / "p"))
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_cli.py tests/test_config.py -k prompts_dir -v`
Expected: FAIL — `ImportError: cannot import name 'resolve_prompts_dir'`

- [ ] **Step 3: Implement**

`config.py:38`:

```python
_SERVER_KEYS = frozenset({"host", "port", "runs_root", "prompts_dir"})
```

In `cli.py`:

```python
def resolve_prompts_dir(*, flag: Path | None, config_path: Path | None) -> Path | None:
    """The single writable root: flag > [server].prompts_dir > first ORCHESTRA_PROMPTS.

    The packaged directory is refused even when named explicitly — writing there is what
    ORCHESTRA_PROMPTS exists to prevent, since pip install --upgrade discards it.
    """
    candidate: Path | None = flag
    if candidate is None and config_path is not None:
        raw = (load_config(config_path).get("server") or {}).get("prompts_dir")
        candidate = Path(raw).expanduser() if raw else None
    if candidate is None:
        env = os.environ.get(PROMPTS_PATH_ENV, "")
        first = next((p for p in env.split(os.pathsep) if p.strip()), "")
        candidate = Path(first).expanduser() if first else None
    if candidate is None:
        return None
    resolved = candidate.resolve()
    return None if resolved == PROMPTS_DIR.resolve() else resolved
```

Add `--prompts-dir` to `serve` and pass it into `build_app`.

In `server.py`, accept the root, prepend it to the search path, and — critically — put it in
the environment children inherit:

```python
def build_app(..., prompts_dir: Path | None = None):
    if prompts_dir is not None:
        prompts_dir.mkdir(parents=True, exist_ok=True)
        existing = os.environ.get(PROMPTS_PATH_ENV, "")
        parts = [str(prompts_dir), *[p for p in existing.split(os.pathsep) if p.strip()]]
        seen: list[str] = []
        for part in parts:
            if part not in seen:
                seen.append(part)
        # _spawn_detached passes no env=, so children inherit this. Without it a
        # web-launched run renders different prompts from the ones previewed here,
        # with no error anywhere.
        os.environ[PROMPTS_PATH_ENV] = os.pathsep.join(seen)
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/test_cli.py tests/test_config.py tests/test_server.py -v` — PASS
Run: `uv run pytest -q` — green

- [ ] **Step 5: Commit**

```bash
git add src/orchestra/config.py src/orchestra/cli.py src/orchestra/server.py \
        tests/test_config.py tests/test_cli.py tests/test_server.py
git commit -m "feat: writable prompts root, propagated to spawned agents

The propagation is the load-bearing part: without it the workbench
previews one prompt and the agent renders another, silently."
```

### Task 13: Atomic, gated writes

**Files:**
- Modify: `src/orchestra/server.py`
- Test: `tests/test_server.py`

**Interfaces:**
- Consumes: the resolved root (Task 12), `digest_of` (Task 6).
- Produces: `PUT /api/prompts/file/{filename}` → `{"resolved_path", "digest"}`. Task 14 calls it.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_server.py
WRITABLE = {"source": "# System\nMINE\n# Task\nT"}


def test_save_writes_into_the_writable_root(prompt_client, prompts_dir):
    current = prompt_client.get("/api/prompts/implement?vendor=claude").json()
    response = prompt_client.put("/api/prompts/file/implement.md",
                                 json={**WRITABLE, "digest": current["digest"]})
    assert response.status_code == 200
    assert (prompts_dir / "implement.md").read_text() == WRITABLE["source"]
    assert prompt_client.get("/api/prompts/implement?vendor=claude").json()["origin"] == "override"


@pytest.mark.parametrize("name", [
    "../escape.md", "implement.txt", "base.codex.md", "unknown.md", "implement.hal.md"])
def test_rejected_filenames(prompt_client, name):
    assert prompt_client.put(f"/api/prompts/file/{name}",
                             json={**WRITABLE, "digest": "x"}).status_code in (400, 404)


def test_save_without_a_writable_root_is_409(client):
    assert client.put("/api/prompts/file/implement.md",
                      json={**WRITABLE, "digest": "x"}).status_code == 409


def test_a_stale_digest_is_rejected(prompt_client, prompts_dir):
    current = prompt_client.get("/api/prompts/implement?vendor=claude").json()
    (prompts_dir / "implement.md").write_text("# System\nOTHER\n# Task\nT", encoding="utf-8")
    assert prompt_client.put("/api/prompts/file/implement.md",
                             json={**WRITABLE, "digest": current["digest"]}).status_code == 409


def test_a_saved_file_is_what_render_then_reads(prompt_client, prompts_dir):
    current = prompt_client.get("/api/prompts/implement?vendor=claude").json()
    prompt_client.put("/api/prompts/file/implement.md",
                      json={**WRITABLE, "digest": current["digest"]})
    from orchestra.prompts.loader import render
    assert "MINE" in render("implement", "claude", sample_ctx("first")).system


def test_a_foreign_host_header_is_rejected(prompt_client):
    response = prompt_client.put("/api/prompts/file/implement.md",
                                 json={**WRITABLE, "digest": "x"},
                                 headers={"host": "evil.example.com"})
    assert response.status_code == 421
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_server.py -k "save or rejected or stale or host" -v`
Expected: FAIL — 405 on PUT

- [ ] **Step 3: Implement**

```python
import os
import re
import tempfile

_ROLE_FILE = re.compile(
    r"^(investigate|investigation_review|implement|code_review)"
    r"(\.(claude|codex|cursor))?\.md$")
_BASE_FILE = re.compile(r"^base\.md$")
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}


def _require_local_host(request: Request) -> None:
    """Host-header validation is what actually stops DNS rebinding; CORS does not."""
    host = (request.headers.get("host") or "").rsplit(":", 1)[0]
    if host not in _LOCAL_HOSTS:
        raise HTTPException(status_code=421, detail="this server only answers to localhost")


class SavePrompt(BaseModel):
    source: str = Field(max_length=MAX_SOURCE)
    digest: str


    @app.put("/api/prompts/file/{filename}")
    def save_prompt(filename: str, body: SavePrompt, request: Request) -> dict:
        _require_local_host(request)
        if prompts_dir is None:
            raise HTTPException(
                status_code=409,
                detail="no writable prompts directory; start with --prompts-dir")
        if not (_ROLE_FILE.match(filename) or _BASE_FILE.match(filename)):
            raise HTTPException(status_code=400, detail=f"not a prompt file: {filename!r}")

        root = prompts_dir.resolve()
        target = (root / filename).resolve()
        if target.parent != root:
            raise HTTPException(status_code=400, detail="path escapes the prompts directory")

        current = target.read_text(encoding="utf-8") if target.exists() else None
        if current is not None and digest_of(current) != body.digest:
            raise HTTPException(status_code=409, detail="file changed underneath; reload")

        # Atomic: the loader hot-reads on every call, so an in-place write can hand a
        # live agent a truncated prompt.
        handle, tmp = tempfile.mkstemp(dir=root, suffix=".tmp")
        with os.fdopen(handle, "w", encoding="utf-8") as sink:
            sink.write(body.source)
            sink.flush()
            os.fsync(sink.fileno())
        os.replace(tmp, target)
        return {"resolved_path": str(target), "digest": digest_of(body.source)}
```

Apply `_require_local_host` to `preview_prompt` as well.

> The stale check compares against the file in the writable root, not the resolved file.
> Saving the first override of a packaged prompt has no local file, so any digest is accepted —
> there is nothing to clobber.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/test_server.py -v` — Expected: PASS
Run: `uv run pytest -q` — Expected: green

- [ ] **Step 5: Commit**

```bash
git add src/orchestra/server.py tests/test_server.py
git commit -m "feat: atomic, four-gate prompt saves"
```

### Task 14: Save from the browser

**Files:**
- Modify: `src/orchestra/static/prompts.js`, `src/orchestra/static/index.html`, `src/orchestra/static/app.css`
- Test: manual, per the checklist below

**Interfaces:**
- Consumes: `PUT /api/prompts/file/{filename}` from Task 13.
- Produces: nothing further.

- [ ] **Step 1: Add the save controls to `index.html`**

Inside `#prompt-head`, after `#ctx-pick`:

```html
        <div id="prompt-actions">
          <select id="save-as"></select>
          <button id="save-prompt" type="button">Save prompt</button>
          <small id="save-note"></small>
        </div>
```

- [ ] **Step 2: Wire it in `prompts.js`**

```js
  function fillSaveTargets(described) {
    const select = $("#save-as");
    select.replaceChildren(...described.candidates.map((name) =>
      Object.assign(document.createElement("option"),
        { value: name, textContent: name })));
    select.value = described.resolved_name;
  }

  async function save() {
    const note = $("#save-note");
    const response = await fetch(`/api/prompts/file/${$("#save-as").value}`, {
      method: "PUT",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ source: $("#prompt-editor").value, digest: state.digest }),
    });
    if (!response.ok) {
      const detail = (await response.json()).detail;
      note.className = "bad";
      note.textContent = response.status === 409
        ? `${detail} — reload to see the current file.` : detail;
      return;
    }
    state.digest = (await response.json()).digest;
    note.className = "ok";
    note.textContent = "Saved";
    loadList();
  }
```

Call `fillSaveTargets(body)` at the end of `selectRole`, and in `mount()`:

```js
    $("#save-prompt").onclick = save;
```

Disable the control when there is no writable root — the list response is the signal:

```js
    const writable = state.list.some((p) => p.origin === "override") || body.writable;
    $("#save-prompt").disabled = !body.writable;
    $("#save-note").textContent = body.writable
      ? "" : "Read-only: start the server with --prompts-dir to save changes.";
```

Add `"writable": prompts_dir is not None` to the `list_prompts` response in `server.py`,
and a test asserting it.

- [ ] **Step 3: Style it**

```css
#prompt-actions { display: flex; align-items: center; gap: 8px; }
#save-as { background: var(--panel); color: var(--fg); border: 1px solid var(--line);
  border-radius: 6px; padding: 3px 6px; font: inherit; }
#save-prompt { background: var(--panel); border: 1px solid var(--line); color: var(--fg);
  border-radius: 6px; padding: 4px 12px; cursor: pointer; font: inherit; }
#save-prompt:hover:not(:disabled) { border-color: var(--accent); }
#save-prompt:disabled { opacity: .4; cursor: default; }
#save-prompt:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
#save-note { font: 600 10px/1 system-ui, sans-serif; letter-spacing: .06em; text-transform: uppercase; }
#save-note.ok { color: var(--ok); }
#save-note.bad { color: var(--bad); }
```

- [ ] **Step 4: Verify in the browser**

```bash
uv run orchestra serve --prompts-dir ~/my-prompts
```

Edit `implement`, save, confirm the badge flips to `override` and `~/my-prompts/implement.md`
exists. Restart without `--prompts-dir` and confirm the button is disabled with its reason
shown. Open two tabs, save in one, save in the other, confirm the second is refused.

- [ ] **Step 5: Commit**

```bash
git add src/orchestra/static/prompts.js src/orchestra/static/index.html \
        src/orchestra/static/app.css src/orchestra/server.py tests/test_server.py
git commit -m "feat: save prompts from the workbench"
```

---

# Wave 6 — Close it out

### Task 15: Docs and the end-to-end check

**Files:**
- Modify: `README.md`, `docs/ARCHITECTURE.md`, `docs/TROUBLESHOOTING.md`
- Test: the manual checklist below

- [ ] **Step 1: Run the full manual checklist**

1. Switch role and vendor; the resolved path and origin badge change to match.
2. Edit without saving; the preview updates and the file on disk does not.
3. Introduce a template typo; the error appears in the pane and is recoverable.
4. Save; reload; the source persists and the origin flips to `override`.
5. Edit the same file in a second tab and save; the stale tab's save is refused.
6. **Launch a run from the UI and confirm its `runs/<id>/<item>/implement.v1.prompt.md`
   matches the preview byte for byte.** This is the one check that proves the propagation
   in Task 12 works; nothing else exercises it end to end.
7. Tick *Skip investigation*, launch, and confirm the first invocation is `implement`.

- [ ] **Step 2: Document it**

Add a **Tuning prompts** section to `README.md` covering `--prompts-dir`, the workbench, and
the five sources. Add the workbench and the `compose()` seam to `docs/ARCHITECTURE.md`. Add
one `docs/TROUBLESHOOTING.md` entry: *"I saved a prompt but the agent used the old one"* →
the server was started without a writable root, so the save went nowhere the loader searches.

- [ ] **Step 3: Commit**

```bash
git add README.md docs/ARCHITECTURE.md docs/TROUBLESHOOTING.md
git commit -m "docs: prompt workbench and skip-investigation"
```

---

## Self-review

**Spec coverage.** `compose()` seam → Task 4. Structured segments → Tasks 4, 10, 11.
Sandboxing → Task 5. Host validation → Task 13. Resource model → Tasks 6, 7, 13. Endpoints →
7, 10, 13. Four write gates → 13. Atomic writes → 13. Config precedence → 12. Child-env
propagation → 12, verified end to end in 15. Per-request sample factory with a full verdict →
9. Recursive shape test → 9. Frontend module boundary → 8. Segments rendered from the
response → 11. Save disabled without a root → 14. Byte-identity test → 10. Manual checklist →
15. Skip-investigation → 1–3.

**Known gaps, deliberate.** The spec's *"atomic replacement while a reader is active"* test is
covered structurally by `os.replace` rather than by a concurrency test — a genuine race test
would be flaky, and `os.replace` is atomic on POSIX by contract. `test_a_saved_file_is_what_render_then_reads`
covers the observable behaviour. Bounded *response* size is not enforced; only request bodies
are, since responses are composed from already-bounded inputs.

**Type consistency.** `Segment`/`Composition`/`compose` (Task 4) are used unchanged in 10.
`describe_prompt` keys — `role`, `resolved_name`, `resolved_path`, `origin`, `digest`,
`source`, `candidates` — are identical in 6, 7, 8, 14. `digest_of` (6) is used in 13.
`sample_ctx(mode, item)` (9) is called with the same signature in 10. `PROMPT_NAMES` (6) is
used in 7 and 10. `resolve_prompts_dir(flag=, config_path=)` (12) is keyword-only in both its
tests and `serve`.
