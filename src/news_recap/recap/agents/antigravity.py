"""Discover the signed-in account's tier and entitled models without running a prompt."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from pathlib import Path

import msgspec

from news_recap.config import ANTIGRAVITY_API_KEY_VARS

logger = logging.getLogger(__name__)

_DISCOVERY_TIMEOUT = 45
_SHUTDOWN_TIMEOUT = 5


class AntigravityCatalog(msgspec.Struct, frozen=True):
    """Live account metadata returned by ``agy acp`` on ``session/new``."""

    tier_id: str
    current_model_id: str
    model_ids: tuple[str, ...]


def discover_models(agy: str) -> AntigravityCatalog | None:
    """Get a fresh catalog using existing login credentials, never API-key billing."""
    try:
        return asyncio.run(_discover_models(agy))
    except (OSError, ValueError, TimeoutError, KeyError, TypeError) as error:
        logger.error("Cannot verify Antigravity free-tier models: %s", error)
        return None


async def _request(process: asyncio.subprocess.Process, request_id: int, method: str, params: dict):
    assert process.stdin is not None and process.stdout is not None
    request = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    process.stdin.write((json.dumps(request) + "\n").encode())
    await process.stdin.drain()
    while line := await process.stdout.readline():
        response = json.loads(line)
        if not isinstance(response, dict):
            raise TypeError("Invalid Antigravity discovery response")
        if response.get("id") == request_id and "method" not in response:
            if "error" in response:
                raise ValueError(f"Antigravity {method} failed")
            return response["result"]
        if "method" in response and "id" in response:
            # Discovery has no filesystem, terminal, or permission-granting capabilities.
            reply = {
                "jsonrpc": "2.0",
                "id": response["id"],
                "error": {"code": -32601, "message": "Metadata discovery only"},
            }
            process.stdin.write((json.dumps(reply) + "\n").encode())
            await process.stdin.drain()
    raise ValueError("Antigravity closed discovery before returning account metadata")


async def _read_catalog(process: asyncio.subprocess.Process, cwd: str) -> AntigravityCatalog:
    await _request(process, 1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    result = await _request(process, 2, "session/new", {"cwd": cwd, "mcpServers": []})
    # No session/prompt is sent: these calls consume no inference tokens.
    return msgspec.convert(
        {
            "tier_id": result["_meta"]["antigravity"]["tier"]["id"],
            "current_model_id": result["models"]["currentModelId"],
            "model_ids": [model["modelId"] for model in result["models"]["availableModels"]],
        },
        AntigravityCatalog,
    )


async def _discover_models(agy: str) -> AntigravityCatalog:
    env = os.environ.copy()
    for key in ANTIGRAVITY_API_KEY_VARS:
        env.pop(key, None)
    with (
        tempfile.TemporaryDirectory(prefix="news-recap-models-") as tmp,
        (Path(tmp) / "stderr.log").open("w", encoding="utf-8") as stderr,
    ):
        process = await asyncio.create_subprocess_exec(
            agy,
            "acp",
            "--log-file",
            str(Path(tmp) / "agy.log"),
            cwd=tmp,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=stderr,
        )
        try:
            return await asyncio.wait_for(_read_catalog(process, tmp), _DISCOVERY_TIMEOUT)
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), _SHUTDOWN_TIMEOUT)
                except TimeoutError:
                    process.kill()
                    await process.wait()
