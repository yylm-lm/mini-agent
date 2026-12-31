"""会话存储测试：持久化、用户隔离、多窗口隔离、异常文件处理。"""

from __future__ import annotations

import json
import time
import unittest

from agent.errors import SessionNotFoundError, SessionStorageError
from agent.models import Message
from agent.session import SessionStore


class SessionStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile
        from pathlib import Path

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "sessions"
        self.store = SessionStore(self.root)

    def test_create_and_get(self) -> None:
        session = self.store.create("alice", title="窗口 1")
        self.assertTrue(session.id.startswith("sess_"))
        loaded = self.store.get("alice", session.id)
        self.assertEqual(loaded.title, "窗口 1")
        self.assertEqual(loaded.user_id, "alice")
        self.assertTrue((self.root / "alice" / f"{session.id}.json").is_file())

    def test_messages_and_state_persist_across_restart(self) -> None:
        session = self.store.create("alice", title="持久化")
        session.messages.append(Message(role="user", content="你好"))
        session.messages.append(Message(role="assistant", content="你好，有什么可以帮你？"))
        session.state["todos"] = [{"content": "买牛奶", "done": False}]
        session.summary = "摘要内容"
        session.summarized_until = 1
        self.store.save(session)

        fresh_store = SessionStore(self.root)  # 模拟进程重启
        loaded = fresh_store.get("alice", session.id)
        self.assertEqual([m.content for m in loaded.messages], ["你好", "你好，有什么可以帮你？"])
        self.assertEqual(loaded.state["todos"][0]["content"], "买牛奶")
        self.assertEqual(loaded.summary, "摘要内容")
        self.assertEqual(loaded.summarized_until, 1)

    def test_list_sessions_sorted_by_updated_at_desc(self) -> None:
        s1 = self.store.create("alice", title="第一个")
        time.sleep(0.01)
        s2 = self.store.create("alice", title="第二个")
        time.sleep(0.01)
        self.store.save(s1)  # 更新 s1，使其成为最近更新
        metas = self.store.list("alice")
        self.assertEqual([m.id for m in metas], [s1.id, s2.id])
        self.assertEqual(metas[0].message_count, 0)

    def test_users_are_isolated(self) -> None:
        session = self.store.create("alice", title="A 的会话")
        self.assertEqual(self.store.list("bob"), [])
        with self.assertRaises(SessionNotFoundError):
            self.store.get("bob", session.id)
        # bob 无法通过 list 看到 alice 的会话
        self.assertEqual([m.id for m in self.store.list("alice")], [session.id])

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

    def test_corrupted_file_raises_on_get_and_skipped_in_list(self) -> None:
        session = self.store.create("alice", title="坏文件")
        path = self.root / "alice" / f"{session.id}.json"
        path.write_text("{not valid json", encoding="utf-8")

        fresh_store = SessionStore(self.root)
        with self.assertRaises(SessionStorageError):
            fresh_store.get("alice", session.id)
        self.assertEqual(fresh_store.list("alice"), [])

    def test_file_content_mismatch_detected(self) -> None:
        session = self.store.create("alice", title="篡改")
        path = self.root / "alice" / f"{session.id}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["user_id"] = "bob"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(SessionStorageError):
            SessionStore(self.root).get("alice", session.id)

    def test_delete_session(self) -> None:
        session = self.store.create("alice")
        self.store.delete("alice", session.id)
        with self.assertRaises(SessionNotFoundError):
            SessionStore(self.root).get("alice", session.id)
        self.assertEqual(self.store.list("alice"), [])


if __name__ == "__main__":
    unittest.main()
