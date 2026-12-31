"""SQLite 会话存储测试：CRUD、持久化、隔离、损坏数据、并发与运行时集成。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from agent import AgentRuntime, ContextManager, ScriptedLLM, SQLiteSessionStore, Tracer
from agent.errors import SessionNotFoundError, SessionStorageError
from agent.models import Message
from agent.tools import build_default_registry
from tests.helpers import KB_DIR, final, tool


class SQLiteSessionStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db_path = self.root / "agent.db"
        self.store = SQLiteSessionStore(self.db_path)
        self.addCleanup(self.store.close)

    def test_create_and_get(self) -> None:
        session = self.store.create("alice", title="窗口 1")
        self.assertTrue(session.id.startswith("sess_"))
        self.assertTrue(self.db_path.is_file())
        loaded = self.store.get("alice", session.id)
        self.assertEqual(loaded.title, "窗口 1")
        self.assertEqual(loaded.user_id, "alice")

    def test_persist_across_reopen(self) -> None:
        session = self.store.create("alice", title="持久化")
        session.messages.append(Message(role="user", content="你好"))
        session.messages.append(Message(role="assistant", content="你好，有什么可以帮你？"))
        session.state["todos"] = [{"content": "买牛奶", "done": False}]
        session.summary = "摘要内容"
        session.summarized_until = 1
        self.store.save(session)

        reopened = SQLiteSessionStore(self.db_path)
        self.addCleanup(reopened.close)
        loaded = reopened.get("alice", session.id)
        self.assertEqual([m.content for m in loaded.messages], ["你好", "你好，有什么可以帮你？"])
        self.assertEqual(loaded.state["todos"][0]["content"], "买牛奶")
        self.assertEqual(loaded.summary, "摘要内容")
        self.assertEqual(loaded.summarized_until, 1)

    def test_users_are_isolated(self) -> None:
        session = self.store.create("alice", title="A 的会话")
        self.assertEqual(self.store.list("bob"), [])
        with self.assertRaises(SessionNotFoundError):
            self.store.get("bob", session.id)

    def test_invalid_ids_rejected(self) -> None:
        for bad in ["../evil", "a/b", "", "x" * 100, "会话"]:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.store.create(bad)
                with self.assertRaises(SessionNotFoundError):
                    self.store.get("alice", bad)

    def test_duplicate_session_id_rejected(self) -> None:
        self.store.create("alice", session_id="sess_fixed")
        with self.assertRaises(SessionStorageError):
            self.store.create("alice", session_id="sess_fixed")

    def test_list_sorted_by_updated_at_desc(self) -> None:
        s1 = self.store.create("alice", title="第一个")
        time.sleep(0.01)
        s2 = self.store.create("alice", title="第二个")
        time.sleep(0.01)
        self.store.save(s1)
        metas = self.store.list("alice")
        self.assertEqual([m.id for m in metas], [s1.id, s2.id])

    def test_delete(self) -> None:
        session = self.store.create("alice")
        self.store.delete("alice", session.id)
        with self.assertRaises(SessionNotFoundError):
            self.store.get("alice", session.id)
        self.assertEqual(self.store.list("alice"), [])

    def _raw_execute(self, sql: str, params: tuple) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def test_corrupted_row_raises_on_get_and_skipped_in_list(self) -> None:
        session = self.store.create("alice", title="坏数据")
        self._raw_execute("UPDATE sessions SET data = ? WHERE session_id = ?", ("{not json", session.id))
        with self.assertRaises(SessionStorageError):
            self.store.get("alice", session.id)
        self.assertEqual(self.store.list("alice"), [])

    def test_mismatched_row_detected(self) -> None:
        session = self.store.create("alice", title="篡改")
        data = session.to_dict()
        data["user_id"] = "bob"
        self._raw_execute(
            "UPDATE sessions SET data = ? WHERE session_id = ?",
            (json.dumps(data, ensure_ascii=False), session.id),
        )
        with self.assertRaises(SessionStorageError):
            self.store.get("alice", session.id)

    def test_concurrent_saves_from_threads(self) -> None:
        errors: list[Exception] = []

        def worker(index: int) -> None:
            try:
                session = self.store.create(f"user{index}", title=f"并发 {index}")
                session.messages.append(Message(role="user", content=f"hi {index}"))
                self.store.save(session)
                loaded = self.store.get(f"user{index}", session.id)
                assert loaded.messages[0].content == f"hi {index}"
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(errors, [])
        for i in range(6):
            self.assertEqual(len(self.store.list(f"user{i}")), 1)

    def test_runtime_integration_with_sqlite_store(self) -> None:
        llm = ScriptedLLM([tool("todo", action="add", content="买牛奶"), final("记好了")])
        tracer = Tracer(log_path=self.root / "trace.jsonl")
        runtime = AgentRuntime(
            llm=llm,
            registry=build_default_registry(kb_dir=KB_DIR),
            store=self.store,
            context=ContextManager(),
            tracer=tracer,
        )
        session = self.store.create("alice")
        result = runtime.run_turn(session, "帮我记个待办：买牛奶")
        self.assertTrue(result.ok)

        reopened = SQLiteSessionStore(self.db_path)
        self.addCleanup(reopened.close)
        loaded = reopened.get("alice", session.id)
        self.assertEqual(len(loaded.messages), 4)
        self.assertEqual(loaded.state["todos"][0]["content"], "买牛奶")


if __name__ == "__main__":
    unittest.main()
