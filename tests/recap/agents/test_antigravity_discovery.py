"""Metadata discovery checks account entitlements without sending an inference prompt."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from news_recap.recap.agents import antigravity
from news_recap.recap.agents.antigravity import AntigravityCatalog, discover_models

SESSION = {
    "_meta": {"antigravity": {"tier": {"id": "free-tier"}}},
    "models": {
        "currentModelId": "gemini-9-new-family-high",
        "availableModels": [
            {"modelId": "gemini-9-new-family-high", "name": "New family (High)"},
            {"modelId": "gemini-9-new-family-low", "name": "New family (Low)"},
        ],
    },
}


def _process_factory(messages, captured, *, end_stream=True):
    async def create(*args, **kwargs):
        stdout = antigravity.asyncio.StreamReader()
        for message in messages:
            stdout.feed_data((json.dumps(message) + "\n").encode())
        if end_stream:
            stdout.feed_eof()
        process = SimpleNamespace(
            stdin=SimpleNamespace(write=MagicMock(), drain=AsyncMock()),
            stdout=stdout,
            returncode=None,
            terminate=MagicMock(),
            kill=MagicMock(),
            wait=AsyncMock(return_value=0),
        )
        captured.update(args=args, kwargs=kwargs, process=process)
        return process

    return create


def _messages(session=SESSION):
    return [
        {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}},
        {"jsonrpc": "2.0", "method": "session/update", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "result": session},
    ]


def test_discovers_live_tier_and_models_without_prompt(monkeypatch):
    captured = {}
    for key in antigravity.ANTIGRAVITY_API_KEY_VARS:
        monkeypatch.setenv(key, "must-not-reach-discovery")
    with patch.object(
        antigravity.asyncio,
        "create_subprocess_exec",
        side_effect=_process_factory(_messages(), captured),
    ):
        catalog = discover_models("/path with spaces/agy")
    assert catalog == AntigravityCatalog(
        "free-tier",
        "gemini-9-new-family-high",
        ("gemini-9-new-family-high", "gemini-9-new-family-low"),
    )
    assert captured["args"][:2] == ("/path with spaces/agy", "acp")
    assert not set(antigravity.ANTIGRAVITY_API_KEY_VARS) & captured["kwargs"]["env"].keys()
    process = captured["process"]
    requests = [json.loads(call.args[0]) for call in process.stdin.write.call_args_list]
    assert [r["method"] for r in requests] == ["initialize", "session/new"]
    assert requests[0]["params"]["clientCapabilities"] == {}
    assert requests[1]["params"]["mcpServers"] == []
    process.terminate.assert_called_once()
    process.wait.assert_awaited_once()


@pytest.mark.parametrize(
    "session",
    [
        {},
        {"models": SESSION["models"]},
        {**SESSION, "models": {"currentModelId": 123, "availableModels": []}},
        {**SESSION, "_meta": None},
    ],
)
def test_missing_or_malformed_metadata_is_not_assumed_free(session):
    captured = {}
    with patch.object(
        antigravity.asyncio,
        "create_subprocess_exec",
        side_effect=_process_factory(_messages(session), captured),
    ):
        assert discover_models("agy") is None
    captured["process"].terminate.assert_called_once()


@pytest.mark.parametrize(
    "messages",
    [
        [],
        [{"id": 1, "error": {"code": -32000, "message": "Authentication required"}}],
    ],
)
def test_early_exit_or_auth_error_fails_without_interactive_login(messages):
    captured = {}
    with patch.object(
        antigravity.asyncio,
        "create_subprocess_exec",
        side_effect=_process_factory(messages, captured),
    ):
        assert discover_models("agy") is None
    assert all(
        "authenticate" not in str(call) for call in captured["process"].stdin.write.call_args_list
    )


def test_discovery_timeout_terminates_process():
    captured = {}
    with (
        patch.object(antigravity, "_DISCOVERY_TIMEOUT", 0.01),
        patch.object(
            antigravity.asyncio,
            "create_subprocess_exec",
            side_effect=_process_factory([], captured, end_stream=False),
        ),
    ):
        assert discover_models("agy") is None
    captured["process"].terminate.assert_called_once()


def test_missing_executable_is_reported():
    with patch.object(antigravity.asyncio, "create_subprocess_exec", side_effect=FileNotFoundError):
        assert discover_models("agy") is None


def test_discovery_refuses_server_tool_or_permission_requests():
    captured = {}
    messages = _messages()
    messages.insert(1, {"id": 10, "method": "session/request_permission", "params": {}})
    with patch.object(
        antigravity.asyncio,
        "create_subprocess_exec",
        side_effect=_process_factory(messages, captured),
    ):
        assert discover_models("agy") is not None
    replies = [json.loads(call.args[0]) for call in captured["process"].stdin.write.call_args_list]
    assert replies[2] == {
        "jsonrpc": "2.0",
        "id": 10,
        "error": {"code": -32601, "message": "Metadata discovery only"},
    }
