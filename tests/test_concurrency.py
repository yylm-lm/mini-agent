"""并发安全测试：同一会话串行、不同会话互不阻塞、存储线程安全。"""

from __future__ import annotations

import json
import threading
import time
import unittest

from agent.llm import LLMClient
from agent.models import Message
from tests.helpers import AgentTestCase, final


class SlowCountingLLM(LLMClient):
    """统计同时处于 chat() 中的请求数，用来验证同一会话的 turn 是否串行。"""

    def __init__(self) -> None:
        self.active = 0
        self.max_active = 0
        self._guard = threading.Lock()

    def chat(self, messages):
        with self._guard:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        time.sleep(0.05)
        with self._guard:
            self.active -= 1
        return json.dumps(final("ok"), ensure_ascii=False)


class GateLLM(LLMClient):
    """会话 A 的请求要等会话 B 先完成才返回；若运行时用了全局锁就会互相阻塞到超时。"""

    def __init__(self) -> None:
        self.gate = threading.Event()

    def chat(self, messages):
        content = messages[-1]["content"]
        if "会话A" in content:
            self.gate.wait(timeout=2.0)
        else:
            self.gate.set()
        return json.dumps(final("ok"), ensure_ascii=False)


class ConcurrencyTest(AgentTestCase):
    def test_same_session_turns_are_serialized(self) -> None:
        llm = SlowCountingLLM()
        runtime = self.make_runtime(llm=llm)
        session = self.new_session("alice")
        results = []

        threads = [
            threading.Thread(target=lambda: results.append(runtime.run_turn(session, "你好")))
            for _ in range(2)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)

        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(len(results), 2)
        self.assertTrue(all(result.ok for result in results))
        # 同一会话的两次 turn 不会同时进入 LLM，也不会交错写历史
        self.assertEqual(llm.max_active, 1)
        self.assertEqual(len(session.messages), 4)
        self.assertEqual([m.role for m in session.messages], ["user", "assistant", "user", "assistant"])

    def test_different_sessions_are_not_blocked_by_each_other(self) -> None:
        llm = GateLLM()
        runtime = self.make_runtime(llm=llm)
        session_a = self.new_session("alice", "A")
        session_b = self.new_session("alice", "B")
        results: dict[str, object] = {}
        durations: dict[str, float] = {}

        def run(key: str, session, text: str) -> None:
            started = time.perf_counter()
            results[key] = runtime.run_turn(session, text)
            durations[key] = time.perf_counter() - started

        thread_a = threading.Thread(target=run, args=("a", session_a, "会话A"))
        thread_a.start()
        time.sleep(0.05)  # 让 A 先进入 LLM 等待
        thread_b = threading.Thread(target=run, args=("b", session_b, "会话B"))
        thread_b.start()
        thread_a.join(timeout=5)
        thread_b.join(timeout=5)

        self.assertEqual(set(results), {"a", "b"})
        self.assertTrue(all(r.ok for r in results.values()))  # type: ignore[union-attr]
        # 若运行时用全局锁，A 会等到 gate 超时（2s）才返回
        self.assertLess(durations["a"], 1.0)

    def test_store_concurrent_saves_to_different_sessions(self) -> None:
        errors: list[Exception] = []

        def worker(index: int) -> None:
            try:
                session = self.store.create(f"user{index}", title=f"并发会话 {index}")
                session.messages.append(Message(role="user", content=f"hi {index}"))
                self.store.save(session)
                loaded = self.store.get(f"user{index}", session.id)
                assert loaded.messages[0].content == f"hi {index}"
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(errors, [])
        for i in range(8):
            self.assertEqual(len(self.store.list(f"user{i}")), 1)


if __name__ == "__main__":
    unittest.main()
