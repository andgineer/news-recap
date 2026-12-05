"""Execute an LLM agent as a CLI subprocess or via direct API transport.

The function receives a pre-materialized workdir path, resolves agent routing,
and delegates execution to ``_run_agent_cli`` (CLI backend) or
``run_api_agent`` (API backend).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from news_recap.config import ANTIGRAVITY_API_KEY_VARS, TYPESAFE_API_KEY_VAR, Settings
from news_recap.config_file import config_path, save_antigravity_model_replacement
from news_recap.recap.agents.antigravity import discover_models
from news_recap.recap.agents.api_agent import run_api_agent
from news_recap.recap.agents.routing import resolve_routing_for_enqueue
from news_recap.recap.agents.subprocess import (
    SubprocessError,
    build_run_args,
    run_subprocess,
)
from news_recap.recap.contracts import (
    TaskManifest,
    read_manifest,
    read_task_input,
)
from news_recap.recap.exceptions import RecapPipelineError
from news_recap.recap.storage.pipeline_io import read_pipeline_input

if TYPE_CHECKING:
    from collections.abc import Callable

    from news_recap.recap.agents.concurrency import ConcurrencyController
    from news_recap.recap.agents.transport import LLMTransport

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT = 600
_TAIL_LINES = 30


def run_ai_agent(  # noqa: PLR0913
    pipeline_dir: str,
    step_name: str,
    task_id: str,
    stop_event: threading.Event | None = None,
    *,
    transport: LLMTransport | None = None,
    concurrency_controller: ConcurrencyController | None = None,
) -> str:
    """Execute an LLM agent, return *task_id* on success.

    Dispatches to the API backend (``run_api_agent``) when routing resolves
    ``execution_backend == "api"``, otherwise runs a CLI subprocess.
    """

    manifest_path = Path(pipeline_dir) / task_id / "meta" / "task_manifest.json"
    manifest = read_manifest(manifest_path)

    inp = read_pipeline_input(pipeline_dir)
    routing = resolve_routing_for_enqueue(
        defaults=inp.routing_defaults,
        task_type=step_name,
        agent_override=inp.agent_override,
        model_override=None,
    )
    timeout = inp.routing_defaults.task_type_timeout_map.get(step_name, _DEFAULT_TIMEOUT)
    is_agy = routing.agent == "antigravity"
    model = routing.model

    logger.info(
        "[dim][cyan]%s:[/cyan] backend=%s agent=%s model=%s timeout=%ds[/dim]",
        step_name,
        routing.execution_backend,
        routing.agent,
        model,
        timeout,
    )

    if routing.execution_backend == "api":
        if transport is None or concurrency_controller is None:
            raise RecapPipelineError(
                step_name,
                "transport and concurrency_controller are required for execution_backend=api "
                "(programming error: they were not passed to run_ai_agent)",
            )
        return run_api_agent(
            pipeline_dir=pipeline_dir,
            step_name=step_name,
            task_id=task_id,
            model=routing.model,
            transport=transport,
            concurrency_controller=concurrency_controller,
            timeout=timeout,
            max_backoff=concurrency_controller.max_backoff,
            jitter=concurrency_controller.jitter,
            stop_event=stop_event,
        )

    def launch(model: str):
        return _run_agent_cli(
            manifest=manifest,
            timeout_seconds=timeout,
            command_template=routing.command_template,
            model=model,
            extra_env=routing.extra_env,
            api_key_vars=inp.routing_defaults.agent_api_key_vars.get(routing.agent, []),
            use_api_key=inp.use_api_key,
            log_label=step_name,
            stop_event=stop_event,
        )

    step_start = time.monotonic()
    if is_agy:
        result, envelope_usage = _launch_agy(
            launch,
            model,
            routing.command_template,
            step_name,
            on_switch=lambda rejected, replacement: _save_agy_model(
                Path(inp.data_dir),
                rejected,
                replacement,
            ),
        )
    else:
        result, envelope_usage = launch(model), None
    elapsed = time.monotonic() - step_start
    tokens = (
        envelope_usage.get("total_tokens")
        if envelope_usage
        else _parse_tokens_used(result.stderr_path)
    )

    m, s = divmod(int(elapsed), 60)
    t = f"{m}m {s}s" if m else f"{elapsed:.1f}s"
    tokens_str = f" tokens={tokens:,}" if tokens else ""
    logger.info(
        "[green]✓[/green] [cyan]%s:[/cyan] Finished in %s%s",
        step_name,
        t,
        tokens_str,
    )

    _save_usage(
        Path(pipeline_dir) / task_id,
        elapsed=elapsed,
        tokens=tokens,
        breakdown=envelope_usage,
    )

    if result.exit_code == 0:
        try:
            stdout_empty = not result.stdout_path.read_text("utf-8").strip()
        except OSError:
            stdout_empty = True
        if stdout_empty:
            _log_agent_output(logger, step_name, result)
            summary = _summarise_output(result)
            detail = (
                f": {summary}" if summary else " — run the agent interactively to check quota/auth"
            )
            raise RecapPipelineError(step_name, f"{routing.agent}: no output produced{detail}")
        return task_id

    _log_agent_output(logger, step_name, result)
    summary = _summarise_output(result)
    if result.timed_out:
        detail = f" ({summary})" if summary else ""
        error = f"{routing.agent}: agent timed out{detail}"
    elif summary:
        error = f"{routing.agent}: {summary}"
    else:
        error = f"{routing.agent}: agent exit code {result.exit_code}"
    raise RecapPipelineError(step_name, error)


def _read_stderr_safe(path: Path) -> str:
    try:
        return path.read_text("utf-8", errors="replace").strip()
    except OSError:
        return ""


# agy logs "You are not logged into Antigravity" on every start, before it
# refreshes the keyring token — the message only means anything if the run never
# went on to report a successful auth.
_AUTH_SUCCEEDED = re.compile(
    r"silent auth succeeded|authenticated successfully|authenticated via keyring",
    re.IGNORECASE,
)

# agy reports the remaining quota window as "Resets in 103h45m22s".
_RESET_IN_RE = re.compile(
    r"Resets? in\s+(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?",
    re.IGNORECASE,
)
_DAILY_WINDOW = timedelta(hours=24)

_AGY_MODEL_REJECTED = re.compile(r"invalid model selection|requires --effort", re.IGNORECASE)


def _parse_reset_in(text: str) -> timedelta | None:
    match = _RESET_IN_RE.search(text)
    if match is None or not any(match.groups()):
        return None
    days, hours, minutes, seconds = (int(g or 0) for g in match.groups())
    return timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)


def _format_duration(delta: timedelta) -> str:
    total = int(delta.total_seconds())
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    parts = [f"{days}d", f"{hours}h", f"{minutes}m"] if days else [f"{hours}h", f"{minutes}m"]
    return " ".join(p for p in parts if not p.startswith("0")) or "less than a minute"


def _quota_summary(text: str) -> str:
    delta = _parse_reset_in(text)
    if delta is None:
        return (
            "Antigravity quota exhausted, no reset time reported — "
            "switch agent (--agent claude|codex) or upgrade the plan"
        )
    reset_at = datetime.now().astimezone() + delta
    window = "weekly" if delta > _DAILY_WINDOW else "daily"
    advice = (
        "retrying today will not help"
        if delta > _DAILY_WINDOW
        else "retry after the reset or reduce the workload"
    )
    return (
        f"Antigravity {window} quota exhausted — resets in {_format_duration(delta)}, "
        f"around {reset_at:%Y-%m-%d %H:%M %Z}; {advice}. "
        "Switch agent (--agent claude|codex) or upgrade the Antigravity plan"
    )


_KNOWN_ERRORS: list[tuple[re.Pattern[str], str | Callable[[str], str], re.Pattern[str] | None]] = [
    (
        re.compile(r"Individual quota reached|upgrade your subscription", re.IGNORECASE),
        _quota_summary,
        None,
    ),
    (
        re.compile(r"not logged into Antigravity|You are not logged in", re.IGNORECASE),
        "Not logged into Antigravity — run: agy login",
        _AUTH_SUCCEEDED,
    ),
    (
        _AGY_MODEL_REJECTED,
        "Invalid model/effort selection — run 'agy models' and update [llm].models in config.toml",
        None,
    ),
    (
        re.compile(
            r"credit balance.{0,20}(too low|insufficient)|insufficient.{0,20}(funds|credits)",
            re.IGNORECASE,
        ),
        "Credit balance too low — add credits to continue",
        None,
    ),
    (
        re.compile(r"RetryableQuotaError:.*exhausted your capacity", re.IGNORECASE),
        "Antigravity API quota exhausted (rate limit) — reduce parallelism or wait",
        None,
    ),
    (
        re.compile(r"OverloadedError|overloaded_error", re.IGNORECASE),
        "Claude API overloaded — reduce parallelism or retry later",
        None,
    ),
    (
        # A bare 429 also matches PIDs and trace ids in agent logs.
        re.compile(
            r"rate.?limit|too many requests|\b(status|code|http)\b\W{0,10}429",
            re.IGNORECASE,
        ),
        "API rate limit hit — reduce parallelism or wait",
        None,
    ),
]


def _summarise_stderr(text: str) -> str | None:
    """Return a one-line summary if *text* matches a known error pattern."""
    for pattern, summary, negated_by in _KNOWN_ERRORS:
        if pattern.search(text) and not (negated_by and negated_by.search(text)):
            return summary(text) if callable(summary) else summary
    return None


def _summarise_output(result) -> str | None:
    """Check both stderr and stdout for known error patterns."""
    for path in (result.stderr_path, result.stdout_path):
        text = _read_stderr_safe(path)
        if text:
            summary = _summarise_stderr(text)
            if summary:
                return summary
    return None


def _log_agent_output(logger, step_name: str, result) -> None:
    """Read the tail of agent stderr/stdout and log it for quick diagnosis."""
    for label, path in [("stderr", result.stderr_path), ("stdout", result.stdout_path)]:
        try:
            text = path.read_text("utf-8", errors="replace").strip()
        except OSError:
            continue
        if not text:
            continue
        if label == "stderr":
            summary = _summarise_stderr(text)
            if summary:
                logger.error(
                    "[cyan]%s:[/cyan] agent %s: %s\nFull agent log: %s",
                    step_name,
                    label,
                    summary,
                    path,
                )
                continue
        lines = text.splitlines()
        tail = lines[-_TAIL_LINES:]
        truncated = f"(last {_TAIL_LINES}/{len(lines)} lines)\n" if len(lines) > _TAIL_LINES else ""
        logger.error(
            "[cyan]%s:[/cyan] agent %s:\n%s%s",
            step_name,
            label,
            truncated,
            "\n".join(tail),
        )


_TOKENS_RE = re.compile(r"tokens\s+used\s*\n\s*([\d,]+)", re.IGNORECASE)


def _parse_tokens_used(stderr_path: Path) -> int | None:
    """Extract token count from agent stderr (codex format: ``tokens used\\n12,033``)."""
    try:
        text = stderr_path.read_text("utf-8", errors="replace")
    except OSError:
        return None
    m = _TOKENS_RE.search(text)
    if m:
        return int(m.group(1).replace(",", ""))
    return None


_USAGE_BREAKDOWN_KEYS = (
    "input_tokens",
    "output_tokens",
    "thinking_tokens",
    "cache_read_tokens",
    "total_tokens",
)


def _unwrap_agy_envelope(result) -> dict[str, int] | None:
    """Replace agy's ``--output-format json`` envelope in stdout with its response text.

    The envelope's error goes to stderr, where quota/auth detection looks.
    Returns the envelope's usage, or ``None`` when stdout is not an envelope.
    """
    try:
        envelope = json.loads(result.stdout_path.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(envelope, dict) or "response" not in envelope:
        return None
    result.stdout_path.write_text(envelope.get("response") or "", "utf-8")
    if error := envelope.get("error"):
        with result.stderr_path.open("a", encoding="utf-8") as f:
            f.write(f"\n{error}\n")
    usage = envelope.get("usage")
    if not isinstance(usage, dict):
        return None
    return {k: v for k, v in usage.items() if k in _USAGE_BREAKDOWN_KEYS and isinstance(v, int)}


_EFFORT_LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max")
_MAX_AGY_FALLBACKS = 3

# (command template, configured flags) → replacement that completed a launch.
_agy_model_switches: dict[tuple[str, str], str] = {}
_agy_switch_lock = threading.Lock()


def _launch_agy(
    launch,
    model: str,
    command_template: str,
    step_name: str,
    *,
    on_switch: Callable[[str, str], None] | None = None,
):
    """Try each available worker model at most once, only on model rejection."""
    cache_key = (command_template, model)
    with _agy_switch_lock:
        selected = _agy_model_switches.get(cache_key, model)
    result = launch(selected)
    usage = _unwrap_agy_envelope(result)
    if not _agy_rejected_model(result):
        return result, usage

    with _agy_switch_lock:
        _agy_model_switches.pop(cache_key, None)
    rejected = selected
    attempted = {shlex.join(shlex.split(selected)), shlex.join(shlex.split(model))}
    for replacement in _agy_fallback_models(model, command_template)[:_MAX_AGY_FALLBACKS]:
        if replacement in attempted:
            continue
        attempted.add(replacement)
        logger.warning(
            "[cyan]%s:[/cyan] antigravity rejected %r — trying available model %r",
            step_name,
            selected,
            replacement,
        )
        selected = replacement
        result = launch(replacement)
        usage = _unwrap_agy_envelope(result)
        if _agy_rejected_model(result):
            continue
        if result.exit_code == 0 and _read_stderr_safe(result.stdout_path):
            with _agy_switch_lock:
                _agy_model_switches[cache_key] = replacement
                if on_switch is not None:
                    on_switch(rejected, replacement)
            logger.info(
                "[cyan]%s:[/cyan] using %r for later launches in this process",
                step_name,
                replacement,
            )
        return result, usage
    logger.error(
        "[cyan]%s:[/cyan] no verified free-tier replacement worked; "
        "run 'agy models' and update [llm].models in config.toml",
        step_name,
    )
    return result, usage


def _save_agy_model(data_dir: Path, rejected: str, replacement: str) -> None:
    """Remember a verified replacement across runs without failing a successful task."""
    path = config_path(data_dir)
    try:
        changed = save_antigravity_model_replacement(
            path,
            Settings.defaults(data_dir),
            rejected,
            replacement,
        )
    except (OSError, ValueError) as error:
        logger.warning(
            "Antigravity model %r worked, but could not be saved to %s: %s. "
            "A later run may need to select it again.",
            replacement,
            path,
            error,
        )
        return
    if changed:
        logger.info("Saved Antigravity model %r to %s for future runs", replacement, path)


def _agy_rejected_model(result) -> bool:
    return result.exit_code != 0 and bool(
        _AGY_MODEL_REJECTED.search(_read_stderr_safe(result.stderr_path)),
    )


def _agy_model_request(flags: str) -> tuple[str, str, list[str]]:
    """Separate model/effort from other flags, preserving an explicit thinking level."""
    args = iter(shlex.split(flags))
    options: dict[str, str] = {}
    other: list[str] = []
    for arg in args:
        key, sep, value = arg.partition("=")
        if key in ("--model", "--effort"):
            options[key] = value if sep else next(args, "")
        else:
            other.append(arg)
    model = options.get("--model", "")
    base, _, suffix = model.rpartition("-")
    if suffix not in _EFFORT_LEVELS:
        base, suffix = model, "low"
    effort = options.get("--effort", suffix)
    return base, effort, other


def _agy_fallback_models(flags: str, command_template: str) -> list[str]:
    """Use live free-account entitlements, with the CLI's selected family first."""
    command = shlex.split(command_template)
    catalog = discover_models(command[0]) if command else None
    if catalog is None:
        return []
    if catalog.tier_id != "free-tier":
        logger.error(
            "Automatic Antigravity fallback requires verified free-tier access; got tier %r",
            catalog.tier_id,
        )
        return []
    base, effort, other = _agy_model_request(flags)
    selected_base, _, _ = _agy_model_request(f"--model {catalog.current_model_id}")
    # Entitlements establish eligibility, not names, generation numbers, or API prices.
    # First repair the configured family, then follow the CLI's current selection.
    preferred = (f"{base}-{effort}", f"{selected_base}-{effort}")
    ordered = dict.fromkeys((*preferred, *catalog.model_ids))
    candidates = [
        shlex.join(["--model", model_id, *other])
        for model_id in ordered
        if model_id in catalog.model_ids
        and model_id.startswith("gemini-")
        and model_id.endswith(f"-{effort}")
    ]
    if not candidates:
        logger.error(
            "No free-tier Gemini with effort %r is available. CLI lists: %s",
            effort,
            ", ".join(catalog.model_ids) or "(no models returned)",
        )
    return candidates


_USAGE_FILENAME = "meta/usage.json"


def _save_usage(
    task_dir: Path,
    *,
    elapsed: float,
    tokens: int | None,
    breakdown: dict[str, int] | None = None,
) -> None:
    """Persist CLI agent usage metrics for later aggregation."""
    usage = {
        **(breakdown or {}),
        "elapsed_seconds": round(elapsed, 1),
        "tokens_used": tokens,
        "total_tokens": tokens,
        "backend": "cli",
    }
    path = task_dir / _USAGE_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(usage), "utf-8")


def read_agent_usage(task_dir: Path) -> tuple[float, int]:
    """Read usage from a task workdir. Returns ``(elapsed, total_tokens)``.

    Compatible with both CLI usage.json (``tokens_used``) and API usage.json
    (``total_tokens``).
    """
    path = task_dir / _USAGE_FILENAME
    try:
        data = json.loads(path.read_text("utf-8"))
        elapsed = float(data.get("elapsed_seconds", 0))
        tokens = int(data.get("total_tokens") or data.get("tokens_used") or 0)
        return elapsed, tokens
    except (OSError, json.JSONDecodeError, ValueError):
        return 0.0, 0


# ---------------------------------------------------------------------------
# CLI agent subprocess
# ---------------------------------------------------------------------------


def _run_agent_cli(  # noqa: PLR0913
    *,
    manifest: TaskManifest,
    timeout_seconds: int,
    command_template: str,
    model: str,
    extra_env: dict[str, str] | None = None,
    api_key_vars: list[str] | None = None,
    use_api_key: bool = False,
    log_label: str = "",
    stop_event: threading.Event | None = None,
):
    """Render command and run the agent process in an isolated temp dir."""
    task_input = read_task_input(manifest.task_input_path)
    stdout_path = manifest.output_stdout_path
    stderr_path = manifest.output_stderr_path
    stdout_path.parent.mkdir(parents=True, exist_ok=True)
    stderr_path.parent.mkdir(parents=True, exist_ok=True)

    prompt_file = Path(manifest.workdir) / "input" / "task_prompt.txt"
    prompt_file.parent.mkdir(parents=True, exist_ok=True)
    prompt_file.write_text(task_input.prompt, "utf-8")

    run_args, command_head = build_run_args(
        command_template,
        model=model,
        prompt_file=prompt_file,
    )

    if command_head == "codex":
        run_args = _inject_skip_git_flag(run_args)
    elif command_head == "agy":
        run_args = _inject_agy_log_file(run_args, stderr_path)

    cmd_line = run_args if isinstance(run_args, str) else shlex.join(run_args)
    meta_dir = Path(manifest.workdir) / "meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "agent_command.txt").write_text(cmd_line, "utf-8")

    env = os.environ.copy()
    env["NEWS_RECAP_REPAIR_MODE"] = "0"
    env["NEWS_RECAP_LLM_AGENT"] = ""
    env["NEWS_RECAP_LLM_MODEL"] = model
    if not use_api_key and api_key_vars:
        for _key in api_key_vars:
            env.pop(_key, None)
    if extra_env:
        env.update(extra_env)
    if command_head == "agy" and not use_api_key:
        for key in ANTIGRAVITY_API_KEY_VARS:
            env.pop(key, None)
    env.pop(TYPESAFE_API_KEY_VAR, None)

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            dest = tmp / "input"
            dest.mkdir()
            (dest / "task_prompt.txt").write_text(task_input.prompt, "utf-8")

            return run_subprocess(
                run_args=run_args,
                env=env,
                cwd=tmp,
                timeout_seconds=timeout_seconds,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                log_label=log_label,
                monitor_stderr=command_head != "agy",
                stop_event=stop_event,
            )
    except FileNotFoundError as error:
        raise SubprocessError(
            f"Agent command not found: {command_head}",
            transient=False,
        ) from error
    except OSError as error:
        raise SubprocessError(
            f"Agent failed to start: {error}",
            transient=True,
        ) from error


def _inject_agy_log_file(run_args: str | list[str], log_path: Path) -> str | list[str]:
    """Redirect agy's internal log to our stderr file so quota/auth errors are captured."""
    flag = "--log-file"
    if isinstance(run_args, list):
        if flag not in run_args:
            run_args = [run_args[0], flag, log_path.as_posix(), *run_args[1:]]
        return run_args
    if flag not in run_args:
        head, _, tail = run_args.partition(" ")
        run_args = f"{head} {flag} {shlex.quote(log_path.as_posix())} {tail}"
    return run_args


def _inject_skip_git_flag(run_args: str | list[str]) -> str | list[str]:
    """Insert ``--skip-git-repo-check`` after ``codex exec``."""
    flag = "--skip-git-repo-check"
    if isinstance(run_args, list):
        if flag not in run_args:
            try:
                idx = run_args.index("exec") + 1
            except ValueError:
                idx = 1
            run_args = [*run_args[:idx], flag, *run_args[idx:]]
        return run_args
    if flag not in run_args:
        run_args = run_args.replace("codex exec", f"codex exec {flag}", 1)
    return run_args
