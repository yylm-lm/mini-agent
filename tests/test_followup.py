"""追问与会话隔离测试：纯对话追问、带工具的追问、多窗口 session、重启恢复。"""

from __future__ import annotations

import unittest

from agent import AgentRuntime, ContextManager, ScriptedLLM, SessionStore, Tracer
from tests.helpers import AgentTestCase, KB_DIR, final, tool


class FollowUpTest(AgentTestCase):
    def test_pure_chat_follow_up_sees_previous_turn(self) -> None:
        self.make_runtime([final("你好，小明！"), final("你叫小明。")])
        session = self.new_session()

        r1 = self.runtime.run_turn(session, "我叫小明")
        r2 = self.runtime.run_turn(session, "我叫什么名字？")

        self.assertEqual(r1.answer, "你好，小明！")
        self.assertEqual(r2.answer, "你叫小明。")
        # 第二轮调用 LLM 时（纯对话每轮 1 次），上下文中包含第一轮的 user 与 assistant 消息
        second_turn_messages = self.llm.calls[1]
        contents = [(m["role"], m["content"]) for m in second_turn_messages]
        self.assertIn(("user", "我叫小明"), contents)
        self.assertIn(("assistant", "你好，小明！"), contents)
        self.assertIn(("user", "我叫什么名字？"), contents)

    def test_tool_follow_up_sees_previous_tool_result(self) -> None:
        self.make_runtime(
            [
                tool("weather", city="北京", day="今天"),
                final("北京今天晴，8~18℃。"),
                tool("weather", city="北京", day="明天"),
                final("北京明天多云，6~16℃。"),
            ]
        )
        session = self.new_session()

        self.runtime.run_turn(session, "北京今天天气怎么样？")
        r2 = self.runtime.run_turn(session, "那明天呢？")

        self.assertEqual(r2.answer, "北京明天多云，6~16℃。")
        self.assertEqual(r2.tool_events[0].arguments, {"city": "北京", "day": "明天"})
        # 第二轮第一次调用 LLM 时，上一轮的工具调用与工具结果仍在上下文中
        turn2_messages = self.llm.calls[2]
        joined = "\n".join(m["content"] for m in turn2_messages)
        self.assertIn("北京今天天气：晴", joined)
        self.assertIn('"name": "weather"', joined)
        self.assertIn("[tool_result] name=weather ok=true", joined)
        # 思考过程不进入后续轮次上下文
        self.assertNotIn("需要调用工具来完成", joined)

    def test_state_snapshot_injected_every_turn(self) -> None:
        self.make_runtime([tool("todo", action="add", content="买牛奶"), final("记好了"), final("你有一条待办")])
        session = self.new_session()
        self.runtime.run_turn(session, "帮我记个待办：买牛奶")
        self.runtime.run_turn(session, "我现在有哪些待办？")

        system_prompt = self.llm.calls[2][0]["content"]
        self.assertIn("1. [ ] 买牛奶", system_prompt)


class MultiWindowSessionTest(AgentTestCase):
    def test_two_windows_same_user_are_isolated(self) -> None:
        self.make_runtime(
            [
                # 窗口 1 第 1 轮：记待办
                tool("todo", action="add", content="买牛奶"),
                final("窗口 1 已记下：买牛奶"),
                # 窗口 2 第 1 轮：查看待办（应为空）
                tool("todo", action="list"),
                final("窗口 2 没有待办"),
                # 窗口 1 第 2 轮：查看待办（应有 1 条）
                tool("todo", action="list"),
                final("窗口 1 有 1 条待办：买牛奶"),
            ]
        )
        window1 = self.new_session("alice", "窗口 1")
        window2 = self.new_session("alice", "窗口 2")
        self.assertNotEqual(window1.id, window2.id)

        self.runtime.run_turn(window1, "记个待办：买牛奶")
        r2 = self.runtime.run_turn(window2, "我有哪些待办？")
        r3 = self.runtime.run_turn(window1, "我有哪些待办？")

        self.assertEqual(r2.answer, "窗口 2 没有待办")
        self.assertEqual(r3.answer, "窗口 1 有 1 条待办：买牛奶")
        # 窗口 2 的 todo list 工具结果为空
        self.assertIn("当前没有待办事项", self.llm.calls[3][-1]["content"])
        # 窗口 1 第二轮能查到自己的待办
        self.assertIn("1. [ ] 买牛奶", self.llm.calls[5][-1]["content"])
        # 两个窗口消息互不混入
        self.assertEqual([m.role for m in window1.messages], ["user", "assistant", "tool", "assistant", "user", "assistant", "tool", "assistant"])
        self.assertEqual([m.role for m in window2.messages], ["user", "assistant", "tool", "assistant"])
        self.assertNotIn("窗口 2 没有待办", [m.content for m in window1.messages])
        # 窗口 2 的上下文里没有窗口 1 的内容
        self.assertNotIn("买牛奶", self.llm.calls[2][0]["content"] + "\n".join(m["content"] for m in self.llm.calls[2][1:]))

    def test_resume_session_after_restart(self) -> None:
        self.make_runtime([tool("todo", action="add", content="写周报"), final("已记下待办：写周报")])
        session = self.new_session("alice", "可恢复会话")
        self.runtime.run_turn(session, "帮我记个待办：写周报")

        # 模拟进程重启：全新的 store / tracer / runtime
        fresh_store = SessionStore(self.root / "sessions")
        fresh_tracer = Tracer(log_path=self.root / "trace2.jsonl")
        llm = ScriptedLLM([tool("todo", action="list"), final("你有一条待办：写周报")])
        fresh_runtime = AgentRuntime(
            llm=llm,
            registry=self.registry,
            store=fresh_store,
            context=ContextManager(),
            tracer=fresh_tracer,
        )
        restored = fresh_store.get("alice", session.id)
        result = fresh_runtime.run_turn(restored, "我有哪些待办？")

        self.assertEqual(result.answer, "你有一条待办：写周报")
        self.assertIn("1. [ ] 写周报", result.tool_events[0].output)
        # 历史消息在重启后依然完整
        self.assertEqual(len(restored.messages), 8)
        # 新进程的系统提示里也能从 state 召回待办
        self.assertIn("1. [ ] 写周报", llm.calls[0][0]["content"])


if __name__ == "__main__":
    unittest.main()
