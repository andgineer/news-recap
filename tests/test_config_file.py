"""config.toml: the generated template, ``config set`` and the ``config`` command."""

from __future__ import annotations

import tomllib
from os import environ
from pathlib import Path

import pytest
from click.testing import CliRunner

from news_recap.config import Settings
from news_recap.config_file import (
    ConfigError,
    SECTIONS,
    TOP_LEVEL,
    load_config_file,
    render_template,
    save_antigravity_model_replacement,
    set_config_value,
)
from news_recap.main import news_recap
from news_recap.recap.jev.policy import split_policy_topics


def _data_dir() -> Path:
    return Path(environ["NEWS_RECAP_DATA_DIR"])


def _defaults() -> Settings:
    return Settings.defaults(_data_dir())


def test_template_sets_the_everyday_keys_and_comments_out_the_rest(tmp_path: Path) -> None:
    text = render_template(_defaults())
    path = tmp_path / "config.toml"
    path.write_text(text, "utf-8")

    parsed = tomllib.loads(text)
    assert set(parsed) == {k.name for k in TOP_LEVEL} | set(SECTIONS)
    assert all(parsed[section] == {} for section in SECTIONS)  # advanced keys commented out
    for section, keys in SECTIONS.items():
        for key in keys:
            assert f"# {key.name}" in text, f"{section}.{key.name} missing from the template"
    assert 'exclude = """\nhoroscopes\nmedical advice\n' in text
    assert "antigravity (free Gemini tier, no keys) | codex | claude" in text
    assert "# classify_backend" not in text and "llm | jev" in text

    values = {key.name: value for key, value in load_config_file(path)}
    preferences = _defaults().preferences
    assert split_policy_topics(values["exclude"]) == split_policy_topics(preferences.exclude)
    assert split_policy_topics(values["follow"]) == split_policy_topics(preferences.follow)


def test_template_file_loads_to_the_release_defaults(write_config) -> None:
    write_config(render_template(_defaults()))
    loaded = Settings.load()
    defaults = Settings.defaults(loaded.data_dir)
    assert loaded.ingestion == defaults.ingestion
    assert loaded.dedup == defaults.dedup
    assert loaded.orchestrator.task_model_map == defaults.orchestrator.task_model_map
    assert loaded.orchestrator.default_agent == "antigravity"
    assert loaded.preferences.language == defaults.preferences.language


def test_set_keeps_comments_and_writes_topics_one_per_line(write_config) -> None:
    path = write_config(render_template(_defaults()))
    with path.open("a", encoding="utf-8") as f:
        f.write("# my own note\n")

    set_config_value(path, _defaults(), "exclude", ["horoscopes", "  ", "sports (except Russia)"])
    set_config_value(path, _defaults(), "rss", ["https://a.example/rss", "https://b.example/rss"])
    set_config_value(path, _defaults(), "classify_backend", ["jev"])

    text = path.read_text("utf-8")
    assert "# my own note" in text
    assert "# lookback_days = 2" in text
    assert 'exclude = """\nhoroscopes\nsports (except Russia)\n"""' in text
    settings = Settings.load()
    assert settings.preferences.exclude == "horoscopes\nsports (except Russia)"
    assert settings.rss.feed_urls == ("https://a.example/rss", "https://b.example/rss")


def test_set_creates_the_file_from_the_template() -> None:
    path = _data_dir() / "config.toml"
    set_config_value(path, _defaults(), "language", ["en"])
    text = path.read_text("utf-8")
    assert 'language = "en"' in text
    assert "[ingestion]" in text


@pytest.mark.parametrize(
    ("name", "values", "match"),
    [
        ("lookback_days", ["3"], "unknown key 'lookback_days'"),
        ("agent", ["gemini"], "agent must be one of antigravity | codex | claude"),
        ("dedup_backend", ["yes"], "dedup_backend must be one of llm | jev"),
        ("rss", ["ftp://a.example/rss"], "not an http"),
        ("language", ["en", "ru"], "takes one value"),
        ("language", [], "needs a value"),
    ],
)
def test_set_rejects_bad_input(name: str, values: list[str], match: str) -> None:
    path = _data_dir() / "config.toml"
    with pytest.raises(ValueError, match=match):
        set_config_value(path, _defaults(), name, values)
    assert not path.exists()


def test_config_command_creates_and_shows_the_file() -> None:
    result = CliRunner().invoke(news_recap, ["--no-color", "config"])

    assert result.exit_code == 0, result.output
    path = _data_dir() / "config.toml"
    assert path.exists()
    assert f"Created {path}" in result.output
    assert "agent = antigravity" in result.output
    assert "    horoscopes" in result.output
    assert "rss: (none)" in result.output

    again = CliRunner().invoke(news_recap, ["--no-color", "config"])
    assert "Created" not in again.output


def test_config_set_command() -> None:
    runner = CliRunner()
    result = runner.invoke(
        news_recap, ["--no-color", "config", "set", "rss", "https://a.example/rss"]
    )
    assert result.exit_code == 0, result.output
    assert "https://a.example/rss" in result.output
    assert Settings.load().rss.feed_urls == ("https://a.example/rss",)

    bad = runner.invoke(news_recap, ["--no-color", "config", "set", "agent", "gemini"])
    assert bad.exit_code != 0
    assert "agent must be one of" in bad.output


def test_config_command_reports_a_broken_file(write_config) -> None:
    write_config("langauge = 'en'\n")
    result = CliRunner().invoke(news_recap, ["--no-color", "config"])
    assert result.exit_code != 0
    assert "unknown key langauge" in result.output


@pytest.mark.parametrize("command", [["ingest"], ["list"], ["info"]])
def test_broken_config_is_a_clean_error_for_every_command(write_config, command) -> None:
    write_config("agent = 'Claude'\n[ingestion]\nretention_days = 0\n")
    result = CliRunner().invoke(news_recap, ["--no-color", *command], env={"COLUMNS": "500"})
    assert result.exit_code == 1
    assert "agent must be one of antigravity | codex | claude" in result.output
    assert "config.toml" in result.output
    assert not isinstance(result.exception, ConfigError)


def test_out_of_range_value_names_the_file(write_config) -> None:
    path = write_config("[ingestion]\nretention_days = 0\n")
    result = CliRunner().invoke(news_recap, ["--no-color", "list"], env={"COLUMNS": "500"})
    assert result.exit_code == 1
    assert f"{path}: ingestion.retention_days must be >= 1." in result.output


def _invoke(*args: str):
    return CliRunner().invoke(news_recap, ["--no-color", *args], env={"COLUMNS": "500"})


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("", "config.toml: rss has no feed URL"),
        ('rss = ["example.com/rss"]\n', "config.toml: rss: Invalid RSS feed URL"),
        (
            'rss = ["https://a.example/rss"]\n[fetch]\ndefault_items_per_feed = 0\n',
            "config.toml: fetch.default_items_per_feed must be a positive integer",
        ),
    ],
)
def test_ingest_reports_feed_problems_cleanly(write_config, text: str, match: str) -> None:
    write_config(text)
    result = _invoke("ingest")
    assert result.exit_code == 1
    assert match in result.output
    assert not isinstance(result.exception, ConfigError)


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("[llm]\nmodels.recap_clasify.claude = 'x'\n", "unknown task llm.models.recap_clasify"),
        ("[api]\nmodel_map.recap_dedupe = 'x'\n", "unknown task api.model_map.recap_dedupe"),
        (
            "[llm]\nmodels.recap_classify.gemini = 'x'\n",
            "llm.models.recap_classify.gemini: agent must be one of",
        ),
    ],
)
def test_model_map_mistakes_name_the_config_key(write_config, text: str, match: str) -> None:
    path = write_config(text)
    result = _invoke("list")
    assert result.exit_code == 1
    assert str(path) in result.output
    assert match in result.output


def test_config_set_on_an_unparseable_file_names_it(write_config) -> None:
    path = write_config("language = 'en'\nlanguage = 'ru'\n")
    result = _invoke("config", "set", "agent", "codex")
    assert result.exit_code == 1
    assert str(path) in result.output


def test_language_must_be_a_language_code() -> None:
    with pytest.raises(ValueError, match="BCP-47"):
        set_config_value(_data_dir() / "config.toml", _defaults(), "language", ["English"])
    result = _invoke("create", "--language", "English")
    assert result.exit_code == 2
    assert "BCP-47" in result.output


def test_non_utf8_config_is_a_clean_error(write_config) -> None:
    path = write_config("")
    path.write_bytes('follow = "Сербия"\n'.encode("cp1251"))
    result = _invoke("list")
    assert result.exit_code == 1
    assert "not UTF-8" in result.output
    result = _invoke("config", "set", "agent", "codex")
    assert result.exit_code == 1
    assert f"{path}: not UTF-8" in result.output


def test_config_command_reports_what_other_commands_reject(write_config) -> None:
    write_config("[ingestion]\nretention_days = 0\n")
    result = _invoke("config")
    assert result.exit_code == 1
    assert "ingestion.retention_days must be >= 1" in result.output


@pytest.mark.parametrize(
    "text",
    [
        'rss = ["example.com/rss"]\n',
        "[fetch]\ndefault_items_per_feed = 0\n",
        '[fetch]\nper_feed_items = { "notaurl" = 5 }\n',
    ],
)
def test_config_command_reports_bad_feed_settings(write_config, text: str) -> None:
    write_config(text)
    result = _invoke("config")
    assert result.exit_code == 1
    assert "config.toml" in result.output


def test_config_command_accepts_a_fresh_install_without_feeds() -> None:
    assert _invoke("config").exit_code == 0


def test_save_model_replacement_pins_inherited_defaults() -> None:
    path = _data_dir() / "config.toml"
    defaults = _defaults()
    old = defaults.orchestrator.task_model_map["recap_enrich"]["antigravity"]["model"]
    new = "--model gemini-9-future-worker-low"

    changed = save_antigravity_model_replacement(path, defaults, old, new)

    assert changed == len(defaults.orchestrator.task_model_map)
    assert "# Advanced:" in path.read_text()
    assert all(
        models["antigravity"]["model"] == new
        for models in Settings.load().orchestrator.task_model_map.values()
    )


@pytest.mark.parametrize(
    "model_settings",
    [
        "[llm]\nmodels.recap_enrich.antigravity = '--model retired' # my note\n"
        "models.recap_enrich.claude = '--model haiku'\n",
        "[llm.models.recap_enrich]\nantigravity = '--model retired' # my note\n"
        "claude = '--model haiku'\n",
        "[llm]\nmodels = { recap_enrich = { antigravity = '--model retired', "
        "claude = '--model haiku' } } # my note\n",
    ],
)
def test_save_model_replacement_preserves_comments_and_other_agents(write_config, model_settings):
    path = write_config("language = 'en' # keep language\n" + model_settings)
    new = "--model gemini-9-future-worker-low"
    assert save_antigravity_model_replacement(path, _defaults(), "--model retired", new) == 1
    assert "# my note" in path.read_text()
    assert "# keep language" in path.read_text()
    settings = Settings.load()
    assert settings.preferences.language == "en"
    assert settings.orchestrator.task_model_map["recap_enrich"]["antigravity"]["model"] == new
    assert (
        settings.orchestrator.task_model_map["recap_enrich"]["claude"]["model"] == "--model haiku"
    )


def test_save_model_replacement_keeps_newer_user_choice_and_other_efforts(write_config):
    path = write_config(
        "[llm]\nmodels.recap_enrich.antigravity = '--model user-choice'\n"
        "models.recap_dedup.antigravity = '--model gemini-4-hydrogen-high'\n"
    )
    new = "--model gemini-9-future-worker-low"
    defaults = _defaults()
    old = defaults.orchestrator.task_model_map["recap_classify"]["antigravity"]["model"]
    save_antigravity_model_replacement(path, defaults, old, new)
    models = Settings.load().orchestrator.task_model_map
    assert models["recap_enrich"]["antigravity"]["model"] == "--model user-choice"
    assert models["recap_dedup"]["antigravity"]["model"] == "--model gemini-4-hydrogen-high"
    assert models["recap_classify"]["antigravity"]["model"] == new


def test_save_model_replacement_without_matching_settings_does_not_create_file():
    path = _data_dir() / "config.toml"
    assert (
        save_antigravity_model_replacement(path, _defaults(), "--model stale", "--model new") == 0
    )
    assert not path.exists()


def test_save_model_replacement_does_not_overwrite_broken_config(write_config):
    path = write_config("language = [\n")
    with pytest.raises(ConfigError):
        save_antigravity_model_replacement(path, _defaults(), "--model old", "--model new")
    assert path.read_text() == "language = [\n"
