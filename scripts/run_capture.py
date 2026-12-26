"""One-command capture rehearsal for the Sentry Agent Tracing demo."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
CAPTURE_DIR = REPO_ROOT / "capture"
_DSN_RE = re.compile(r"https?://[^@\s\"'<>]+@[^\s\"'<>)\]},;]*(?:ingest|sentry\.io)[^\s\"'<>)\]},;]*", re.IGNORECASE)
_TOKEN_RE = re.compile(r"sntrys_[^\s\"'<>)\]},;]+")
_MANUAL_NOTE = "capture manually in the Sentry web UI (the script does not take screenshots)"
_SCREENSHOT_CHECKLIST = [
    ("SCREENSHOT 1", "`capture/01_baseline.txt` (terminal output)"),
    ("SCREENSHOT 2", f"Sentry Dashboards → AI Agents (Overview or Models/Tools) — {_MANUAL_NOTE}；对应 run: baseline / fixed"),
    ("SCREENSHOT 3", f"Sentry trace tree with error span `execute_tool lookup_rate` (from the baseline run) — {_MANUAL_NOTE}；对应 run: baseline"),
    ("SCREENSHOT 4", f"fixed run's Sentry trace (ONE `execute_tool get_weather` span, two `lookup_rate` spans error→ok; the 0.0 ms cache-hit call is local-only and emits no Sentry span) — {_MANUAL_NOTE}；对应 run: fixed"),
    ("SCREENSHOT 5", f"Sentry AI Spans view (full hierarchy) — {_MANUAL_NOTE}；对应 run: baseline / fixed"),
    ("SCREENSHOT 6", f"Sentry AI Agents → Tools table — {_MANUAL_NOTE}；对应 run: baseline / fixed"),
    ("SCREENSHOT 7", f"Sentry error span detail (`error.type` / `sentry.status.message`) — {_MANUAL_NOTE}；对应 run: baseline / fixed"),
    ("SCREENSHOT 8", f"Sentry Conversations view (grouped by `gen_ai.conversation.id`) — {_MANUAL_NOTE}；对应 run: baseline / fixed"),
]


def redact_secrets(text: str) -> str:
    """Mask accidental Sentry DSNs and auth tokens before saving or printing."""
    return _TOKEN_RE.sub("sntrys_***REDACTED***", _DSN_RE.sub("https://***REDACTED***@ingest.sentry.io/...", text))


def run_agent(extra_args: list[str], env: dict[str, str], merge_stderr: bool) -> tuple[int, str, str]:
    cmd = [sys.executable, "-m", "agent_demo.agent", *extra_args]
    kw: dict[str, Any] = {"cwd": REPO_ROOT, "env": env, "text": True}
    if merge_stderr:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw)
        return proc.returncode, redact_secrets(proc.stdout or ""), ""
    proc = subprocess.run(cmd, capture_output=True, **kw)
    return proc.returncode, redact_secrets(proc.stdout or ""), redact_secrets(proc.stderr or "")


def extract_metrics(raw_json: str) -> dict[str, Any]:
    data = json.loads(raw_json)
    s = data.get("summary", {})
    history = [sp.get("attrs", {}).get("gen_ai.usage.input_tokens") for sp in data.get("spans", []) if sp.get("op") == "gen_ai.chat"]
    return {
        "span_count": s.get("span_count"), "sum_duration_ms": s.get("sum_duration_ms"),
        "input_tokens": s.get("input_tokens"), "output_tokens": s.get("output_tokens"),
        "error_spans": s.get("error_spans", []), "history_input_tokens": history,
        "tool_errors": s.get("tool_errors", []), "sentry_live": bool(s.get("sentry_live", False)),
        "conversation_id": s.get("conversation_id", ""),
    }


def _section(label: str, m: dict[str, Any] | None) -> list[str]:
    if m is None:
        return [f"## {label}", "", "- (failed to parse JSON summary)", ""]
    rows = [
        ("conversation_id", m["conversation_id"]),
        ("sentry_live", "yes" if m["sentry_live"] else "no"),
        ("span_count", m["span_count"]),
        ("sum_duration_ms", m["sum_duration_ms"]),
        ("input_tokens / output_tokens", f"{m['input_tokens']} / {m['output_tokens']}"),
        ("error_spans", m["error_spans"]),
        ("history_input_tokens", m["history_input_tokens"]),
        ("tool_errors", m["tool_errors"]),
    ]
    return [f"## {label}", "", "| Metric | Value |", "| --- | --- |", *[f"| `{k}` | `{v}` |" for k, v in rows], ""]


def render_index(ts: str, mode: str, dsn_set: bool, baseline: dict[str, Any] | None, fixed: dict[str, Any] | None) -> str:
    live = bool((baseline and baseline["sentry_live"]) or (fixed and fixed["sentry_live"]))
    lines = [
        "# Capture Rehearsal Index", "",
        f"- **timestamp**: `{ts}`",
        f"- **mode**: `{mode}`",
        f"- **SENTRY_DSN set**: `{'yes' if dsn_set else 'no'}`",
        f"- **sentry_live**: `{'yes' if live else 'no'}`", "",
        *_section("Baseline (`01_baseline.txt` / `01_baseline.json`)", baseline),
        *_section("Fixed (`02_fixed.txt` / `02_fixed.json`)", fixed),
        "## DEV-Post Screenshot Checklist", "",
        *[f"- [ ] **{shot}** → {desc}" for shot, desc in _SCREENSHOT_CHECKLIST], "",
    ]
    return redact_secrets("\n".join(lines))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run baseline and --fixed demos and save redacted outputs to capture/.")
    ap.add_argument("--mode", choices=("auto", "offline", "live"), default="auto")
    args = ap.parse_args(argv)

    dsn_set = bool(os.environ.get("SENTRY_DSN", "").strip())
    print(f"SENTRY_DSN set: {'yes' if dsn_set else 'no'} (mode={args.mode})")
    child_env = os.environ.copy()
    if args.mode == "live" and not dsn_set:
        print("Error: --mode live requires SENTRY_DSN to be set in the environment.", file=sys.stderr)
        return 2
    if args.mode == "offline":
        child_env.pop("SENTRY_DSN", None)
        print("Offline mode forced; running demos without SENTRY_DSN (sentry_live=False).")
    elif not dsn_set:
        print("SENTRY_DSN is missing/empty; running demos in offline mode (sentry_live=False).")

    CAPTURE_DIR.mkdir(parents=True, exist_ok=True)
    jobs = [("01_baseline.txt", [], True), ("01_baseline.json", ["--json"], False),
            ("02_fixed.txt", ["--fixed"], True), ("02_fixed.json", ["--fixed", "--json"], False)]
    codes, outputs = {}, {}
    for filename, extra_args, merge_stderr in jobs:
        rc, out, err = run_agent(extra_args, child_env, merge_stderr)
        codes[filename], outputs[filename] = rc, out
        (CAPTURE_DIR / filename).write_text(out, encoding="utf-8")
        if err:
            print(f"[{filename} stderr]\n{err}", file=sys.stderr, end="" if err.endswith("\n") else "\n")

    parsed: dict[str, dict[str, Any] | None] = {}
    for key in ("01_baseline.json", "02_fixed.json"):
        try:
            parsed[key] = extract_metrics(outputs[key]) if codes[key] == 0 else None
        except json.JSONDecodeError:
            parsed[key] = None

    ts = datetime.now().astimezone().isoformat(timespec="seconds")
    bm, fm = parsed["01_baseline.json"], parsed["02_fixed.json"]
    (CAPTURE_DIR / "index.md").write_text(render_index(ts, args.mode, dsn_set, bm, fm), encoding="utf-8")
    live = bool((bm and bm["sentry_live"]) or (fm and fm["sentry_live"]))
    all_ok = all(rc == 0 for rc in codes.values())
    print(f"Saved outputs to {CAPTURE_DIR} | sentry_live: {'yes' if live else 'no'} | all_ok: {all_ok}")
    if bm:
        print(f"  baseline: spans={bm['span_count']} duration_ms={bm['sum_duration_ms']} tokens={bm['input_tokens']}/{bm['output_tokens']} errors={bm['error_spans']}")
    if fm:
        print(f"  fixed:    spans={fm['span_count']} duration_ms={fm['sum_duration_ms']} tokens={fm['input_tokens']}/{fm['output_tokens']} tool_errors={fm['tool_errors']}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
