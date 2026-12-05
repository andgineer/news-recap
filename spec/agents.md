# LLM Agent Backends

Reference for all external CLI agent backends — available models, the manifest contract that governs how agents receive work, workdir layout, command templates, and configuration.

## Available Models

Verified from current provider documentation and local CLI model discovery on 2026-08-30;
the Antigravity list (`agy models`, CLI 1.5.24) on 2026-12-05.

### Gemini

| Model | Type | Notes |
|-------|------|-------|
| `gemini-4-hydrogen-low` / `-medium` / `-high` / `-xhigh` | current Gemini in Antigravity | Effort is part of the listed model ID; the pipeline uses Low |
| `gemini-3.8-flash-low` / `-medium` / `-high` | previous Flash | No longer listed by the local Antigravity account |
| `gemini-3.7-flash` | previous Flash | No longer listed by Antigravity |
| `gemini-3.5-flash-lite` | current Flash-Lite | Cheapest current API/Gemini CLI profile |
| `gemini-3.1-pro-preview` | current Pro | Experimental quality comparison only |

The local Antigravity account currently lists only Gemini 4 Hydrogen variants. Production
pipeline routing uses `gemini-4-hydrogen-low` for every task to limit reasoning effort.
Higher effort levels belong in explicit experiments, not in the default pipeline.

### Codex

| Model | Role | API input/output per MTok | Notes |
|-------|------|---------------------------|-------|
| `gpt-5.6-luna` | high-volume | $0.20 / $1.20 | Classification and constrained layout cleanup |
| `gpt-5.6-terra` | balanced | $2.00 / $12.00 | Enrichment, deduplication, and digest generation |
| `gpt-5.6-sol` | flagship | $4.00 / $20.00 | Global section merge and watchdog quality profile |

All pipeline defaults preserve `model_reasoning_effort=low`; model tier, rather than uniformly
higher reasoning effort, supplies the required quality difference between stages.

### Claude

| Model | Type | API input/output per MTok | Notes |
|-------|------|---------------------------|-------|
| `claude-haiku-4-5-20251001` / `haiku` | fast | $1.00 / $5.00 | Default for cost-sensitive pipeline stages |
| `claude-sonnet-5` | balanced | $2.00 / $10.00 | Global section merge |
| `claude-opus-5` | quality | $5.00 / $25.00 | Watchdog and explicit quality experiments only |

## Manifest-Native Contract

All agents receive the same enriched prompt built by `cli_backend.py`:

1. Base prompt (task-specific).
2. Path to `task_manifest.json`.
3. Step-by-step instructions: read manifest → read articles index → write JSON result to `output_result_path`.
4. Output JSON schema (`blocks` + `source_ids` + `metadata`).
5. Constraint: source_ids must reference articles from the index.

Agents discover all file paths from the manifest — no article IDs or file contents are passed on the command line.

## Workdir Structure

```
.news_recap_workdir/<task_id>/
├── meta/
│   └── task_manifest.json      # paths to all input/output files
├── input/
│   ├── task_input.json         # task metadata (type, prompt, params)
│   ├── task_prompt.txt         # raw prompt text
│   └── articles_index.json     # [{source_id, title, url, source, published_at}]
└── output/
    ├── agent_result.json       # agent's JSON output (contract)
    ├── agent_stdout.log        # captured stdout
    └── agent_stderr.log        # captured stderr
```

## Command Templates

Defaults live in `config.py`. All templates use the `{model}` and `{prompt_file}` placeholders, expanded via `shlex.split`.

Prompts are delivered as a file (`{prompt_file}`) that the agent reads, never on stdin: `claude -p`
returns empty output once piped stdin exceeds a few KB (our prompts reach 60 KB), `agy -p` has
silently dropped stdout under a subprocess, and `codex exec -` hangs on EOF with a non-TTY pipe.
Results are captured from stdout.

`claude` is never run with `--bare`: it limits authentication to `ANTHROPIC_API_KEY`, so the
subscription login would not be used.

### Codex

```
codex exec --sandbox workspace-write -c sandbox_workspace_write.network_access=true \
  {model} "Read your task from {prompt_file} and execute it."
```

- `workspace-write` lets codex read/write in the project dir.
- Network access is required so codex can call the OpenAI API.
- Codex needs a git repo in the working directory; the worker runs from the project root.

Token usage: codex prints `tokens used\n10,520` to stderr. Total tokens only — no input/output breakdown.

### Claude

```
claude -p {model} --permission-mode dontAsk \
  --allowed-tools "Read,WebFetch,Bash(curl:*),Bash(cat:*),Bash(shasum:*),Bash(pwd:*),Bash(ls:*)" \
  -- "Read your task from {prompt_file} and execute it."
```

- `-p` enables pipe/non-interactive mode (required for subprocess).
- `--permission-mode dontAsk` never stops for a confirmation prompt; tools outside
  `--allowed-tools` are refused instead of asked about.

Token usage: Claude CLI does not print token counts in text mode. Usage data is not captured.

Known issue: Claude CLI can hang inside restricted sandbox environments (e.g., Cursor sandbox). Works fine from a normal terminal session.

### Antigravity

```
agy {model} --dangerously-skip-permissions --output-format json --settings '{"useG1Credits":false}' -p "Read your task from {prompt_file} and execute it."
```

- `-p` must come last: agy takes the token right after `-p` as the prompt.
- agy's internal log is redirected to the task's stderr log, so quota and auth errors land where error detection looks.
- `--output-format json` wraps the answer in an envelope with `response`, `error` and `usage`. The pipeline unwraps it: `response` becomes the captured stdout the parsers read, and `error` is appended to the stderr log.
- The default command disables AI-credit overages. Subscription launches strip `ANTIGRAVITY_API_KEY`, `GEMINI_API_KEY`, and `GOOGLE_API_KEY`; `--use-api-key` remains an explicit opt-in to API authentication.

Token usage: the envelope's input, output, thinking, cache-read and total tokens are saved per task. Measured 2026-10-05 with `gemini-3.7-flash --effort low`: a "Reply OK" launch used 12,921 input tokens, which is the per-launch agent overhead, and a 20-headline classify launch used 25,117 input and 2,245 output tokens. On 2026-10-16 the same "Reply OK" launch on `gemini-3.8-flash-low` used 11,887 input tokens.

Model recovery follows live account entitlements, not a static family preference. Google's
[selection guide](https://aistudio.google.com/docs/choosing-a-model) recommends matching the
workload and tuning thinking level; API prices do not establish free Antigravity eligibility.
The CLI's [ACP metadata](https://antigravity.google/docs/changelog/) exposes the account tier,
available model IDs, and current selection. Its [settings reference](https://antigravity.google/docs/settings/)
documents that a retired saved selection falls back to the CLI default.

On a model-selection error:

1. Start a temporary `agy acp` process using the existing login and no API keys. Send only
   `initialize` and `session/new`, with no client tool capabilities or MCP servers. No inference
   prompt is sent. Discovery is time-limited and the process is terminated afterward.
2. Require `_meta.antigravity.tier.id == "free-tier"`. A paid/unknown tier or missing metadata
   is insufficient evidence that a candidate is free; stop automatic recovery.
3. Intersect candidates with `models.availableModels`. Preserve the configured effort, defaulting
   to Low when absent. Prefer a valid variant of the configured family, then the CLI's current
   family, then other advertised Gemini variants in provider order. Pin the exact listed ID.
   No model family names, API price guesses, or version-number rankings enter this decision.
4. Try at most three distinct replacements, advancing only on another model-selection rejection.
   Stop on quota/auth/network errors. Cache only a successful replacement, scoped to command
   template and configured flags. Evict it if it is subsequently rejected.
5. After a successful replacement, atomically update the matching Antigravity task entries in
   `config.toml`, including tasks inheriting the rejected release default. Re-read the file before
   saving; preserve comments, unrelated settings, other effort levels, and newer user choices.
   Never persist an untried or failed candidate. If saving fails, log a warning and keep the
   successful task result. A later run may then need to discover the replacement again.

Thus Hydrogen can be replaced by an unfamiliar future free-tier family without a news-recap
release, provided the CLI still exposes its tier and model metadata. If that metadata contract
changes, recovery stops with an actionable error instead of guessing free eligibility.
Future commands read the saved replacement directly; discovery adds no recurring startup
cost unless that model is later rejected. Resumed pipelines refresh their routing from the
saved settings too. The normal run log records the switch and save; the digest list has no
additional model-selection notification.

## Configuration

The agent, the per-task model flags and the API-mode settings are user settings in
`<data_dir>/config.toml` (the `agent` key and the `[llm]` and `[api]` sections), with the
`[llm]` and `[api]` release defaults written there commented out. Agent API keys are secrets: they come only from
the environment and are stripped from agent subprocesses unless API mode needs them or
`--use-api-key` is given.

## Quick Test Run

```bash
# Enqueue a stories task with test articles
news-recap llm enqueue-test \
  --task-type stories \
  --prompt "Group articles into coherent stories with titles and summaries." \
  --source-id "article:<id1>" \
  --source-id "article:<id2>" \
  --agent gemini \
  --model-profile fast \
  --timeout-seconds 120

# Run the worker
news-recap llm worker --max-tasks 1

# Check result
news-recap llm inspect --task-id <task_id>
news-recap llm usage --task-id <task_id>
```
