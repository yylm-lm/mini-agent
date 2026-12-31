"""工具注册表测试：注册机制、Schema 校验、异常隔离、幂等账本。"""

from __future__ import annotations

import time
import unittest

from agent.errors import ToolExecutionError
from agent.models import ToolResult
from agent.tools import (
    CalculatorTool,
    Tool,
    ToolContext,
    ToolRegistry,
    ToolSpec,
    build_default_registry,
    validate_schema,
)
from tests.helpers import SlowTool


class EchoTool(Tool):
    spec = ToolSpec(
        name="echo",
        description="回显输入文本",
        parameters={
            "type": "object",
            "properties": {"text": {"type": "string", "minLength": 1}},
            "required": ["text"],
            "additionalProperties": False,
        },
    )

    def execute(self, arguments, ctx):
        return arguments["text"]


class BoomTool(Tool):
    spec = ToolSpec(
        name="boom",
        description="总是抛异常",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
    )

    def execute(self, arguments, ctx):
        raise RuntimeError("内部爆炸了")


class BusinessErrorTool(Tool):
    spec = ToolSpec(
        name="biz_error",
        description="抛业务异常",
        parameters={"type": "object", "properties": {}},
    )

    def execute(self, arguments, ctx):
        raise ToolExecutionError("业务规则不允许")


class CounterTool(Tool):
    """非幂等写工具：每次真正执行都会让 state['count'] + 1。"""

    spec = ToolSpec(
        name="counter",
        description="计数器加一（非幂等）",
        parameters={
            "type": "object",
            "properties": {"step": {"type": "integer", "minimum": 1}},
            "required": ["step"],
        },
        idempotent=False,
    )

    def execute(self, arguments, ctx):
        ctx.state["count"] = ctx.state.get("count", 0) + 1
        return f"count={ctx.state['count']}"


def ctx(state: dict | None = None, ledger: dict | None = None) -> ToolContext:
    return ToolContext(
        session_id="sess_1",
        user_id="u",
        turn_id="turn_1",
        call_id="call_1",
        state=state if state is not None else {},
        ledger=ledger if ledger is not None else {},
    )


class RegistryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = ToolRegistry()
        self.registry.register(EchoTool())

    def test_default_registry_has_required_tools(self) -> None:
        registry = build_default_registry()
        names = registry.names()
        for required in ("calculator", "search", "weather", "todo", "read_docs"):
            self.assertIn(required, names)
        self.assertGreaterEqual(len(names), 3)
        for spec in registry.specs():
            self.assertEqual(set(spec), {"name", "description", "parameters"})
            self.assertTrue(spec["description"].strip())
            self.assertEqual(spec["parameters"]["type"], "object")

    def test_duplicate_registration_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.registry.register(EchoTool())

    def test_invalid_tool_name_rejected(self) -> None:
        class BadNameTool(EchoTool):
            spec = ToolSpec(name="Bad-Name", description="x", parameters={"type": "object", "properties": {}})

        with self.assertRaises(ValueError):
            self.registry.register(BadNameTool())

    def test_missing_description_rejected(self) -> None:
        class NoDescTool(EchoTool):
            spec = ToolSpec(name="nodesc", description="  ", parameters={"type": "object", "properties": {}})

        with self.assertRaises(ValueError):
            self.registry.register(NoDescTool())

    def test_unknown_tool_returns_error(self) -> None:
        result = self.registry.execute("nope", {}, ctx())
        self.assertFalse(result.ok)
        self.assertIn("未知工具", result.error or "")
        self.assertIn("echo", result.error or "")

    def test_arguments_must_be_dict(self) -> None:
        result = self.registry.execute("echo", ["x"], ctx())
        self.assertFalse(result.ok)
        self.assertIn("JSON 对象", result.error or "")

    def test_missing_required_argument(self) -> None:
        result = self.registry.execute("echo", {}, ctx())
        self.assertFalse(result.ok)
        self.assertIn("缺少必填参数 'text'", result.error or "")

    def test_wrong_type_argument(self) -> None:
        result = self.registry.execute("echo", {"text": 123}, ctx())
        self.assertFalse(result.ok)
        self.assertIn("必须是字符串", result.error or "")

    def test_additional_property_rejected(self) -> None:
        result = self.registry.execute("echo", {"text": "hi", "extra": 1}, ctx())
        self.assertFalse(result.ok)
        self.assertIn("不支持的参数 'extra'", result.error or "")

    def test_successful_execution(self) -> None:
        result = self.registry.execute("echo", {"text": "hello"}, ctx())
        self.assertTrue(result.ok)
        self.assertEqual(result.content, "hello")

    def test_enum_and_minimum_validation(self) -> None:
        registry = build_default_registry()
        bad_enum = registry.execute("todo", {"action": "delete"}, ctx())
        self.assertFalse(bad_enum.ok)
        self.assertIn("必须是", bad_enum.error or "")
        bad_index = registry.execute("todo", {"action": "complete", "index": 0}, ctx())
        self.assertFalse(bad_index.ok)
        self.assertIn("不能小于 1", bad_index.error or "")

    def test_tool_internal_exception_is_captured(self) -> None:
        self.registry.register(BoomTool())
        result = self.registry.execute("boom", {}, ctx())
        self.assertFalse(result.ok)
        self.assertIn("工具内部错误", result.error or "")
        self.assertIn("RuntimeError", result.error or "")

    def test_business_error_is_captured(self) -> None:
        self.registry.register(BusinessErrorTool())
        result = self.registry.execute("biz_error", {}, ctx())
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "业务规则不允许")
        self.assertTrue(result.to_text().startswith("ERROR:"))

    def test_non_idempotent_tool_dedupes_within_same_turn(self) -> None:
        self.registry.register(CounterTool())
        state: dict = {}
        ledger: dict = {}
        first = self.registry.execute("counter", {"step": 1}, ctx(state, ledger))
        second = self.registry.execute("counter", {"step": 1}, ctx(state, ledger))
        self.assertTrue(first.ok and second.ok)
        self.assertFalse(first.deduped)
        self.assertTrue(second.deduped)
        self.assertEqual(state["count"], 1)
        self.assertEqual(second.content, first.content)
        self.assertEqual(len(ledger), 1)
        self.assertNotIn("_idempotency", state)

    def test_non_idempotent_tool_runs_again_in_new_turn(self) -> None:
        self.registry.register(CounterTool())
        state: dict = {}
        self.registry.execute("counter", {"step": 1}, ctx(state, {}))
        other_turn = ToolContext(
            session_id="sess_1", user_id="u", turn_id="turn_2", call_id="call_2", state=state, ledger={}
        )
        result = self.registry.execute("counter", {"step": 1}, other_turn)
        self.assertFalse(result.deduped)
        self.assertEqual(state["count"], 2)

    def test_non_idempotent_tool_different_args_not_deduped(self) -> None:
        self.registry.register(CounterTool())
        state: dict = {}
        ledger: dict = {}
        self.registry.execute("counter", {"step": 1}, ctx(state, ledger))
        result = self.registry.execute("counter", {"step": 2}, ctx(state, ledger))
        self.assertFalse(result.deduped)
        self.assertEqual(state["count"], 2)

    def test_idempotent_tool_not_cached(self) -> None:
        state: dict = {}
        ledger: dict = {}
        first = self.registry.execute("echo", {"text": "hi"}, ctx(state, ledger))
        second = self.registry.execute("echo", {"text": "hi"}, ctx(state, ledger))
        self.assertFalse(first.deduped)
        self.assertFalse(second.deduped)
        self.assertEqual(ledger, {})
        self.assertNotIn("_idempotency", state)

    def test_enum_error_not_duplicated_when_type_mismatch(self) -> None:
        errors = validate_schema(123, {"type": "string", "enum": ["a", "b"]})
        self.assertEqual(errors, ["arguments 必须是字符串"])

    def test_tool_timeout_returns_structured_error(self) -> None:
        self.registry.register(SlowTool())
        started = time.perf_counter()
        result = self.registry.execute("slow", {}, ctx())
        elapsed = time.perf_counter() - started

        self.assertFalse(result.ok)
        self.assertTrue(result.timed_out)
        self.assertIn("超时", result.error or "")
        self.assertIn("slow", result.error or "")
        self.assertLess(elapsed, 0.4)  # 不会等满工具的 0.5s

    def test_tool_within_timeout_succeeds(self) -> None:
        result = self.registry.execute("echo", {"text": "ok"}, ctx())
        self.assertTrue(result.ok)
        self.assertFalse(result.timed_out)

    def test_validate_schema_nested_array(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "items": {"type": "array", "items": {"type": "integer"}, "minItems": 1, "maxItems": 2}
            },
            "required": ["items"],
        }
        self.assertEqual(validate_schema({"items": [1, 2]}, schema), [])
        errors = validate_schema({"items": ["a", "b", "c"]}, schema)
        self.assertTrue(any("必须是整数" in e for e in errors))
        self.assertTrue(any("不能超过 2" in e for e in errors))


if __name__ == "__main__":
    unittest.main()
