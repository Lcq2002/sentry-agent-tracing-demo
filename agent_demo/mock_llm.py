"""
mock_llm.py — 一个确定性的"假 LLM + 假工具"后端，用来在没有任何 API Key 的情况下
跑通整条 agent 链路。

为什么要有它：
- 参赛作品要"挑一个 AI agent，用 Sentry Agent Tracing 给它打点"。
- 这份 demo 不想依赖真实模型 API Key，也不下载任何模型。
- 所以先用一个**本地确定性模拟**（同样形状的 `chat()` 和 `tool()` 调用）把 agent 的
  生命周期、token 数、延迟、以及事先埋好的问题（见 agent.py）全部跑出来；
- 之后把 `backend="mock"` 换成 `backend="openai"` / `"anthropic"` 即可，
  agent 代码和 Sentry 打点一行不用改。

这个模块不 import sentry_sdk —— 打点全部在 agent.py 里，保证"打点位置"清楚可见。
"""

from __future__ import annotations

import hashlib
import random
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class ChatResult:
    text: str
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    model: str = "mock-llm-1"
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    latency_s: float = 0.0
    finish_reason: str = "stop"


@dataclass
class ToolResult:
    name: str
    ok: bool
    output: Any
    latency_s: float = 0.0
    error: Optional[str] = None


def _rng(seed_text: str) -> random.Random:
    """确定性 RNG：同一个 prompt 每次得到同样的 token 数和延迟（便于写测试/对比）。"""
    h = hashlib.sha256(seed_text.encode("utf-8")).hexdigest()
    return random.Random(int(h[:12], 16))


class MockBackend:
    """模拟 LLM + 工具。`slow_tool` 与 `flaky` 用来复现两个故意的性能/错误问题。"""

    def __init__(self, *, slow_tool: bool = True, flaky: bool = True):
        self.slow_tool = slow_tool
        self.flaky = flaky
        self._tool_calls = 0
        self._rate_calls = 0

    # ---- "模型调用" ----
    def chat(self, model: str, messages: List[Dict[str, str]], tools: Optional[List[Dict[str, Any]]] = None) -> ChatResult:
        seed = model + "|" + "|".join(str(m.get("content", ""))[:120] for m in messages)
        rng = _rng(seed)
        # 便宜但可重复的延迟：基础 40–90ms，输入越长越慢
        input_chars = sum(len(str(m.get("content", ""))) for m in messages)
        latency = rng.uniform(0.04, 0.09) + input_chars / 1_000_000.0
        time.sleep(min(latency, 0.2))

        last = messages[-1].get("content", "") if messages else ""
        user_text = " ".join(str(m.get("content", "")) for m in messages if m.get("role") == "user").lower()
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        n_tool_results = len(tool_msgs)
        saw_rate_result = any("rate" in str(m.get("content", "")) for m in tool_msgs)

        tool_calls: List[Dict[str, Any]] = []
        if n_tool_results == 0 and ("weather" in user_text or "天气" in user_text):
            text = "Let me check the weather first."
            tool_calls = [{"id": "call_weather_1", "name": "get_weather", "arguments": {"city": "Paris"}}]
        elif n_tool_results == 1 and ("hydration" in user_text or "rate" in user_text):
            text = "Now let me look up the hydration rate."
            tool_calls = [{"id": "call_rate_1", "name": "lookup_rate", "arguments": {"city": "Paris"}}]
        elif n_tool_results >= 2 and saw_rate_result:
            text = "Paris is 18°C and humid; the hydration rate lookup errored upstream."
        elif "weather" in user_text and n_tool_results >= 1:
            text = "It is 18°C and humid in Paris — bring a light jacket."
        else:
            text = f"(mock) {len(messages)} messages processed; answer ready."

        return ChatResult(
            text=text,
            tool_calls=tool_calls,
            model=model,
            input_tokens=max(12, input_chars // 4),
            output_tokens=max(6, len(text) // 4),
            reasoning_tokens=rng.randint(0, 24),
            latency_s=latency,
            finish_reason="tool_calls" if tool_calls else "stop",
        )

    # ---- "工具执行" ----
    def run_tool(self, name: str, arguments: Dict[str, Any]) -> ToolResult:
        self._tool_calls += 1
        seed = name + "|" + str(sorted(arguments.items()))
        rng = _rng(seed)

        if name == "get_weather":
            # 故意埋的问题 A：慢工具 —— 每次都睡 1.2 秒（真实世界里是没设超时的 HTTP 调用）。
            if self.slow_tool:
                time.sleep(1.2)
            else:
                time.sleep(0.05)
            return ToolResult(name, True, {"city": arguments.get("city", "?"), "temp_c": 18, "humidity": 78}, latency_s=1.2 if self.slow_tool else 0.05)

        if name == "lookup_rate":
            # 故意埋的问题 B：不稳定工具 —— 第 1 次调用就 429（模拟上游限流），重试后会好。
            self._rate_calls += 1
            if self.flaky and self._rate_calls == 1:
                time.sleep(0.02)
                return ToolResult(name, False, None, latency_s=0.02, error="RuntimeError('upstream 429: rate limited')")
            time.sleep(0.03)
            return ToolResult(name, True, {"rate": round(rng.uniform(0.5, 2.0), 3)}, latency_s=0.03)

        return ToolResult(name, False, None, latency_s=0.01, error=f"KeyError: unknown tool {name!r}")
