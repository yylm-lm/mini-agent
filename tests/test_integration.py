"""端到端集成测试：长对话触发压缩后，摘要、状态快照与追问仍能协同工作。"""

from __future__ import annotations

import unittest

from agent.context import ContextConfig
from tests.helpers import AgentTestCase, final, tool


class LongConversationIntegrationTest(AgentTestCase):
    def test_long_conversation_compresses_but_keeps_state_and_follow_up(self) -> None:
        script = [
            # Turn 1：计算
            tool("calculator", expression="1 + 1"),
            final("1 + 1 = 2。"),
            # Turn 2：记待办 1
            tool("todo", action="add", content="买牛奶"),
            final("已记下待办：买牛奶。"),
            # Turn 3：记待办 2
            tool("todo", action="add", content="写周报"),
            final("已记下待办：写周报。"),
            # Turn 4：再算一次
            tool("calculator", expression="10 * 10"),
            final("10 × 10 = 100。"),
            # Turn 5：追问待办（此时历史已被压缩，需要状态快照 + 摘要共同支撑）
            tool("todo", action="list"),
            final("你当前有两条待办：买牛奶、写周报。"),
        ]
        context_config = ContextConfig(
            max_history_chars=700,
            min_recent_messages=2,
            tool_result_max_chars=400,
            max_summary_chars=1000,
            max_pending_chars=3000,
        )
        self.make_runtime(script, context_config=context_config)
        session = self.store.create("alice")  # 默认标题，会被首轮自动命名

        r1 = self.runtime.run_turn(session, "帮我算一下 1 + 1")
        r2 = self.runtime.run_turn(session, "帮我记个待办：买牛奶")
        r3 = self.runtime.run_turn(session, "再记一个待办：写周报")
        r4 = self.runtime.run_turn(session, "10 * 10 等于多少？")
        r5 = self.runtime.run_turn(session, "我现在有哪些待办？")

        self.assertTrue(all(r.ok for r in (r1, r2, r3, r4, r5)))
        self.assertEqual([r1.answer, r4.answer, r5.answer], ["1 + 1 = 2。", "10 × 10 = 100。", "你当前有两条待办：买牛奶、写周报。"])
        self.assertEqual(session.title, "帮我算一下 1 + 1")

        # 历史确实被压缩过：有摘要、有推进的 summarized_until，且原始消息完整留档
        self.assertGreater(session.summarized_until, 0)
        self.assertIn("帮我算一下 1 + 1", session.summary)
        self.assertIn("calculator", session.summary)
        self.assertEqual(len(session.messages), 5 * 4)  # 每轮 user + assistant(tool) + tool + assistant(final)

        # 第 5 轮第一次调用 LLM 的上下文：
        # 1) system 里带历史摘要；2) system 里带实时状态快照；3) 最近未压缩的历史原样保留
        last_turn_messages = self.llm.calls[-2]
        system_prompt = last_turn_messages[0]["content"]
        self.assertIn("历史对话摘要", system_prompt)
        self.assertIn("帮我算一下 1 + 1", system_prompt)
        self.assertIn("1. [ ] 买牛奶", system_prompt)
        self.assertIn("2. [ ] 写周报", system_prompt)
        # 第 5 轮调用 todo list 的工具结果来自真实状态，而不是摘要里的猜测
        self.assertEqual(r5.tool_events[0].output, "当前待办事项：\n1. [ ] 买牛奶\n2. [ ] 写周报")

        # 重启后会话、摘要、状态、标题都能恢复
        reloaded = self.store.get("alice", session.id)
        self.assertEqual(reloaded.title, "帮我算一下 1 + 1")
        self.assertEqual(reloaded.summarized_until, session.summarized_until)
        self.assertEqual(len(reloaded.state["todos"]), 2)


if __name__ == "__main__":
    unittest.main()
