"""内置工具测试：search / weather / todo / read_docs。"""

from __future__ import annotations

import unittest

from agent.tools import ToolContext, build_default_registry
from tests.helpers import KB_DIR


def ctx(state: dict | None = None) -> ToolContext:
    return ToolContext(
        session_id="sess_1", user_id="alice", turn_id="turn_1", call_id="call_1", state=state if state is not None else {}
    )


class BuiltinToolsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = build_default_registry(kb_dir=KB_DIR)

    # ---------- search ----------
    def test_search_finds_relevant_docs(self) -> None:
        result = self.registry.execute("search", {"query": "Redis 限流"}, ctx())
        self.assertTrue(result.ok)
        self.assertIn("Redis", result.content)
        self.assertIn("共找到", result.content)

    def test_search_no_result(self) -> None:
        result = self.registry.execute("search", {"query": "量子纠缠火箭发动机"}, ctx())
        self.assertTrue(result.ok)
        self.assertIn("未找到", result.content)

    def test_search_top_k_limits_results(self) -> None:
        result = self.registry.execute("search", {"query": "agent 工具 缓存 幂等 上下文", "top_k": 2}, ctx())
        self.assertTrue(result.ok)
        self.assertIn("展示前 2 条", result.content)

    def test_search_top_k_out_of_range(self) -> None:
        result = self.registry.execute("search", {"query": "redis", "top_k": 99}, ctx())
        self.assertFalse(result.ok)
        self.assertIn("不能大于 5", result.error or "")

    # ---------- weather ----------
    def test_weather_today_and_tomorrow(self) -> None:
        today = self.registry.execute("weather", {"city": "北京"}, ctx())
        self.assertTrue(today.ok)
        self.assertIn("北京今天天气：晴", today.content)
        tomorrow = self.registry.execute("weather", {"city": "北京", "day": "明天"}, ctx())
        self.assertIn("北京明天天气：多云", tomorrow.content)

    def test_weather_unknown_city(self) -> None:
        result = self.registry.execute("weather", {"city": "火星"}, ctx())
        self.assertTrue(result.ok)
        self.assertIn("暂未收录", result.content)

    def test_weather_invalid_day(self) -> None:
        result = self.registry.execute("weather", {"city": "北京", "day": "大后天"}, ctx())
        self.assertFalse(result.ok)
        self.assertIn("必须是", result.error or "")

    # ---------- todo ----------
    def test_todo_full_flow(self) -> None:
        state: dict = {}
        r1 = self.registry.execute("todo", {"action": "add", "content": "买牛奶"}, ctx(state))
        self.assertTrue(r1.ok)
        self.assertIn("#1", r1.content)
        self.registry.execute("todo", {"action": "add", "content": "写周报"}, ctx(state))

        listing = self.registry.execute("todo", {"action": "list"}, ctx(state))
        self.assertIn("1. [ ] 买牛奶", listing.content)
        self.assertIn("2. [ ] 写周报", listing.content)

        done = self.registry.execute("todo", {"action": "complete", "index": 1}, ctx(state))
        self.assertTrue(done.ok)
        self.assertIn("已完成待办 #1", done.content)
        listing2 = self.registry.execute("todo", {"action": "list"}, ctx(state))
        self.assertIn("1. [x] 买牛奶", listing2.content)

    def test_todo_empty_list(self) -> None:
        result = self.registry.execute("todo", {"action": "list"}, ctx())
        self.assertTrue(result.ok)
        self.assertIn("当前没有待办事项", result.content)

    def test_todo_add_requires_content(self) -> None:
        result = self.registry.execute("todo", {"action": "add"}, ctx())
        self.assertFalse(result.ok)
        self.assertIn("content", result.error or "")

    def test_todo_complete_invalid_index(self) -> None:
        state: dict = {}
        result = self.registry.execute("todo", {"action": "complete", "index": 1}, ctx(state))
        self.assertFalse(result.ok)
        self.assertIn("不存在", result.error or "")

    def test_todo_state_isolated_between_contexts(self) -> None:
        state_a: dict = {}
        state_b: dict = {}
        self.registry.execute("todo", {"action": "add", "content": "A 的待办"}, ctx(state_a))
        result_b = self.registry.execute("todo", {"action": "list"}, ctx(state_b))
        self.assertIn("当前没有待办事项", result_b.content)

    # ---------- read_docs ----------
    def test_read_docs_success(self) -> None:
        result = self.registry.execute("read_docs", {"name": "agent_loop"}, ctx())
        self.assertTrue(result.ok)
        self.assertIn("Agent 基本循环笔记", result.content)

    def test_read_docs_truncates(self) -> None:
        result = self.registry.execute("read_docs", {"name": "agent_loop.md", "max_chars": 100}, ctx())
        self.assertTrue(result.ok)
        self.assertIn("已截断", result.content)

    def test_read_docs_blocks_path_traversal(self) -> None:
        for name in ["../README", "../../etc/passwd", "..\\..\\secret"]:
            with self.subTest(name=name):
                result = self.registry.execute("read_docs", {"name": name}, ctx())
                self.assertFalse(result.ok)

    def test_read_docs_not_found_lists_available(self) -> None:
        result = self.registry.execute("read_docs", {"name": "no_such_doc"}, ctx())
        self.assertFalse(result.ok)
        self.assertIn("可用文档", result.error or "")
        self.assertIn("agent_loop", result.error or "")


if __name__ == "__main__":
    unittest.main()
