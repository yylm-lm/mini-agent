"""上下文构建与压缩测试。"""

from __future__ import annotations

import unittest

from agent.context import ContextConfig, ContextManager, LLMSummarizer, render_state
from agent.llm import ScriptedLLM
from agent.models import Message, ToolCall
from agent.session import Session
from agent.tools import build_default_registry
from tests.helpers import KB_DIR


def make_session() -> Session:
    return Session(id="sess_test", user_id="alice", title="上下文测试")


def append_turn(session: Session, user_text: str, answer_text: str) -> None:
    session.messages.append(Message(role="user", content=user_text))
    session.messages.append(Message(role="assistant", content=answer_text))


class ContextBuildTest(unittest.TestCase):
    def setUp(self) -> None:
        self.specs = build_default_registry(kb_dir=KB_DIR).specs()

    def test_system_prompt_contains_protocol_tools_and_state(self) -> None:
        session = make_session()
        session.state["todos"] = [{"content": "买牛奶", "done": False}, {"content": "写周报", "done": True}]
        messages = ContextManager().build(session, [], self.specs)

        self.assertEqual(messages[0]["role"], "system")
        system = messages[0]["content"]
        self.assertIn("tool_calls", system)
        self.assertIn("final_answer", system)
        for name in ("calculator", "search", "weather", "todo", "read_docs"):
            self.assertIn(f'"name": "{name}"', system)
        self.assertIn("1. [ ] 买牛奶", system)
        self.assertIn("2. [x] 写周报", system)
        # 提示词注入防护：明确告知模型工具结果是不可信数据
        self.assertIn("不可信的外部数据", system)

    def test_empty_state_rendered(self) -> None:
        messages = ContextManager().build(make_session(), [], self.specs)
        self.assertIn("待办事项：无", messages[0]["content"])

    def test_thought_only_kept_in_current_turn(self) -> None:
        session = make_session()
        # 历史里即使残留 thought 也不渲染
        session.messages.append(
            Message(
                role="assistant",
                content="",
                thought="历史思考",
                tool_calls=[ToolCall(name="calculator", arguments={"expression": "1+1"}, id="c0")],
            )
        )
        pending = [
            Message(role="user", content="再算一次"),
            Message(
                role="assistant",
                content="",
                thought="当前思考",
                tool_calls=[ToolCall(name="calculator", arguments={"expression": "2+2"}, id="c1")],
            ),
        ]
        messages = ContextManager().build(session, pending, self.specs)
        assistant_history = messages[1]["content"]
        assistant_pending = messages[3]["content"]
        self.assertNotIn("历史思考", assistant_history)
        self.assertIn("当前思考", assistant_pending)
        self.assertIn("calculator", assistant_pending)

    def test_tool_result_rendered_as_user_message_and_truncated(self) -> None:
        session = make_session()
        pending = [
            Message(role="user", content="查一下"),
            Message(role="tool", content="x" * 2000, tool_name="search", tool_call_id="c1", tool_ok=True),
        ]
        config = ContextConfig(tool_result_max_chars=100)
        messages = ContextManager(config).build(session, pending, self.specs)
        tool_message = messages[-1]
        self.assertEqual(tool_message["role"], "user")
        self.assertTrue(tool_message["content"].startswith("[tool_result] name=search ok=true"))
        self.assertIn("工具结果已截断", tool_message["content"])
        self.assertLess(len(tool_message["content"]), 300)

    def test_failed_tool_result_flag(self) -> None:
        session = make_session()
        pending = [Message(role="tool", content="ERROR: 除数不能为 0", tool_name="calculator", tool_ok=False)]
        messages = ContextManager().build(session, pending, self.specs)
        self.assertIn("[tool_result] name=calculator ok=false", messages[-1]["content"])

    def test_extra_messages_appended_at_end(self) -> None:
        extra = [{"role": "user", "content": "[protocol_error] 请重新输出"}]
        messages = ContextManager().build(make_session(), [], self.specs, extra=extra)
        self.assertEqual(messages[-1]["content"], "[protocol_error] 请重新输出")


class ContextCompressionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.specs = build_default_registry(kb_dir=KB_DIR).specs()

    def test_no_compression_when_under_budget(self) -> None:
        session = make_session()
        for i in range(3):
            append_turn(session, f"用户消息 {i}", f"助手回答 {i}")
        manager = ContextManager(ContextConfig(max_history_chars=10000))
        self.assertFalse(manager.maybe_compress(session))
        self.assertEqual(session.summarized_until, 0)
        self.assertEqual(session.summary, "")

    def test_compression_evicts_oldest_complete_turns(self) -> None:
        session = make_session()
        for i in range(12):
            append_turn(session, f"第{i}轮用户问题：" + "问" * 100, f"第{i}轮助手回答：" + "答" * 100)
        config = ContextConfig(max_history_chars=700, min_recent_messages=4, max_summary_chars=3000)
        manager = ContextManager(config)

        changed = manager.maybe_compress(session)
        self.assertTrue(changed)
        self.assertGreater(session.summarized_until, 0)
        # 压缩边界必须落在 user 消息上（完整轮次），不能拆散工具调用与结果
        self.assertEqual(session.messages[session.summarized_until].role, "user")
        self.assertGreaterEqual(len(session.messages) - session.summarized_until, config.min_recent_messages)
        # 被压缩的早期轮次进入摘要，不再出现在非 system 消息里
        self.assertIn("第0轮用户问题", session.summary)
        self.assertIn("第0轮助手回答", session.summary)
        self.assertIn("第9轮用户问题", session.summary)  # 第 10、11 轮因 min_recent_messages=4 保留原文
        self.assertNotIn("第11轮用户问题", session.summary)

        messages = manager.build(session, [], self.specs)
        system = messages[0]["content"]
        self.assertIn("历史对话摘要", system)
        self.assertIn("第0轮用户问题", system)
        non_system = "\n".join(m["content"] for m in messages[1:])
        self.assertNotIn("第0轮用户问题", non_system)
        self.assertNotIn("第9轮用户问题", non_system)
        self.assertIn("第10轮用户问题", non_system)
        self.assertIn("第11轮用户问题", non_system)  # 最近轮次原文保留

        # 原始历史完整保留，用于审计/回放
        self.assertEqual(len(session.messages), 24)

    def test_compression_never_splits_tool_pairs(self) -> None:
        session = make_session()
        for i in range(6):
            session.messages.append(Message(role="user", content=f"第{i}轮：" + "问" * 80))
            session.messages.append(
                Message(
                    role="assistant",
                    content="",
                    tool_calls=[ToolCall(name="search", arguments={"query": f"q{i}"}, id=f"c{i}")],
                )
            )
            session.messages.append(
                Message(role="tool", content="结果" * 100, tool_name="search", tool_call_id=f"c{i}", tool_ok=True)
            )
            session.messages.append(Message(role="assistant", content=f"第{i}轮最终回答：" + "答" * 80))

        manager = ContextManager(ContextConfig(max_history_chars=600, min_recent_messages=4, max_summary_chars=3000))
        self.assertTrue(manager.maybe_compress(session))
        remaining = session.messages[session.summarized_until :]
        self.assertEqual(remaining[0].role, "user")
        # 剩余消息中，每条 tool 消息前面都应有对应的 assistant tool_calls，不能出现孤立的工具结果
        pending_call_ids: set[str] = set()
        for message in remaining:
            if message.role == "assistant" and message.tool_calls:
                pending_call_ids = {c.id for c in message.tool_calls}
            elif message.role == "tool":
                self.assertIn(message.tool_call_id, pending_call_ids)
        # 摘要中保留了调用过的工具名
        self.assertIn("search", session.summary)

    def test_summary_is_capped(self) -> None:
        session = make_session()
        for i in range(30):
            append_turn(session, f"问题{i}：" + "问" * 100, f"回答{i}：" + "答" * 100)
        config = ContextConfig(max_history_chars=400, min_recent_messages=2, max_summary_chars=200)
        manager = ContextManager(config)
        self.assertTrue(manager.maybe_compress(session))
        self.assertLessEqual(len(session.summary), config.max_summary_chars)
        self.assertTrue(session.summary.startswith("…（更早的摘要已省略）"))

    def test_compression_skipped_when_only_one_turn(self) -> None:
        session = make_session()
        session.messages.append(Message(role="user", content="很长的问题" * 500))
        session.messages.append(Message(role="assistant", content="很长的回答" * 500))
        manager = ContextManager(ContextConfig(max_history_chars=100, min_recent_messages=2))
        self.assertFalse(manager.maybe_compress(session))
        self.assertEqual(session.summarized_until, 0)

    def test_pending_budget_compresses_older_tool_results(self) -> None:
        session = make_session()
        config = ContextConfig(tool_result_max_chars=800, max_pending_chars=1200, pending_old_tool_max_chars=100)
        pending = [Message(role="user", content="多步查询")]
        for i in range(4):
            pending.append(
                Message(
                    role="assistant",
                    content="",
                    tool_calls=[ToolCall(name="search", arguments={"query": f"q{i}"}, id=f"c{i}")],
                )
            )
            pending.append(
                Message(
                    role="tool",
                    content=f"结果{i}-" + "x" * 600,
                    tool_name="search",
                    tool_call_id=f"c{i}",
                    tool_ok=True,
                )
            )
        messages = ContextManager(config).build(session, pending, self.specs)
        tool_messages = [m["content"] for m in messages if m["content"].startswith("[tool_result]")]
        self.assertEqual(len(tool_messages), 4)
        self.assertIn("较早的工具结果已压缩", tool_messages[0])
        self.assertIn("较早的工具结果已压缩", tool_messages[2])
        # 最新一条工具结果始终完整保留
        self.assertNotIn("已压缩", tool_messages[-1])
        self.assertIn("x" * 600, tool_messages[-1])

    def test_pending_under_budget_not_compressed(self) -> None:
        session = make_session()
        config = ContextConfig(tool_result_max_chars=800, max_pending_chars=10000)
        pending = [
            Message(role="user", content="查询"),
            Message(role="tool", content="结果" * 300, tool_name="search", tool_call_id="c1", tool_ok=True),
        ]
        messages = ContextManager(config).build(session, pending, self.specs)
        self.assertNotIn("较早的工具结果已压缩", messages[-1]["content"])

    def test_summary_placed_in_system_prompt_before_history(self) -> None:
        session = make_session()
        session.summary = "之前聊过用户叫小明。"
        session.summarized_until = 0
        messages = ContextManager(ContextConfig(max_history_chars=100000)).build(
            session, [Message(role="user", content="我叫什么？")], self.specs
        )
        self.assertIn("之前聊过用户叫小明。", messages[0]["content"])
        self.assertEqual(messages[1], {"role": "user", "content": "我叫什么？"})


class SummarizerHookTest(unittest.TestCase):
    def _make_long_session(self) -> Session:
        session = make_session()
        for i in range(12):
            append_turn(session, f"第{i}轮用户问题：" + "问" * 100, f"第{i}轮助手回答：" + "答" * 100)
        return session

    def _config(self) -> ContextConfig:
        return ContextConfig(max_history_chars=700, min_recent_messages=4, max_summary_chars=3000)

    def test_custom_summarizer_is_used(self) -> None:
        calls: list[tuple[int, str]] = []

        def summarizer(messages, old_summary):
            calls.append((len(messages), old_summary))
            return "- 自定义摘要：用户进行了多轮问答"

        session = self._make_long_session()
        manager = ContextManager(self._config(), summarizer=summarizer)
        self.assertTrue(manager.maybe_compress(session))
        self.assertIn("自定义摘要", session.summary)
        self.assertEqual(calls[0][1], "")  # 第一次压缩时旧摘要为空

    def test_summarizer_exception_falls_back_to_extractive(self) -> None:
        def broken(messages, old_summary):
            raise RuntimeError("摘要服务挂了")

        session = self._make_long_session()
        manager = ContextManager(self._config(), summarizer=broken)
        self.assertTrue(manager.maybe_compress(session))
        self.assertIn("第0轮用户问题", session.summary)
        self.assertIn("第0轮助手回答", session.summary)

    def test_empty_summarizer_output_falls_back(self) -> None:
        session = self._make_long_session()
        manager = ContextManager(self._config(), summarizer=lambda messages, old: "   ")
        self.assertTrue(manager.maybe_compress(session))
        self.assertIn("第0轮用户问题", session.summary)

    def test_llm_summarizer_builds_prompt_and_uses_llm_output(self) -> None:
        llm = ScriptedLLM(["  - 用户询问了第0到第9轮问题  "])
        session = self._make_long_session()
        manager = ContextManager(self._config(), summarizer=LLMSummarizer(llm))
        self.assertTrue(manager.maybe_compress(session))

        self.assertIn("用户询问了第0到第9轮问题", session.summary)
        system_message, user_message = llm.calls[0]
        self.assertEqual(system_message["role"], "system")
        self.assertIn("摘要", system_message["content"])
        self.assertIn("第0轮用户问题", user_message["content"])
        self.assertIn("已有摘要", user_message["content"])
        self.assertIn("只针对「新增对话」", user_message["content"])

    def test_llm_summarizer_failure_falls_back(self) -> None:
        llm = ScriptedLLM([])  # 脚本耗尽 → LLMError
        session = self._make_long_session()
        manager = ContextManager(self._config(), summarizer=LLMSummarizer(llm))
        self.assertTrue(manager.maybe_compress(session))
        self.assertIn("第0轮用户问题", session.summary)

    def test_llm_summarizer_passes_old_summary_as_context(self) -> None:
        llm = ScriptedLLM(["- 增量摘要"])
        summarizer = LLMSummarizer(llm)
        result = summarizer([Message(role="user", content="新问题")], "旧摘要内容")
        self.assertEqual(result, "- 增量摘要")
        self.assertIn("旧摘要内容", llm.calls[0][1]["content"])
        self.assertIn("新问题", llm.calls[0][1]["content"])


class RenderStateTest(unittest.TestCase):
    def test_known_todos_and_unknown_keys_are_rendered(self) -> None:
        text = render_state(
            {
                "todos": [{"content": "买牛奶", "done": False}],
                "prefs": {"lang": "zh", "tone": "brief"},
                "_internal": "不应出现",
            }
        )
        self.assertIn("1. [ ] 买牛奶", text)
        self.assertIn("prefs:", text)
        self.assertIn('"lang": "zh"', text)
        self.assertNotIn("_internal", text)

    def test_empty_state_and_only_unknown_keys(self) -> None:
        self.assertIn("待办事项：无", render_state({}))
        text = render_state({"counter": 3})
        self.assertIn("待办事项：无", text)
        self.assertIn("counter: 3", text)


if __name__ == "__main__":
    unittest.main()
