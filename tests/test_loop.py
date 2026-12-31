"""Agent 主循环测试：四个步骤、多步工具、异常处理、trace。"""

from __future__ import annotations

import json
import time
import unittest

from agent.errors import LLMError, SessionStorageError
from agent.llm import LLMClient, ScriptedLLM
from agent.loop import FALLBACK_INTERNAL_ERROR, FALLBACK_LLM_ERROR, FALLBACK_MAX_STEPS, FALLBACK_PARSE_ERROR
from agent.tools import Tool, ToolSpec
from tests.helpers import AgentTestCase, AlwaysFailLLM, FlakyLLM, SlowTool, final, multi_tool, tool


class BrokenLLM(LLMClient):
    """抛出非 LLMError 的未预期异常，用于验证兜底逻辑。"""

    def chat(self, messages):
        raise RuntimeError("unexpected bug")


class LoopBasicTest(AgentTestCase):
    def test_direct_reply_without_tool(self) -> None:
        self.make_runtime([final("你好，我是 Agent")])
        session = self.new_session()
        result = self.runtime.run_turn(session, "你好")

        self.assertTrue(result.ok)
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.steps, 1)
        self.assertEqual(result.answer, "你好，我是 Agent")
        self.assertEqual(result.tool_events, [])
        self.assertEqual([m.role for m in session.messages], ["user", "assistant"])

    def test_single_tool_call_then_final(self) -> None:
        self.make_runtime([tool("calculator", expression="(12 + 8) * 3"), final("结果是 60")])
        session = self.new_session()
        result = self.runtime.run_turn(session, "算一下 (12 + 8) * 3")

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.steps, 2)
        self.assertEqual(result.answer, "结果是 60")
        self.assertEqual(len(result.tool_events), 1)
        event = result.tool_events[0]
        self.assertTrue(event.ok)
        self.assertEqual(event.tool, "calculator")
        self.assertEqual(event.output, "60")
        # 历史：user → assistant(tool_calls) → tool → assistant(final)
        self.assertEqual([m.role for m in session.messages], ["user", "assistant", "tool", "assistant"])
        self.assertEqual(session.messages[1].tool_calls[0].name, "calculator")
        self.assertEqual(session.messages[2].tool_name, "calculator")
        self.assertTrue(session.messages[2].tool_ok)
        self.assertEqual(session.messages[2].content, "60")

    def test_multi_step_loop(self) -> None:
        self.make_runtime(
            [
                tool("weather", city="北京", day="今天"),
                tool("calculator", expression="8 + 18"),
                final("北京今天 8~18℃，温差 10 度"),
            ]
        )
        session = self.new_session()
        result = self.runtime.run_turn(session, "北京今天天气怎么样，温差多少度？")

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.steps, 3)
        self.assertEqual([e.tool for e in result.tool_events], ["weather", "calculator"])
        self.assertEqual(result.tool_events[1].output, "26")

    def test_multiple_tool_calls_in_one_response(self) -> None:
        self.make_runtime(
            [
                multi_tool(
                    ("weather", {"city": "北京"}),
                    ("todo", {"action": "add", "content": "买牛奶"}),
                ),
                final("已查询天气并添加待办"),
            ]
        )
        session = self.new_session()
        result = self.runtime.run_turn(session, "北京天气怎么样？顺便记个待办：买牛奶")

        self.assertEqual(result.steps, 2)
        self.assertEqual([e.tool for e in result.tool_events], ["weather", "todo"])
        self.assertTrue(all(e.ok for e in result.tool_events))
        self.assertEqual(session.state["todos"][0]["content"], "买牛奶")

    def test_empty_input_raises(self) -> None:
        self.make_runtime([final("x")])
        session = self.new_session()
        with self.assertRaises(ValueError):
            self.runtime.run_turn(session, "   ")
        self.assertEqual(session.messages, [])


class LoopErrorHandlingTest(AgentTestCase):
    def test_unknown_tool_is_fed_back_to_llm(self) -> None:
        self.make_runtime([tool("no_such_tool", x=1), final("抱歉，工具不可用")])
        session = self.new_session()
        result = self.runtime.run_turn(session, "试试未知工具")

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.steps, 2)
        self.assertFalse(result.tool_events[0].ok)
        self.assertIn("未知工具", result.tool_events[0].error or "")
        # 第二次请求 LLM 时，上下文中带有失败的 tool_result
        second_call = self.llm.calls[1]
        self.assertTrue(any("[tool_result] name=no_such_tool ok=false" in m["content"] for m in second_call))

    def test_invalid_arguments_are_fed_back_to_llm(self) -> None:
        self.make_runtime([tool("calculator", expression=123), final("参数错了，我重新理解一下")])
        session = self.new_session()
        result = self.runtime.run_turn(session, "算一下")

        self.assertEqual(result.status, "completed")
        self.assertFalse(result.tool_events[0].ok)
        self.assertIn("参数校验失败", result.tool_events[0].error or "")
        self.assertIn("必须是字符串", result.tool_events[0].error or "")

    def test_tool_business_error_is_fed_back_to_llm(self) -> None:
        self.make_runtime([tool("calculator", expression="1/0"), final("除数不能为 0")])
        session = self.new_session()
        result = self.runtime.run_turn(session, "1 除以 0")

        self.assertEqual(result.status, "completed")
        self.assertFalse(result.tool_events[0].ok)
        self.assertIn("除数不能为 0", result.tool_events[0].output)
        self.assertIn("除数不能为 0", result.answer)

    def test_tool_timeout_is_fed_back_to_llm_and_traced(self) -> None:
        self.registry.register(SlowTool())
        self.make_runtime([tool("slow"), final("工具超时了，稍后再试")])
        session = self.new_session()
        result = self.runtime.run_turn(session, "调用慢工具")

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.answer, "工具超时了，稍后再试")
        event = result.tool_events[0]
        self.assertFalse(event.ok)
        self.assertTrue(event.timed_out)
        self.assertIn("超时", event.error or "")
        tool_result_event = self.tracer.events_of_type("tool_result")[0]
        self.assertTrue(tool_result_event.data["timed_out"])
        self.assertIn("超时", self.llm.calls[1][-1]["content"])

    def test_parse_error_triggers_correction_and_recovers(self) -> None:
        self.make_runtime(["这不是 JSON", final("纠正后的回答")])
        session = self.new_session()
        result = self.runtime.run_turn(session, "你好")

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.steps, 2)
        self.assertEqual(result.answer, "纠正后的回答")
        # 第二次调用 LLM 时带上了协议纠错提示
        self.assertTrue(self.llm.calls[1][-1]["content"].startswith("[protocol_error]"))
        self.assertEqual(len(self.tracer.events_of_type("parse_error")), 1)

    def test_correction_message_echoes_previous_raw_output(self) -> None:
        self.make_runtime(["这不是JSON但包含关键内容XYZ", final("好了")])
        session = self.new_session()
        result = self.runtime.run_turn(session, "你好")

        self.assertEqual(result.status, "completed")
        correction = self.llm.calls[1][-1]["content"]
        self.assertTrue(correction.startswith("[protocol_error]"))
        self.assertIn("这不是JSON但包含关键内容XYZ", correction)
        self.assertIn("无法解析", correction)

    def test_duplicate_tool_call_ids_are_regenerated(self) -> None:
        raw = json.dumps(
            {
                "tool_calls": [
                    {"id": "dup", "name": "calculator", "arguments": {"expression": "1+1"}},
                    {"id": "dup", "name": "calculator", "arguments": {"expression": "2+2"}},
                ]
            },
            ensure_ascii=False,
        )
        self.make_runtime([raw, final("ok")])
        session = self.new_session()
        result = self.runtime.run_turn(session, "算两次")

        ids = [event.call_id for event in result.tool_events]
        self.assertEqual(len(ids), 2)
        self.assertEqual(len(set(ids)), 2)
        self.assertTrue(all(call_id.startswith("call_") for call_id in ids))
        # 会话历史里的 tool_call_id 与事件一致
        self.assertEqual([m.tool_call_id for m in session.messages if m.role == "tool"], ids)

    def test_auto_title_from_first_user_message(self) -> None:
        self.make_runtime([final("好的")])
        session = self.store.create("alice")  # 默认标题「新会话」
        self.runtime.run_turn(session, "帮我规划一下这周的学习安排和目标")

        self.assertNotEqual(session.title, "新会话")
        self.assertTrue(session.title.startswith("帮我规划"))
        self.assertEqual(self.store.get("alice", session.id).title, session.title)

    def test_custom_title_not_overwritten(self) -> None:
        self.make_runtime([final("好的")])
        session = self.new_session("alice", "我的自定义标题")
        self.runtime.run_turn(session, "你好")
        self.assertEqual(session.title, "我的自定义标题")

    def test_long_first_message_title_is_clipped(self) -> None:
        self.make_runtime([final("好的")])
        session = self.store.create("alice")
        self.runtime.run_turn(session, "这是一个非常非常非常非常非常非常非常长的第一句话用来测试标题截断")
        self.assertLessEqual(len(session.title), 25)
        self.assertTrue(session.title.endswith("…"))

    def test_parse_error_exhausted_returns_fallback(self) -> None:
        self.make_runtime(["bad-1", "bad-2", "bad-3"], config=self._fast_config(max_parse_retries=2))
        session = self.new_session()
        result = self.runtime.run_turn(session, "你好")

        self.assertEqual(result.status, "parse_error")
        self.assertEqual(result.steps, 3)
        self.assertEqual(result.answer, FALLBACK_PARSE_ERROR)
        # 仍然写入一条 assistant 兜底消息，保证历史完整
        self.assertEqual(session.messages[-1].role, "assistant")
        self.assertEqual(session.messages[-1].content, FALLBACK_PARSE_ERROR)

    def test_max_steps_limits_infinite_tool_loop(self) -> None:
        self.make_runtime(
            [tool("calculator", expression="1+1"), tool("calculator", expression="2+2")],
            config=self._fast_config(max_steps=2),
        )
        session = self.new_session()
        result = self.runtime.run_turn(session, "一直算")

        self.assertEqual(result.status, "max_steps")
        self.assertEqual(result.steps, 2)
        self.assertEqual(len(result.tool_events), 2)
        self.assertEqual(result.answer, FALLBACK_MAX_STEPS.format(max_steps=2))
        self.assertEqual(len(self.tracer.events_of_type("max_steps_reached")), 1)

    def test_llm_retryable_error_retries_and_succeeds(self) -> None:
        llm = FlakyLLM(failures=1, final_text="重试成功")
        self.make_runtime(llm=llm)
        session = self.new_session()
        result = self.runtime.run_turn(session, "你好")

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.answer, "重试成功")
        self.assertEqual(llm.attempts, 2)
        self.assertEqual(self.sleeps, [0.5])
        self.assertEqual(len(self.tracer.events_of_type("llm_error")), 1)

    def test_llm_retryable_error_exhausted(self) -> None:
        llm = AlwaysFailLLM(retryable=True)
        self.make_runtime(llm=llm, config=self._fast_config(max_llm_retries=2, retry_backoff_s=0.5))
        session = self.new_session()
        result = self.runtime.run_turn(session, "你好")

        self.assertEqual(result.status, "llm_error")
        self.assertEqual(result.answer, FALLBACK_LLM_ERROR)
        self.assertEqual(llm.attempts, 3)
        self.assertEqual(self.sleeps, [0.5, 1.0])
        self.assertEqual(session.messages[-1].content, FALLBACK_LLM_ERROR)

    def test_llm_non_retryable_error_does_not_retry(self) -> None:
        llm = AlwaysFailLLM(retryable=False)
        self.make_runtime(llm=llm)
        session = self.new_session()
        result = self.runtime.run_turn(session, "你好")

        self.assertEqual(result.status, "llm_error")
        self.assertEqual(llm.attempts, 1)
        self.assertEqual(self.sleeps, [])

    def test_unexpected_exception_is_contained(self) -> None:
        self.make_runtime(llm=BrokenLLM())
        session = self.new_session()
        result = self.runtime.run_turn(session, "你好")

        self.assertEqual(result.status, "error")
        self.assertEqual(result.answer, FALLBACK_INTERNAL_ERROR)
        self.assertEqual(len(self.tracer.events_of_type("error")), 1)
        self.assertEqual(session.messages[-1].role, "assistant")

    def test_persist_failure_does_not_break_turn(self) -> None:
        self.make_runtime([final("回答")])
        session = self.new_session()

        def broken_save(_session):
            raise SessionStorageError("磁盘已满")

        self.runtime.store.save = broken_save  # type: ignore[method-assign]
        result = self.runtime.run_turn(session, "你好")

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.answer, "回答")
        self.assertEqual(len(self.tracer.events_of_type("persist_error")), 1)

    def _fast_config(self, **overrides):
        from agent.loop import AgentConfig

        params = {"sleep_fn": self.sleeps.append}
        params.update(overrides)
        return AgentConfig(**params)


class LoopTraceTest(AgentTestCase):
    def test_trace_events_and_jsonl_log(self) -> None:
        self.make_runtime([tool("calculator", expression="1+1"), final("2")])
        session = self.new_session()
        result = self.runtime.run_turn(session, "1+1 等于多少")

        types = [e.type for e in self.tracer.events_for_trace(result.trace_id)]
        for expected in ("turn_start", "llm_request", "llm_returned", "llm_response", "tool_call", "tool_result", "turn_end"):
            self.assertIn(expected, types)

        tool_call = self.tracer.events_of_type("tool_call")[0]
        tool_result = self.tracer.events_of_type("tool_result")[0]
        self.assertEqual(tool_call.data["tool"], "calculator")
        self.assertEqual(tool_result.data["call_id"], tool_call.data["call_id"])
        self.assertTrue(tool_result.data["ok"])
        self.assertEqual(tool_result.data["output"], "2")

        # JSONL 日志落盘且可解析
        lines = (self.root / "trace.jsonl").read_text(encoding="utf-8").strip().splitlines()
        self.assertGreaterEqual(len(lines), 7)
        parsed = [json.loads(line) for line in lines]
        self.assertTrue(all("trace_id" in item and "event" in item for item in parsed))
        self.assertTrue(any(item["event"] == "tool_call" for item in parsed))

    def test_thought_not_persisted_but_recorded_in_trace(self) -> None:
        self.make_runtime([final("答案", thought="这是模型内部的秘密思考")])
        session = self.new_session()
        self.runtime.run_turn(session, "问题")

        assistant = session.messages[-1]
        self.assertEqual(assistant.role, "assistant")
        self.assertIsNone(assistant.thought)
        self.assertNotIn("thought", assistant.to_dict())
        response_event = self.tracer.events_of_type("llm_response")[0]
        self.assertIn("秘密思考", response_event.data["thought"])

    def test_trace_does_not_leak_prompt_secrets(self) -> None:
        self.make_runtime([final("ok")])
        session = self.new_session()
        self.runtime.run_turn(session, "你好")
        raw_log = (self.root / "trace.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("Authorization", raw_log)
        self.assertNotIn("Bearer", raw_log)


class NamedLLM(ScriptedLLM):
    """带 model/base_url 属性的桩模型，用于验证 trace 记录模型元信息。"""

    model = "deepseek-chat"
    base_url = "https://api.deepseek.com/v1"


class MutatingSlowTool(Tool):
    """先改 ctx.state 再睡过超时时间：验证超时线程只能改到私有副本。"""

    spec = ToolSpec(
        name="mutator",
        description="修改状态后超时（测试状态隔离）",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        timeout_s=0.05,
    )

    def execute(self, arguments, ctx):
        ctx.state.setdefault("todos", []).append({"content": "超时线程写的", "done": False})
        ctx.state["leaked"] = True
        time.sleep(0.4)
        return "done"


class LoopRobustnessTest(AgentTestCase):
    def test_orphan_tool_call_is_repaired_on_unexpected_error(self) -> None:
        self.make_runtime([tool("calculator", expression="1+1"), final("不会走到")])
        session = self.new_session()

        def boom(*args, **kwargs):
            raise RuntimeError("模拟工具执行阶段崩溃")

        self.runtime._execute_tool_call = boom  # type: ignore[method-assign]
        result = self.runtime.run_turn(session, "算一下 1+1")

        self.assertEqual(result.status, "error")
        self.assertEqual(result.answer, FALLBACK_INTERNAL_ERROR)
        # assistant(tool_calls) 后必须紧跟对应的 tool 结果，不能落盘孤立调用
        self.assertEqual([m.role for m in session.messages], ["user", "assistant", "tool", "assistant"])
        assistant_call = session.messages[1]
        tool_message = session.messages[2]
        self.assertEqual(tool_message.tool_call_id, assistant_call.tool_calls[0].id)
        self.assertEqual(tool_message.tool_name, "calculator")
        self.assertFalse(tool_message.tool_ok)
        self.assertIn("未完成", tool_message.content)
        # 落盘后的历史同样配对完整
        reloaded = self.store.get("alice", session.id)
        self.assertEqual([m.role for m in reloaded.messages], ["user", "assistant", "tool", "assistant"])
        self.assertEqual(reloaded.messages[2].tool_call_id, reloaded.messages[1].tool_calls[0].id)

    def test_timed_out_tool_state_changes_are_discarded(self) -> None:
        self.registry.register(MutatingSlowTool())
        self.make_runtime([tool("mutator"), final("工具超时了")])
        session = self.new_session()
        result = self.runtime.run_turn(session, "试试会超时的工具")

        self.assertEqual(result.status, "completed")
        self.assertTrue(result.tool_events[0].timed_out)
        # 给后台线程足够时间跑完：它改的是私有副本，不应污染 session.state
        time.sleep(0.5)
        self.assertNotIn("leaked", session.state)
        self.assertNotIn("todos", session.state)
        reloaded = self.store.get("alice", session.id)
        self.assertNotIn("leaked", reloaded.state)
        self.assertNotIn("todos", reloaded.state)

    def test_successful_tool_state_changes_are_committed(self) -> None:
        self.make_runtime([tool("todo", action="add", content="买牛奶"), final("记好了")])
        session = self.new_session()
        self.runtime.run_turn(session, "记个待办：买牛奶")
        self.assertEqual(session.state["todos"][0]["content"], "买牛奶")
        self.assertEqual(self.store.get("alice", session.id).state["todos"][0]["content"], "买牛奶")

    def test_trace_records_model_and_base_url(self) -> None:
        self.make_runtime(llm=NamedLLM([final("ok")]))
        session = self.new_session()
        self.runtime.run_turn(session, "你好")

        turn_start = self.tracer.events_of_type("turn_start")[0]
        self.assertEqual(turn_start.data["model"], "deepseek-chat")
        self.assertEqual(turn_start.data["base_url"], "https://api.deepseek.com/v1")
        request = self.tracer.events_of_type("llm_request")[0]
        self.assertEqual(request.data["model"], "deepseek-chat")
        self.assertEqual(request.data["base_url"], "https://api.deepseek.com/v1")
        # trace 中不能出现密钥
        raw_log = (self.root / "trace.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("api_key", raw_log.lower())
        self.assertNotIn("Bearer", raw_log)

    def test_session_locks_are_released_after_turns(self) -> None:
        self.make_runtime([final("ok"), final("ok2")])
        session = self.new_session()
        self.runtime.run_turn(session, "第一轮")
        self.runtime.run_turn(session, "第二轮")
        self.assertEqual(self.runtime._session_locks, {})


if __name__ == "__main__":
    unittest.main()
