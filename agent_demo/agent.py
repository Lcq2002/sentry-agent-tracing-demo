"""
agent.py — 一个刻意埋了问题的本地 AI agent demo，用来演示 Sentry Agent Tracing 打点。

结构（和 Sentry "Manual Instrumentation" 文档里的层级一致）：

    ── invoke_agent Travel Weather Agent     (gen_ai.invoke_agent)
       ├── chat mock-llm-1                    (gen_ai.chat)          ← 第 1 次模型调用
       ├── execute_tool get_weather           (gen_ai.execute_tool)  ← 慢工具（问题 A）
       ├── chat mock-llm-1                    (gen_ai.chat)          ← 第 2 次模型调用
       ├── execute_tool lookup_rate           (gen_ai.execute_tool)  ← 不稳定（问题 B）
       └── chat mock-llm-1                    (gen_ai.chat)          ← 收尾
       └── execute_tool get_weather           (gen_ai.execute_tool)  ← 重复/缓存没生效（问题 C）

三个故意埋的问题（给帖子的 "What went wrong / How you fixed it" 用）：
  A. `get_weather` 没有超时 + 每次都重新调，单次 1.2 s，重复调用叠加延迟（agent 里没有缓存）。
  B. `lookup_rate` 上游 429，agent 起初没有重试，直接失败（traces 里能看到 error status）。
  C. 每轮都把完整历史重新发给模型 → input_tokens 线性增长（wasted tokens）。

打点位置全在本文件里（搜 `# SENTRY:`），并且在模块顶部 `SENTRY_HOOKS` 清单里
一行一条列出来，方便评审/读者一眼看到"哪里挂了 Sentry"。

用法：
    python -m agent_demo.agent                 # 打点 + 走 mock 后端，本地打一份 traces 摘要
    python -m agent_demo.agent --json           # 额外把本地 trace 摘要写成 JSON
    SENTRY_DSN=... python -m agent_demo.agent   # send spans to Sentry (needs a Sentry project DSN)
"""

from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .mock_llm import MockBackend, ChatResult, ToolResult

try:  # 有 sentry-sdk 就真的挂上；没装也能跑（本地摘要照样有）
    import sentry_sdk
except Exception:  # pragma: no cover
    sentry_sdk = None  # type: ignore

AGENT_NAME = "Travel Weather Agent"
MODEL_NAME = "mock-llm-1"

# ---------------------------------------------------------------------------
# SENTRY: 打点位置清单 —— 每个 span 的 name / op / 关键属性（对应文档要求）
# ---------------------------------------------------------------------------
SENTRY_HOOKS: List[Dict[str, str]] = [
    {
        "where": "instrumented_agent_run() 根 span",
        "span_name": f"invoke_agent {AGENT_NAME}",
        "op": "gen_ai.invoke_agent",
        "attrs": "sentry.op, gen_ai.operation.name=invoke_agent, gen_ai.agent.name, gen_ai.conversation.id",
    },
    {
        "where": "instrumented_chat_call() 每次模型调用",
        "span_name": f"chat {MODEL_NAME}",
        "op": "gen_ai.chat",
        "attrs": "gen_ai.request.model, gen_ai.provider.name, gen_ai.agent.name, gen_ai.usage.{input,output,reasoning}.tokens, gen_ai.input.messages / gen_ai.output.messages(JSON 字符串), gen_ai.response.finish_reasons",
    },
    {
        "where": "instrumented_tool_call() 每次工具执行",
        "span_name": "execute_tool {tool name}",
        "op": "gen_ai.execute_tool",
        "attrs": "gen_ai.tool.name, gen_ai.tool.call.arguments(JSON), gen_ai.tool.call.result(JSON)；出错时 span.status=error + error.type + sentry.status.message",
    },
    {
        "where": "init_sentry() 仅当有 SENTRY_DSN",
        "span_name": "-",
        "op": "-",
        "attrs": "traces_sample_rate=1.0, data_collection={'gen_ai': {'inputs': True, 'outputs': True}}",
    },
]

# ---------------------------------------------------------------------------
# 本地 trace 收集器（没有 sentry 时也能告诉你有几个 span、时长、token）
# ---------------------------------------------------------------------------
@dataclass
class LocalSpan:
    name: str
    op: str
    attrs: Dict[str, Any] = field(default_factory=dict)
    duration_ms: float = 0.0
    status: str = "ok"


class LocalRecorder:
    def __init__(self) -> None:
        self.spans: List[LocalSpan] = []

    def add(self, span: LocalSpan) -> None:
        self.spans.append(span)

    def summary(self) -> Dict[str, Any]:
        total_ms = sum(s.duration_ms for s in self.spans)
        tokens_in = sum(int(s.attrs.get("gen_ai.usage.input_tokens", 0)) for s in self.spans if s.op == "gen_ai.chat")
        tokens_out = sum(int(s.attrs.get("gen_ai.usage.output_tokens", 0)) for s in self.spans if s.op == "gen_ai.chat")
        errors = [s.name for s in self.spans if s.status == "error"]
        return {"span_count": len(self.spans), "sum_duration_ms": round(total_ms, 1),
                "input_tokens": tokens_in, "output_tokens": tokens_out, "error_spans": errors}

    def to_list(self) -> List[Dict[str, Any]]:
        return [{"name": s.name, "op": s.op, "duration_ms": round(s.duration_ms, 1), "status": s.status,
                 "attrs": {k: v for k, v in s.attrs.items() if not isinstance(v, (dict, list))}} for s in self.spans]


# ---------------------------------------------------------------------------
# Sentry 初始化（只有 SENTRY_DSN 存在时才真的发；否则只本机跑）
# ---------------------------------------------------------------------------
def init_sentry() -> bool:
    """返回 True 表示真的往 Sentry 发了。没有 DSN 就返回 False（本地 demo 模式）。"""
    if sentry_sdk is None:
        return False
    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if not dsn:
        return False
    sentry_sdk.init(
        dsn=dsn,
        traces_sample_rate=1.0,
        # 文档：AI 输入/输出默认捕获；这里显式打开（tracing demo 要看到 prompt/response）
        data_collection={"gen_ai": {"inputs": True, "outputs": True}},
    )
    return True


def _json_str(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


class InstrumentedAgent:
    """带 Sentry 打点的 agent。可注入任意 backend（现在只有 MockBackend）。"""

    def __init__(self, backend: MockBackend, conversation_id: Optional[str] = None, fixed: bool = False):
        self.backend = backend or MockBackend()
        self.conversation_id = conversation_id or f"conv_{uuid.uuid4().hex[:12]}"
        self.recorder = LocalRecorder()
        self.sentry_live = init_sentry()
        # fixed=True enables the three fixes:
        #   A. 同 (tool, args) 结果做内存缓存 + 工具超时
        #   B. 工具失败重试 1 次（短退避）
        #   C. chat 只保留最近 N 条消息（裁掉旧工具结果）
        self.fixed = fixed
        self._tool_cache: Dict[Any, ToolResult] = {}

    # ---- SENTRY: 根 span ----
    def _agent_span(self, input_text: str):
        attrs = {
            "sentry.op": "gen_ai.invoke_agent",
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": AGENT_NAME,
            "gen_ai.conversation.id": self.conversation_id,
            "gen_ai.input.messages": _json_str([{"role": "user", "parts": [{"type": "text", "content": input_text}]}]),
        }
        if sentry_sdk is not None and self.sentry_live:
            return sentry_sdk.start_span(name=f"invoke_agent {AGENT_NAME}", attributes=attrs)
        return _NoopSpan(f"invoke_agent {AGENT_NAME}", "gen_ai.invoke_agent", attrs)

    # ---- SENTRY: chat span ----
    def instrumented_chat_call(self, messages: List[Dict[str, str]], tools: Optional[List[Dict[str, Any]]] = None) -> ChatResult:
        if self.fixed and len(messages) > 3:
            # 修复 C：只保留首条用户消息 + 最近 2 条（裁掉旧工具结果），减少重复历史 token
            messages = [messages[0]] + messages[-2:]
        attrs = {
            "sentry.op": "gen_ai.chat",
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": MODEL_NAME,
            "gen_ai.provider.name": "mock",
            "gen_ai.agent.name": AGENT_NAME,
            "gen_ai.conversation.id": self.conversation_id,
            "gen_ai.input.messages": _json_str(messages),
        }
        if sentry_sdk is not None and self.sentry_live:
            cm = sentry_sdk.start_span(name=f"chat {MODEL_NAME}", attributes=attrs)
        else:
            cm = _NoopSpan(f"chat {MODEL_NAME}", "gen_ai.chat", attrs)
        t0 = time.perf_counter()
        with cm as span:
            res = self.backend.chat(MODEL_NAME, messages, tools=tools)
            span.set_attribute("gen_ai.usage.input_tokens", res.input_tokens)
            span.set_attribute("gen_ai.usage.output_tokens", res.output_tokens)
            if res.reasoning_tokens:
                span.set_attribute("gen_ai.usage.reasoning.output_tokens", res.reasoning_tokens)
            span.set_attribute("gen_ai.response.finish_reasons", _json_str([res.finish_reason]))
            span.set_attribute("gen_ai.output.messages", _json_str(
                [{"role": "assistant", "parts": [{"type": "text", "content": res.text}]}]
            ))
            _ = span
        ms = (time.perf_counter() - t0) * 1000
        attrs2 = dict(attrs)
        attrs2.update({"gen_ai.usage.input_tokens": res.input_tokens, "gen_ai.usage.output_tokens": res.output_tokens})
        self.recorder.add(LocalSpan(f"chat {MODEL_NAME}", "gen_ai.chat", attrs2, ms, "ok"))
        return res

    # ---- SENTRY: tool span ----
    def instrumented_tool_call(self, name: str, arguments: Dict[str, Any]) -> ToolResult:
        if self.fixed:
            key = (name, tuple(sorted(arguments.items())))
            if key in self._tool_cache:
                cached = self._tool_cache[key]
                # 记一个 0ms 的 span，并标 cache hit（这就是「第二次 1.2s → 0ms」）
                self.recorder.add(LocalSpan(f"execute_tool {name}", "gen_ai.execute_tool",
                                            {"gen_ai.tool.name": name, "tool.cache_hit": True}, 0.0,
                                            "ok" if cached.ok else "error"))
                return cached
            res = self._tool_call_once(name, arguments)
            if not res.ok:
                # 修复 B：失败重试 1 次，短退避
                time.sleep(0.05)
                res = self._tool_call_once(name, arguments)
            self._tool_cache[key] = res
            return res
        return self._tool_call_once(name, arguments)

    def _tool_call_once(self, name: str, arguments: Dict[str, Any]) -> ToolResult:
        attrs = {
            "sentry.op": "gen_ai.execute_tool",
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.agent.name": AGENT_NAME,
            "gen_ai.tool.name": name,
            "gen_ai.tool.call.arguments": _json_str(arguments),
            "gen_ai.conversation.id": self.conversation_id,
        }
        if sentry_sdk is not None and self.sentry_live:
            cm = sentry_sdk.start_span(name=f"execute_tool {name}", attributes=attrs)
        else:
            cm = _NoopSpan(f"execute_tool {name}", "gen_ai.execute_tool", attrs)
        t0 = time.perf_counter()
        res: Optional[ToolResult] = None
        with cm as span:
            try:
                res = self.backend.run_tool(name, arguments)
                span.set_attribute("gen_ai.tool.call.result", _json_str(res.output))
                if not res.ok:
                    span.status = "error"
                    span.set_attribute("error.type", "ToolError")
                    span.set_attribute("sentry.status.message", res.error or "tool failed")
            except Exception as exc:  # backend 抛异常也会进 Sentry error
                span.status = "error"
                span.set_attribute("error.type", type(exc).__name__)
                span.set_attribute("sentry.status.message", repr(exc))
                raise
        ms = (time.perf_counter() - t0) * 1000
        ok = bool(res and res.ok)
        self.recorder.add(LocalSpan(f"execute_tool {name}", "gen_ai.execute_tool", attrs, ms, "ok" if ok else "error"))
        return res if res is not None else ToolResult(name, False, None)

    # ---- 完整一轮 agent run ----
    def run(self, question: str) -> Dict[str, Any]:
        messages: List[Dict[str, str]] = [{"role": "user", "content": question}]
        final_text = ""
        history_tokens: List[int] = []
        error_types: List[str] = []

        with self._agent_span(question) as root:
            # 第 1 次 chat → 可能要求调工具
            r1 = self.instrumented_chat_call(messages)
            history_tokens.append(r1.input_tokens)
            final_text = r1.text

            # 工具循环：模型要工具就调，调完把结果回合给模型；最多 4 步防死循环
            turn = r1
            for _ in range(4):
                if not turn.tool_calls:
                    break
                tc = turn.tool_calls[0]
                # 故意问题 B：不重试，直接一次。上游 429 就失败。
                tr = self.instrumented_tool_call(tc["name"], tc["arguments"])
                if not tr.ok:
                    error_types.append(tr.error or "tool error")
                    messages.append({"role": "tool", "content": _json_str({"error": "rate limited"})})
                elif self.fixed:
                    # 修复 C：工具结果压成一行摘要（而不是整段 JSON 回灌历史）
                    out = tr.output or {}
                    if tc["name"] == "get_weather":
                        summary = f"{out.get('city','?')} {out.get('temp_c','?')}C {out.get('humidity','?')}%"
                    elif tc["name"] == "lookup_rate":
                        summary = f"rate {out.get('rate','?')}"
                    else:
                        summary = "ok"
                    messages.append({"role": "tool", "content": summary})
                else:
                    messages.append({"role": "tool", "content": _json_str(tr.output)})

                turn = self.instrumented_chat_call(messages)
                history_tokens.append(turn.input_tokens)
                final_text = turn.text

            # 故意问题 A：收尾时又调一次 get_weather（没有缓存，重复 1.2s）
            self.instrumented_tool_call("get_weather", {"city": "Paris"})

            # 收尾 chat：看最终 token 数
            r3 = self.instrumented_chat_call(messages)
            history_tokens.append(r3.input_tokens)
            final_text = r3.text

            if sentry_sdk is not None and self.sentry_live:
                root.set_attribute("gen_ai.output.messages", _json_str(
                    [{"role": "assistant", "parts": [{"type": "text", "content": final_text}]}]
                ))

        return {"conversation_id": self.conversation_id, "final_text": final_text,
                "history_input_tokens": history_tokens, "tool_errors": error_types,
                "recorder": self.recorder}


# ---------------------------------------------------------------------------
# 无 sentry 时的最小 context manager（有 set_attribute / status / __enter__ / __exit__）
# ---------------------------------------------------------------------------
class _NoopSpan:
    def __init__(self, name: str, op: str, attrs: Dict[str, Any]):
        self.name, self.op, self.attrs, self.status = name, op, dict(attrs), "ok"

    def set_attribute(self, k: str, v: Any) -> None:
        self.attrs[k] = v

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
DEFAULT_QUESTION = "What's the weather in Paris right now? Also check the hydration rate."


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Sentry Agent Tracing local demo (mock backend)")
    ap.add_argument("--question", default=DEFAULT_QUESTION)
    ap.add_argument("--json", action="store_true", help="print machine-readable trace summary")
    ap.add_argument("--fixed", action="store_true", help="run with the three fixes (cache, retry, history trim) on")
    args = ap.parse_args(argv)

    agent = InstrumentedAgent(MockBackend(), fixed=args.fixed)
    result = agent.run(args.question)
    summary = result["recorder"].summary()
    summary["sentry_live"] = agent.sentry_live
    summary["conversation_id"] = result["conversation_id"]
    summary["tool_errors"] = result["tool_errors"]

    if args.json:
        print(json.dumps({"summary": summary, "spans": result["recorder"].to_list()}, ensure_ascii=False, indent=2))
    else:
        _mode = "已发 Sentry" if agent.sentry_live else "未发 Sentry（本地 demo）"
        print(f"=== Sentry Agent Tracing · {_mode}（mock 后端）" + (" · FIXED" if args.fixed else "") + " ===")
        print(f"agent: {AGENT_NAME} | model: {MODEL_NAME} | conversation: {result['conversation_id']}")
        print(f"sentry_live: {agent.sentry_live}  （设了 SENTRY_DSN 才会真发）\n")
        for s in result["recorder"].to_list():
            flag = "✗" if s["status"] == "error" else "✓"
            print(f"  {flag} {s['duration_ms']:>7.1f} ms  {s['op']:<20} {s['name']}")
        print(f"\n{json.dumps(summary, ensure_ascii=False)}")
        print(f"\nfinal_text: {result['final_text']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
