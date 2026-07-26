"""User and project defaults, so a run is not a wall of repeated flags.

Layering, most specific wins: an explicit CLI flag, then `./orchestra.toml` in the
directory you launched from, then `~/.orchestra/config.toml`, then the built-in
defaults in `schemas.py`. A project file is what makes "this repo always reviews with
codex at xhigh, and branches off develop" a property of the repo rather than of your
shell history.

`tomllib` is stdlib on 3.11+, so this costs no dependency — which matters, because
`AGENTS.md` forbids adding one.

Nothing here validates agent specs: that belongs to `AgentSpec`, and the CLI already
runs every spec through it so a typo fails at the command rather than five minutes into
a run. This module only decides *which* values are in play.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

PROJECT_CONFIG_NAME = "orchestra.toml"


def user_config_path() -> Path:
    """Resolved per call, not at import: a module-level constant would bake in whatever
    HOME was when the module was first imported, which is wrong for anything that
    changes it — tests included."""
    return Path.home() / ".orchestra" / "config.toml"


# Only these may be set from a config file. An allow-list rather than a passthrough:
# a typo'd key should be a loud error, not a setting that silently does nothing.
_DEFAULT_KEYS = frozenset(
    {
        "base_ref",
        "gates",
        "max_iterations",
        "max_parallel",
        "runs_root",
        "repo",
        # A template name, or a path to a JSON stage list. `[[pipeline]]` below is the
        # other way to say this — inline, when the pipeline is specific to the repo.
        "pipeline",
    }
)
_SERVER_KEYS = frozenset({"host", "port", "runs_root"})


class ConfigError(ValueError):
    """A config file exists but cannot be used. Never raised for a missing file."""


def config_paths(start: Path | None = None) -> list[Path]:
    """The files that would be consulted, least specific first."""
    project = (start or Path.cwd()) / PROJECT_CONFIG_NAME
    return [user_config_path(), project]


def _read(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path} is not valid TOML: {exc}") from None
    except OSError as exc:
        raise ConfigError(f"could not read {path}: {exc}") from None


def _merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """One level of nesting is enough: `[agent_specs.implement]` merges per role, so
    changing a reviewer's model does not wipe the other three roles."""
    out = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(start: Path | None = None, *, explicit: Path | None = None) -> dict[str, Any]:
    """Merge the config files into one dict. A missing file is not an error.

    `explicit` (a `--config` flag) replaces the search entirely — if you named a file,
    silently falling back to a different one would be worse than failing.
    """
    if explicit is not None:
        if not explicit.is_file():
            raise ConfigError(f"no such config file: {explicit}")
        return _validate(_read(explicit), explicit)

    merged: dict[str, Any] = {}
    for path in config_paths(start):
        merged = _merge(merged, _validate(_read(path), path))
    return merged


def _validate(data: dict[str, Any], path: Path) -> dict[str, Any]:
    if not data:
        return {}
    unknown = set(data) - {"defaults", "agent_specs", "prompt_overrides", "server", "pipeline"}
    if unknown:
        raise ConfigError(
            f"{path}: unknown section(s) {sorted(unknown)}; "
            "expected [defaults], [agent_specs.<role>], [prompt_overrides], [server] "
            "or [[pipeline]]"
        )
    # `[[pipeline]]` is an array of tables, one per stage, in order. Its *contents* are
    # `Stage`'s business (and `pipeline.validate`'s); all this checks is that the author
    # wrote `[[pipeline]]` and not `[pipeline]`, which TOML would hand over as a table and
    # the pipeline layer would then reject with a much less helpful message.
    stages = data.get("pipeline")
    if stages is not None and not isinstance(stages, list):
        raise ConfigError(
            f"{path}: [pipeline] must be an array of tables — write [[pipeline]], one per stage"
        )
    for section, allowed in (("defaults", _DEFAULT_KEYS), ("server", _SERVER_KEYS)):
        block = data.get(section) or {}
        if not isinstance(block, dict):
            raise ConfigError(f"{path}: [{section}] must be a table")
        bad = set(block) - allowed
        if bad:
            raise ConfigError(f"{path}: unknown key(s) in [{section}]: {sorted(bad)}")
    for name in ("agent_specs", "prompt_overrides"):
        block = data.get(name)
        if block is not None and not isinstance(block, dict):
            raise ConfigError(f"{path}: [{name}] must be a table")
    overrides = data.get("prompt_overrides") or {}
    for role, text in overrides.items():
        if not isinstance(text, str):
            raise ConfigError(f"{path}: prompt_overrides.{role} must be a string")
    return data


def pick(config: dict[str, Any], section: str, key: str, flag: Any, default: Any) -> Any:
    """The value to use for one setting: the flag if the user gave one, else the config,
    else the built-in default.

    `flag` is the *parsed* option value, so it is `None` exactly when the user did not
    pass it — which is why every config-backed CLI option has to default to None rather
    than to its real default.
    """
    if flag is not None:
        return flag
    block = config.get(section) or {}
    return block.get(key, default)
