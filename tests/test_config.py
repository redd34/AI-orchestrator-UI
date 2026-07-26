from __future__ import annotations

import pytest

from orchestra.config import ConfigError, config_paths, load_config, pick


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Never the real ~/.orchestra/config.toml."""
    fake = tmp_path / "home"
    (fake / ".orchestra").mkdir(parents=True)
    monkeypatch.setattr("pathlib.Path.home", lambda: fake)
    return fake / ".orchestra" / "config.toml"


def test_no_config_anywhere_is_not_an_error(tmp_path, home):
    assert load_config(start=tmp_path) == {}


def test_project_file_wins_over_the_user_file(tmp_path, home):
    home.write_text('[defaults]\nbase_ref = "main"\nmax_iterations = 3\n')
    (tmp_path / "orchestra.toml").write_text('[defaults]\nbase_ref = "develop"\n')
    config = load_config(start=tmp_path)
    assert config["defaults"]["base_ref"] == "develop"
    # ...without wiping the settings the project file did not mention.
    assert config["defaults"]["max_iterations"] == 3


def test_agent_specs_merge_per_role(tmp_path, home):
    """Restaffing one role must not delete the other three."""
    home.write_text(
        '[agent_specs.implement]\nvendor = "claude"\n'
        '[agent_specs.code_review]\nvendor = "codex"\nmodel = "gpt-5.6-sol"\n'
    )
    (tmp_path / "orchestra.toml").write_text('[agent_specs.code_review]\neffort = "max"\n')
    specs = load_config(start=tmp_path)["agent_specs"]
    assert specs["implement"] == {"vendor": "claude"}
    assert specs["code_review"] == {"vendor": "codex", "model": "gpt-5.6-sol", "effort": "max"}


def test_prompt_overrides_are_readable_from_config(tmp_path, home):
    (tmp_path / "orchestra.toml").write_text(
        '[prompt_overrides]\nimplement = "Prefer small diffs."\n'
    )
    assert load_config(start=tmp_path)["prompt_overrides"]["implement"] == "Prefer small diffs."


def test_an_explicit_file_replaces_the_search(tmp_path, home):
    home.write_text('[defaults]\nbase_ref = "from-home"\n')
    named = tmp_path / "other.toml"
    named.write_text('[defaults]\nbase_ref = "from-flag"\n')
    assert load_config(start=tmp_path, explicit=named)["defaults"]["base_ref"] == "from-flag"


def test_an_explicit_file_that_is_missing_is_an_error(tmp_path, home):
    with pytest.raises(ConfigError, match="no such config file"):
        load_config(start=tmp_path, explicit=tmp_path / "nope.toml")


def test_a_typo_is_loud_rather_than_silently_ignored(tmp_path, home):
    (tmp_path / "orchestra.toml").write_text("[defaults]\nmax_iteration = 5\n")
    with pytest.raises(ConfigError, match="max_iteration"):
        load_config(start=tmp_path)


def test_an_unknown_section_is_loud(tmp_path, home):
    (tmp_path / "orchestra.toml").write_text('[defalts]\nbase_ref = "x"\n')
    with pytest.raises(ConfigError, match="unknown section"):
        load_config(start=tmp_path)


def test_broken_toml_names_the_file(tmp_path, home):
    (tmp_path / "orchestra.toml").write_text("[defaults\n")
    with pytest.raises(ConfigError, match="orchestra.toml"):
        load_config(start=tmp_path)


def test_a_non_string_prompt_override_is_rejected(tmp_path, home):
    (tmp_path / "orchestra.toml").write_text("[prompt_overrides]\nimplement = 3\n")
    with pytest.raises(ConfigError, match="must be a string"):
        load_config(start=tmp_path)


def test_config_paths_are_least_specific_first(tmp_path, home):
    paths = config_paths(tmp_path)
    assert paths[-1] == tmp_path / "orchestra.toml"
    assert paths[0].name == "config.toml"


def test_pick_prefers_the_flag_then_config_then_default():
    config = {"defaults": {"base_ref": "develop"}}
    assert pick(config, "defaults", "base_ref", "from-flag", "main") == "from-flag"
    assert pick(config, "defaults", "base_ref", None, "main") == "develop"
    assert pick(config, "defaults", "max_iterations", None, 3) == 3
    assert pick({}, "defaults", "base_ref", None, "main") == "main"


def test_pick_treats_a_falsy_flag_as_given():
    """`--gates ''` means "no gates" and must not fall through to the config."""
    config = {"defaults": {"gates": ["investigation"]}}
    assert pick(config, "defaults", "gates", [], ["final"]) == []


def test_pipeline_may_be_an_array_of_tables(tmp_path, home):
    project = tmp_path / "orchestra.toml"
    project.write_text(
        '[[pipeline]]\nid = "build"\nrole = "implement"\n'
        'agent = { vendor = "claude", sandbox = "workspace-write" }\n'
    )
    loaded = load_config(start=tmp_path)
    assert [stage["id"] for stage in loaded["pipeline"]] == ["build"]


def test_a_single_pipeline_table_is_a_loud_error(tmp_path, home):
    """`[pipeline]` instead of `[[pipeline]]` is the mistake TOML makes easy.

    Left to the pipeline layer it would surface as "expected a non-empty list of stages",
    which does not tell you the fix.
    """
    (tmp_path / "orchestra.toml").write_text('[pipeline]\nid = "build"\n')
    with pytest.raises(ConfigError, match=r"\[\[pipeline\]\]"):
        load_config(start=tmp_path)


def test_defaults_may_name_a_pipeline_template(tmp_path, home):
    (tmp_path / "orchestra.toml").write_text('[defaults]\npipeline = "tdd"\n')
    assert load_config(start=tmp_path)["defaults"]["pipeline"] == "tdd"
