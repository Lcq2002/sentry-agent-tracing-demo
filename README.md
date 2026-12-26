# Travel Weather Agent — Sentry Agent Tracing Demo

A tiny, deterministic tool-calling agent (**Travel Weather Agent**, model `mock-llm-1`) instrumented with **Sentry Agent Tracing** using manual `gen_ai.*` spans. It deliberately plants three common agent failure modes — a slow `1.2 s` tool called twice with no cache, a flaky tool returning HTTP `429` with no retry, and full conversation history re-sent on every turn — alongside a `--fixed` mode that resolves all three so you can compare the before/after traces side by side.

> This repo accompanies a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02).

## Repository Contents

Only the demo package, tests, and repo hygiene files belong in the public repository:

- `agent_demo/__init__.py` — package marker
- `agent_demo/agent.py` — `InstrumentedAgent`, `SENTRY_HOOKS`, offline `LocalRecorder`, and CLI
- `agent_demo/mock_llm.py` — deterministic `MockBackend` (`chat()` + `run_tool()`) with no Sentry dependency
- `tests/test_agent.py` — 9 `unittest` assertions covering both baseline and `--fixed` behavior
- `.gitignore` — standard Python ignore rules
- `LICENSE` — MIT

> **License:** MIT (see `LICENSE`).

## Quick Start

Requires **Python 3.9+** and the standard library only. No account, API key, or network access is needed by default.

```bash
python3 -m agent_demo.agent
python3 -m agent_demo.agent --fixed
python3 -m unittest discover -s tests -v
```

Without `SENTRY_DSN`, the agent runs offline and prints a local span summary with `sentry_live: false`.

## What's Deliberately Broken

| ID | Problem | Where it happens | Baseline trace symptom | `--fixed` behavior |
|---|---|---|---|---|
| **A** | Slow tool, called twice | `get_weather` sleeps `1.2 s` and is invoked twice (initial lookup + final step) | Two `execute_tool get_weather` spans at ~`1.2 s` each (~89% of total time) | In-memory cache keyed by `(tool, args)` makes the second call a `0.0 ms` cache hit (TTL/timeout left for production) |
| **B** | Upstream `429`, no retry | First `lookup_rate` call returns `RuntimeError('upstream 429: rate limited')` | Single `execute_tool lookup_rate` span with `status="error"` (`error.type="ToolError"`) | Retries once after a `50 ms` backoff; trace shows `error` followed by `ok`, and `tool_errors` ends empty |
| **C** | Wasted tokens from full history | Every `chat` call re-sends all prior messages and full JSON tool outputs | Per-chat input tokens climb `17 → 27 → 33 → 33` (`110` total) | Keeps the first user message + last 2 messages and compacts tool outputs to one line (`17 → 20 → 23 → 23`, `83` total) |

## Measured Numbers (Local Mock Backend)

| Metric | Baseline | `--fixed` |
|---|---|---|
| Local recorded spans | `7` (4 `chat` + 3 `execute_tool`) | `8` (4 `chat` + 4 `execute_tool`) |
| Sum of span durations | `~2.68 s` | `~1.52 s` |
| Input / output tokens | `110` / `50` | `83` / `50` |
| Per-chat input tokens | `17 → 27 → 33 → 33` | `17 → 20 → 23 → 23` |
| Second `get_weather` span | `~1.2 s` (re-executed) | `0.0 ms` (cache hit) |
| `lookup_rate` span(s) | `1` (`error`) | `2` (`error → ok`, retry succeeds) |

*Note:* The local CLI summary omits the outer `invoke_agent` root span; when Sentry is enabled, that root span wraps all child spans in the trace.

## Connecting to Sentry

Install the official Sentry Python SDK from PyPI (no other third-party dependencies are required), export your project DSN, and run the same commands:

```bash
pip install sentry-sdk
export SENTRY_DSN="https://examplePublicKey@o0.ingest.sentry.io/0"
python3 -m agent_demo.agent
python3 -m agent_demo.agent --fixed
```

Replace the placeholder DSN above (from Sentry's documentation) with your own project DSN from **Settings → Client Keys (DSN)**. Do **not** commit real DSNs to version control.

When `SENTRY_DSN` is present, `init_sentry()` configures:

```python
sentry_sdk.init(
    dsn=dsn,
    traces_sample_rate=1.0,
    data_collection={"gen_ai": {"inputs": True, "outputs": True}},
)
```

`traces_sample_rate=1.0` captures every trace for the demo, and `data_collection={"gen_ai": {"inputs": True, "outputs": True}}` records model/tool inputs and outputs on spans. Without `SENTRY_DSN` (or without `sentry-sdk` installed), `init_sentry()` returns `False` and the CLI prints `sentry_live: false` with the local span summary only.

### One-command capture

Run both baseline and `--fixed` demos and save redacted summaries plus a screenshot checklist under `capture/` (gitignored):

```bash
python3 scripts/run_capture.py
```

`SENTRY_DSN` is read only from the environment and is never printed or written to disk. Without `SENTRY_DSN`, the script still completes in offline mode (`sentry_live: no`). Pass `--mode offline` or `--mode live` to override auto-detection.

### Span Hierarchy & `gen_ai.*` Attributes

All instrumentation lives in `agent_demo/agent.py` (see `SENTRY_HOOKS` at the top and `# SENTRY:` comments):

| Span name | `op` | Key `gen_ai.*` attributes |
|---|---|---|
| `invoke_agent Travel Weather Agent` | `gen_ai.invoke_agent` | `sentry.op`, `gen_ai.operation.name`, `gen_ai.agent.name`, `gen_ai.conversation.id`, `gen_ai.input.messages`, `gen_ai.output.messages` |
| `chat mock-llm-1` | `gen_ai.chat` | `gen_ai.request.model`, `gen_ai.provider.name` (`"mock"`), `gen_ai.agent.name`, `gen_ai.conversation.id`, `gen_ai.input.messages`, `gen_ai.output.messages`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.usage.reasoning.output_tokens` (when non-zero), `gen_ai.response.finish_reasons` |
| `execute_tool <name>` | `gen_ai.execute_tool` | `gen_ai.agent.name`, `gen_ai.tool.name`, `gen_ai.tool.call.arguments`, `gen_ai.tool.call.result`, `gen_ai.conversation.id`; on failure: `status="error"`, `error.type`, `sentry.status.message` |

After running with a live DSN, inspect traces in Sentry under **Dashboards → AI Agents**, the trace **AI Spans** view, and **Conversations** (grouped by `gen_ai.conversation.id`).

## License

MIT — see [`LICENSE`](LICENSE).
