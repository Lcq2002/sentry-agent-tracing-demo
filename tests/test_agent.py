"""tests/test_agent.py — 本地断言，不需要 Sentry 账号。

运行（在 `Sentry预研/` 目录下）：
    python3 -m unittest discover -s tests -v
"""

import unittest

from agent_demo.agent import InstrumentedAgent, AGENT_NAME, MODEL_NAME, SENTRY_HOOKS
from agent_demo.mock_llm import MockBackend

QUESTION = "What's the weather in Paris right now? Also check the hydration rate."


class SentryDemoAgentTest(unittest.TestCase):
    def setUp(self):
        self.agent = InstrumentedAgent(MockBackend())
        self.result = self.agent.run(QUESTION)
        self.spans = self.result["recorder"].spans
        self.summary = self.result["recorder"].summary()

    def test_span_hierarchy(self):
        ops = [s.op for s in self.spans]
        self.assertEqual(ops[0], "gen_ai.chat")
        self.assertEqual(ops.count("gen_ai.chat"), 4)
        self.assertEqual(ops.count("gen_ai.execute_tool"), 3)
        # 埋的三个问题都在：慢工具 ×2、报错工具 ×1
        names = [(s.op, s.name) for s in self.spans]
        self.assertEqual(names.count(("gen_ai.execute_tool", "execute_tool get_weather")), 2)
        self.assertEqual(names.count(("gen_ai.execute_tool", "execute_tool lookup_rate")), 1)

    def test_error_span_is_marked(self):
        errors = [s for s in self.spans if s.status == "error"]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].name, "execute_tool lookup_rate")
        self.assertIn("429", self.result["tool_errors"][0])

    def test_slow_tool_is_slow(self):
        slow = [s for s in self.spans if s.name == "execute_tool get_weather"]
        self.assertTrue(all(s.duration_ms > 1000 for s in slow), [s.duration_ms for s in slow])

    def test_token_growth_wasted_tokens(self):
        hist = self.result["history_input_tokens"]
        self.assertGreaterEqual(len(hist), 3)
        # 单调不减：每轮把完整历史重发 → 输入 token 增长
        self.assertTrue(all(hist[i] <= hist[i + 1] for i in range(len(hist) - 1)), hist)

    def test_tokens_and_spans_in_summary(self):
        self.assertEqual(self.summary["span_count"], 7)
        self.assertEqual(self.summary["input_tokens"], 110)
        self.assertEqual(self.summary["output_tokens"], 50)

    def test_sentry_hook_list_covers_all_span_types(self):
        ops = {h["op"] for h in SENTRY_HOOKS if h["op"] != "-"}
        self.assertEqual(ops, {"gen_ai.invoke_agent", "gen_ai.chat", "gen_ai.execute_tool"})


if __name__ == "__main__":
    unittest.main()


class SentryDemoAgentFixedTest(unittest.TestCase):
    """--fixed 模式：缓存 + 重试 + 历史裁剪 应各自生效。"""

    @classmethod
    def setUpClass(cls):
        cls.agent = InstrumentedAgent(MockBackend(), fixed=True)
        cls.result = cls.agent.run(QUESTION)
        cls.spans = cls.result["recorder"].spans
        cls.summary = cls.result["recorder"].summary()

    def test_cache_turns_second_get_weather_into_zero_ms(self):
        gw = [s for s in self.spans if s.name == "execute_tool get_weather"]
        self.assertEqual(len(gw), 2)
        self.assertGreater(gw[0].duration_ms, 1000)
        self.assertLess(gw[1].duration_ms, 5)   # cache hit → ~0ms

    def test_retry_on_429_then_tool_errors_empty(self):
        lr = [s for s in self.spans if s.name == "execute_tool lookup_rate"]
        self.assertEqual(len(lr), 2)            # 第一次 error + 重试 ok
        self.assertEqual([s.status for s in lr], ["error", "ok"])
        self.assertEqual(self.result["tool_errors"], [])  # 重试成功后不再记 error

    def test_history_trim_lowers_input_tokens(self):
        # 修复 C：裁剪旧历史 + 工具结果压成一行 → input tokens 110 → 83
        self.assertEqual(self.result["history_input_tokens"], [17, 20, 23, 23])
        self.assertEqual(self.summary["input_tokens"], 83)
