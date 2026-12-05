"""Automatic model recovery follows live free-tier entitlements, never model names."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from news_recap.recap.agents import ai_agent
from news_recap.config import Settings
from news_recap.recap.agents.ai_agent import _agy_fallback_models, run_ai_agent
from news_recap.recap.agents.antigravity import AntigravityCatalog
from news_recap.recap.exceptions import RecapPipelineError

OLD_FLAGS = "--model gemini-3.8-flash-low"
CURRENT_FLAGS = "--model gemini-4-hydrogen-low"
# Deliberately fictional: discovery must survive a future family rename without a release.
FUTURE_FLAGS = "--model gemini-9-future-worker-low"
COMMAND = "agy {model} -p task"
REJECTED = {
    "status": "ERROR",
    "response": "",
    "error": "invalid model selection: model is not recognized",
}
ANSWERED = {"status": "SUCCESS", "response": "1: ok\n", "usage": {"total_tokens": 11888}}


def _catalog(*models: str, tier: str = "free-tier", current: str | None = None):
    return AntigravityCatalog(tier, current or models[0], tuple(models))


HYDROGEN = _catalog(
    "gemini-4-hydrogen-high",
    "gemini-4-hydrogen-xhigh",
    "gemini-4-hydrogen-medium",
    "gemini-4-hydrogen-low",
)
FUTURE = _catalog("gemini-9-future-worker-high", "gemini-9-future-worker-low")


@pytest.fixture(autouse=True)
def _fresh_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ai_agent, "_agy_model_switches", {})


def _select(catalog, flags=OLD_FLAGS, command=COMMAND):
    with patch.object(ai_agent, "discover_models", return_value=catalog):
        return _agy_fallback_models(flags, command)


def test_retired_flash_uses_current_free_tier_family():
    assert _select(HYDROGEN) == [CURRENT_FLAGS]


def test_retired_hydrogen_uses_unknown_future_free_family():
    assert _select(FUTURE, CURRENT_FLAGS) == [FUTURE_FLAGS]


def test_provider_selection_wins_over_older_flash_and_alphabetical_order():
    catalog = _catalog(
        "gemini-3.8-flash-low",
        "gemini-8-alphabetically-first-low",
        "gemini-9-future-worker-high",
        "gemini-9-future-worker-low",
        current="gemini-9-future-worker-high",
    )
    assert _select(catalog, CURRENT_FLAGS)[0] == FUTURE_FLAGS


def test_only_advertised_ids_are_candidates():
    assert _select(_catalog("gemini-9-future-worker-high"), CURRENT_FLAGS) == []


@pytest.mark.parametrize("tier", ["paid-tier", "pro-tier", "enterprise", "", "new-unknown-tier"])
def test_paid_or_unknown_tiers_are_not_assumed_free(tier):
    assert _select(_catalog("gemini-4-neon-low", tier=tier)) == []


def test_missing_metadata_does_not_allow_fallback():
    assert _select(None) == []


def test_no_cross_provider_fallback():
    assert _select(_catalog("claude-sonnet-low")) == []


def test_preserves_explicit_effort():
    assert _select(HYDROGEN, "--model retired --effort medium") == [
        "--model gemini-4-hydrogen-medium"
    ]


def test_never_silently_changes_unsupported_effort():
    assert _select(HYDROGEN, "--model retired --effort max") == []


def test_base_alias_defaults_to_low():
    assert _select(HYDROGEN, "--model gemini-4-hydrogen") == [CURRENT_FLAGS]


def test_repairs_supported_family_before_switching():
    catalog = _catalog(
        "gemini-8-existing-low",
        "gemini-9-future-worker-high",
        "gemini-9-future-worker-low",
        current="gemini-9-future-worker-high",
    )
    assert _select(catalog, "--model gemini-8-existing --effort low")[0] == (
        "--model gemini-8-existing-low"
    )


def test_flags_and_quoted_executable_are_preserved():
    with patch.object(ai_agent, "discover_models", return_value=HYDROGEN) as discover:
        assert _agy_fallback_models(
            "--model=retired --effort=low --settings '{\"sandboxMode\":true}'",
            "'/Applications/AGY CLI/agy' {model} -p task",
        ) == [CURRENT_FLAGS + " --settings '{\"sandboxMode\":true}'"]
    discover.assert_called_once_with("/Applications/AGY CLI/agy")


def _fake_launch(tmp_path: Path, envelopes: list[dict], launched: list[str]):
    def launch(*, model: str, **_kw):
        envelope = envelopes[len(launched)]
        launched.append(model)
        stdout, stderr = tmp_path / "stdout.log", tmp_path / "stderr.log"
        stdout.write_text(json.dumps(envelope), "utf-8")
        stderr.write_text("", "utf-8")
        return SimpleNamespace(
            exit_code=0 if envelope["status"] == "SUCCESS" else 1,
            timed_out=False,
            stdout_path=stdout,
            stderr_path=stderr,
        )

    return launch


def _run(tmp_path, launch, catalog=HYDROGEN, *, model=OLD_FLAGS, command=COMMAND):
    routing = SimpleNamespace(
        agent="antigravity",
        model=model,
        command_template=command,
        execution_backend="cli",
        extra_env=None,
    )
    inp = MagicMock()
    inp.data_dir = str(tmp_path)
    inp.routing_defaults.task_type_timeout_map = {}
    inp.routing_defaults.agent_api_key_vars = {}
    with (
        patch.object(ai_agent, "read_manifest"),
        patch.object(ai_agent, "read_pipeline_input", return_value=inp),
        patch.object(ai_agent, "resolve_routing_for_enqueue", return_value=routing),
        patch.object(ai_agent, "_run_agent_cli", side_effect=launch),
        patch.object(ai_agent, "discover_models", return_value=catalog) as discover,
    ):
        result = run_ai_agent(str(tmp_path), "recap_enrich", "enrich-1")
    return result, discover.call_count


def test_successful_replacement_is_reused_without_rediscovery(tmp_path):
    launched = []
    launch = _fake_launch(tmp_path, [REJECTED, ANSWERED, ANSWERED], launched)
    assert _run(tmp_path, launch, FUTURE, model=CURRENT_FLAGS) == ("enrich-1", 1)
    assert _run(tmp_path, launch, FUTURE, model=CURRENT_FLAGS) == ("enrich-1", 0)
    assert launched == [CURRENT_FLAGS, FUTURE_FLAGS, FUTURE_FLAGS]


def test_success_without_rejection_does_not_discover(tmp_path):
    launched = []
    assert _run(tmp_path, _fake_launch(tmp_path, [ANSWERED], launched)) == ("enrich-1", 0)
    assert launched == [OLD_FLAGS]


def test_rejected_replacement_is_not_cached_or_looped(tmp_path):
    launched = []
    with pytest.raises(RecapPipelineError, match="Invalid model/effort selection"):
        _run(tmp_path, _fake_launch(tmp_path, [REJECTED, REJECTED], launched))
    assert launched == [OLD_FLAGS, CURRENT_FLAGS]
    assert ai_agent._agy_model_switches == {}
    assert not (tmp_path / "config.toml").exists()


def test_rejection_moves_to_next_entitled_model(tmp_path):
    launched = []
    catalog = _catalog("gemini-8-worker-low", "gemini-9-future-worker-low")
    launch = _fake_launch(tmp_path, [REJECTED, REJECTED, ANSWERED], launched)
    assert _run(tmp_path, launch, catalog) == ("enrich-1", 1)
    assert launched == [OLD_FLAGS, "--model gemini-8-worker-low", FUTURE_FLAGS]
    assert ai_agent._agy_model_switches[(COMMAND, OLD_FLAGS)] == FUTURE_FLAGS


def test_retired_cached_replacement_is_evicted(tmp_path):
    ai_agent._agy_model_switches[(COMMAND, OLD_FLAGS)] = CURRENT_FLAGS
    launched = []
    launch = _fake_launch(tmp_path, [REJECTED, ANSWERED], launched)
    assert _run(tmp_path, launch, FUTURE) == ("enrich-1", 1)
    assert launched == [CURRENT_FLAGS, FUTURE_FLAGS]


def test_cache_is_scoped_to_command_template(tmp_path):
    ai_agent._agy_model_switches[("other-agy {model}", OLD_FLAGS)] = CURRENT_FLAGS
    launched = []
    assert _run(tmp_path, _fake_launch(tmp_path, [ANSWERED], launched)) == ("enrich-1", 0)
    assert launched == [OLD_FLAGS]


@pytest.mark.parametrize(
    "error", ["Individual quota reached", "You are not logged in", "network error"]
)
@pytest.mark.parametrize("after_rejection", [False, True])
def test_other_errors_do_not_trigger_further_switches(tmp_path, error, after_rejection):
    launched = []
    failure = {"status": "ERROR", "response": "", "error": error}
    envelopes = ([REJECTED] if after_rejection else []) + [failure]
    catalog = _catalog("gemini-8-worker-low", "gemini-9-future-worker-low")
    with pytest.raises(RecapPipelineError):
        _run(tmp_path, _fake_launch(tmp_path, envelopes, launched), catalog)
    assert len(launched) == len(envelopes)
    assert ai_agent._agy_model_switches == {}


def test_no_repeated_candidate_and_retry_count_is_bounded(tmp_path):
    models = tuple(f"gemini-{n}-worker-low" for n in range(4, 12))
    launched = []
    launch = _fake_launch(tmp_path, [REJECTED] * 4, launched)
    with pytest.raises(RecapPipelineError):
        _run(tmp_path, launch, _catalog(*models, *models), model="--model retired")
    assert len(launched) == 4
    assert len(set(launched)) == 4


def test_identical_rejected_flags_are_not_retried(tmp_path):
    launched = []
    with pytest.raises(RecapPipelineError):
        _run(tmp_path, _fake_launch(tmp_path, [REJECTED], launched), model=CURRENT_FLAGS)
    assert launched == [CURRENT_FLAGS]


def test_successful_replacement_survives_process_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("NEWS_RECAP_DATA_DIR", str(tmp_path))
    launched = []
    launch = _fake_launch(tmp_path, [REJECTED, ANSWERED], launched)
    assert _run(tmp_path, launch, FUTURE, model=CURRENT_FLAGS) == ("enrich-1", 1)

    # A new command has no in-memory cache and reads the saved settings instead.
    ai_agent._agy_model_switches.clear()
    model = Settings.load().orchestrator.task_model_map["recap_enrich"]["antigravity"]["model"]
    assert model == FUTURE_FLAGS
    launched = []
    assert _run(tmp_path, _fake_launch(tmp_path, [ANSWERED], launched), model=model) == (
        "enrich-1",
        0,
    )
    assert launched == [FUTURE_FLAGS]


def test_cannot_save_replacement_warns_but_task_succeeds(tmp_path, caplog):
    launched = []
    launch = _fake_launch(tmp_path, [REJECTED, ANSWERED], launched)
    with patch.object(
        ai_agent, "save_antigravity_model_replacement", side_effect=OSError("read only")
    ):
        assert _run(tmp_path, launch, FUTURE, model=CURRENT_FLAGS) == ("enrich-1", 1)
    assert "could not be saved" in caplog.text


@pytest.mark.parametrize(
    "failure",
    [
        REJECTED,
        {"status": "SUCCESS", "response": ""},
        {"status": "ERROR", "response": "", "error": "Individual quota reached"},
    ],
)
def test_unsuccessful_replacements_are_never_persisted(tmp_path, failure):
    launched = []
    launch = _fake_launch(tmp_path, [REJECTED, failure], launched)
    with pytest.raises(RecapPipelineError):
        _run(tmp_path, launch, FUTURE, model=CURRENT_FLAGS)
    assert not (tmp_path / "config.toml").exists()


def test_second_retirement_updates_previously_saved_replacement(tmp_path, monkeypatch):
    monkeypatch.setenv("NEWS_RECAP_DATA_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        f"[llm]\nmodels.recap_enrich.antigravity = '{CURRENT_FLAGS}'\n"
    )
    ai_agent._agy_model_switches[(COMMAND, OLD_FLAGS)] = CURRENT_FLAGS
    launched = []
    launch = _fake_launch(tmp_path, [REJECTED, ANSWERED], launched)
    _run(tmp_path, launch, FUTURE)
    assert (
        Settings.load().orchestrator.task_model_map["recap_enrich"]["antigravity"]["model"]
        == FUTURE_FLAGS
    )
