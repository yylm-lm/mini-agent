"""端到端幂等性测试：同一 turn 内重复的写工具调用只生效一次。"""

from __future__ import annotations

import unittest

from tests.helpers import AgentTestCase, final, multi_tool, tool


class IdempotencyEndToEndTest(AgentTestCase):
    def test_duplicate_todo_add_in_same_turn_executes_once(self) -> None:
        self.make_runtime(
            [
                multi_tool(
                    ("todo", {"action": "add", "content": "买牛奶"}),
                    ("todo", {"action": "add", "content": "买牛奶"}),
                ),
                final("已记下待办：买牛奶"),
            ]
        )
        session = self.new_session()
        result = self.runtime.run_turn(session, "帮我记个待办：买牛奶")

        self.assertEqual(result.status, "completed")
        self.assertEqual(len(result.tool_events), 2)
        self.assertFalse(result.tool_events[0].deduped)
        self.assertTrue(result.tool_events[1].deduped)
        self.assertEqual(result.tool_events[0].output, result.tool_events[1].output)
        self.assertEqual(len(session.state["todos"]), 1)
        # trace 里能看到第二次调用命中幂等账本
        tool_results = self.tracer.events_of_type("tool_result")
        self.assertEqual([e.data["deduped"] for e in tool_results], [False, True])

    def test_same_add_in_new_turn_executes_again(self) -> None:
        self.make_runtime(
            [
                tool("todo", action="add", content="买牛奶"),
                final("已记下"),
                tool("todo", action="add", content="买牛奶"),
                final("又记了一条"),
            ]
        )
        session = self.new_session()
        self.runtime.run_turn(session, "记个待办：买牛奶")
        self.runtime.run_turn(session, "再记一遍：买牛奶")

        self.assertEqual(len(session.state["todos"]), 2)
        self.assertTrue(all(not e.data["deduped"] for e in self.tracer.events_of_type("tool_result")))

    def test_different_args_in_same_turn_both_execute(self) -> None:
        self.make_runtime(
            [
                multi_tool(
                    ("todo", {"action": "add", "content": "买牛奶"}),
                    ("todo", {"action": "add", "content": "买面包"}),
                ),
                final("两条都记好了"),
            ]
        )
        session = self.new_session()
        result = self.runtime.run_turn(session, "记两个待办：买牛奶、买面包")

        self.assertEqual(len(session.state["todos"]), 2)
        self.assertTrue(all(not e.deduped for e in result.tool_events))

    def test_idempotency_ledger_persisted_in_session_state(self) -> None:
        self.make_runtime([tool("todo", action="add", content="买牛奶"), final("ok")])
        session = self.new_session()
        self.runtime.run_turn(session, "记个待办：买牛奶")

        self.assertIn("_idempotency", session.state)
        self.assertEqual(len(session.state["_idempotency"]), 1)
        reloaded = self.store.get("alice", session.id)
        self.assertEqual(reloaded.state["_idempotency"], session.state["_idempotency"])


if __name__ == "__main__":
    unittest.main()
