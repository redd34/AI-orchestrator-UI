"""Prompt composition: base.md + <role>.md + state override, plus the output contract.

Two properties matter here.

Files are **hot-read on every call**, never cached at import, so a prompt can be edited
between loop iterations while `langgraph dev` stays up.

The output contract is appended **programmatically** rather than hand-written into each
markdown file. Four prompt files each restating the Verdict shape is four places to drift
from `schemas.py`; here there is one, and `tests/test_prompts.py` asserts it covers every
field the model declares.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from jinja2 import StrictUndefined, Template

from orchestra.schemas import PromptBundle

PROMPTS_DIR = Path(__file__).parent

BASE_FILE = "base.md"

# Where else to look for a prompt file before falling back to the ones shipped in this
# package. Tuning prompts is the actual product (DECISIONS #9), and without this the only
# way to change one is to edit the installed package — which `pip install --upgrade`
# then overwrites. Resolution is per *file*, so overriding `implement.md` alone does not
# mean copying the other four.
PROMPTS_PATH_ENV = "ORCHESTRA_PROMPTS"


def prompt_search_path() -> list[Path]:
    """Directories to search, most specific first. Read per call, never cached: the
    whole prompt layer is hot-read so a prompt can be edited between iterations."""
    raw = os.environ.get(PROMPTS_PATH_ENV, "")
    dirs = [Path(part).expanduser() for part in raw.split(os.pathsep) if part.strip()]
    return [*dirs, PROMPTS_DIR]


# Mirrors orchestra.schemas.Verdict. Kept honest by
# test_verdict_contract_lists_every_field_in_the_schema.
VERDICT_CONTRACT = """
## Output contract

When you are done, print ONLY a single JSON object on its own — no prose before it, no
code fence, nothing after it. It must match this shape exactly:

{
  "approved": true | false,
  "confidence": "low" | "medium" | "high",
  "blocking":     [{"what": "...", "where": "file.py:12", "why": "..."}],
  "non_blocking": [{"what": "...", "where": "file.py:34"}],
  "resolved_from_prior": [{"item": "...", "status": "fixed" | "not_fixed" | "n/a"}],
  "rationale": "one paragraph explaining the decision"
}

Rules:

- Set `approved` to true only if `blocking` is empty. Anything in `blocking` sends the
  work back for another round regardless of the flag.
- `resolved_from_prior` must account for every blocking item from the previous round,
  one entry each — `fixed`, `not_fixed`, or `n/a` if it no longer applies. On the first
  round it is an empty list.
- `where` is a real `file:line` you actually looked at.
- `confidence` describes your confidence in this verdict, not in the work you reviewed.
"""

REPORT_CONTRACT = """
## Output contract

Print your report to standard output as markdown and nothing else — no preamble, no
sign-off, no wrapping code fence, no JSON. The orchestrator captures exactly what you print
and saves it as the artifact the next agent reads, so it must stand on its own.

Do NOT try to create the artifact file yourself. Read-only roles cannot write files at all,
and the orchestrator owns artifact paths in every case.

If you could not finish, still print the report, and state plainly what is missing and why.
"""

_REVIEW_ROLES = frozenset({"investigation_review", "code_review"})

# A stage's `instruction` — the part of the job this particular agent is being asked for.
# It goes in the *user* message rather than the system one, immediately before the output
# contract, because that is the last thing an agent reads before it starts and the one
# place a specific ask cannot get buried under two screens of house rules.
INSTRUCTION_HEADING = "## What this stage is asking you for"


def resolve_prompt_file(role: str, vendor: str) -> Path:
    """Prefer `<role>.<vendor>.md` when it exists, else `<role>.md`.

    The vendor-specific files are a hook, not a default: one is added only when a vendor
    demonstrably needs different handling.

    Directories are searched in order and *both* names are tried within each before moving
    on. Directory-first is the point of an override path: the other way round, adding a
    vendor-specific file to the package in some later release would silently outrank a
    user's `implement.md` that had been working until then.
    """
    search = prompt_search_path()
    for directory in search:
        for name in (f"{role}.{vendor}.md", f"{role}.md"):
            candidate = directory / name
            if candidate.exists():
                return candidate
    looked = os.pathsep.join(str(d) for d in search)
    raise FileNotFoundError(f"no prompt file for role {role!r} (looked in {looked})")


def resolve_base_file() -> Path:
    """`base.md` follows the same search path — a user who disagrees with the house
    rules can replace them wholesale rather than only appending an override."""
    for directory in prompt_search_path():
        candidate = directory / BASE_FILE
        if candidate.exists():
            return candidate
    return PROMPTS_DIR / BASE_FILE


def render(
    role: str,
    vendor: str,
    ctx: dict,
    override: str | None = None,
    *,
    instruction: str | None = None,
    reviewer: bool | None = None,
) -> PromptBundle:
    """Compose the prompt for `role` as executed by `vendor`.

    System = base house rules, then the role's system section, then `override` (the
    per-run `prompt_overrides[role]` from graph state). User = the role's task section,
    then `instruction` (the stage's specific ask), then the output contract.

    `reviewer` decides which contract is appended. It defaults to "is this one of the two
    review roles", which is how the four packaged roles have always behaved — but a
    pipeline stage answers it from its own `reviews` field, so a role named
    `security_review` gets the `Verdict` contract without this module keeping a list of
    every role anybody might invent.
    """
    base_system, _ = _split_sections(_read(resolve_base_file()))
    role_system, role_task = _split_sections(_read(resolve_prompt_file(role, vendor)))

    system_parts = [_tpl(base_system, ctx), _tpl(role_system, ctx)]
    if override:
        system_parts.append(override.strip())

    is_review = role in _REVIEW_ROLES if reviewer is None else reviewer
    contract = VERDICT_CONTRACT if is_review else REPORT_CONTRACT
    parts = [_tpl(role_task, ctx).strip()]
    if instruction and instruction.strip():
        # Templated like everything else, so an instruction can name {{ paths.out }} or
        # {{ item.title }} rather than repeating them by hand.
        parts.append(f"{INSTRUCTION_HEADING}\n\n{_tpl(instruction.strip(), ctx)}")
    user = "\n\n".join(parts) + "\n" + contract

    return PromptBundle(
        system="\n\n".join(part for part in system_parts if part),
        user=user,
    )


def _read(path: Path) -> str:
    """Every read goes through here as a reminder that nothing is cached."""
    return path.read_text(encoding="utf-8")


def _split_sections(text: str) -> tuple[str, str]:
    """Split a prompt file into its `# System` and `# Task` halves.

    Content before either heading is ignored, so a file may carry an editor's note at the
    top without it reaching an agent.
    """
    system: list[str] = []
    task: list[str] = []
    current: list[str] | None = None
    for line in text.splitlines():
        heading = line.strip().lower()
        if heading == "# system":
            current = system
            continue
        if heading == "# task":
            current = task
            continue
        if current is not None:
            current.append(line)
    return "\n".join(system).strip(), "\n".join(task).strip()


_BLANK_RUN = re.compile(r"\n{3,}")


def _tpl(text: str, ctx: dict) -> str:
    """StrictUndefined: a missing context key is a loud error, not a silent blank."""
    rendered = Template(text, undefined=StrictUndefined, keep_trailing_newline=True).render(**ctx)
    # A skipped {% if %} block leaves its surrounding newlines behind; collapse the gaps
    # so a prompt with no prior verdict does not arrive full of holes.
    return _BLANK_RUN.sub("\n\n", rendered)
