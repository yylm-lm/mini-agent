"""基于 SQLite 的会话存储（与 SessionStore 相同接口的另一种持久化后端）。

为什么提供这个后端：
- JSON 文件存储直观、便于排查，但每次保存整文件重写，多会话并发写依赖进程内锁；
- SQLite 后端用事务 + 主键约束保证单机 ACID，WAL 模式允许读写并发，
  更接近生产环境「数据库作为权威存储」的形态（生产可平滑替换为 MySQL/Postgres + Redis 热缓存）。

表结构：
    sessions(user_id, session_id, title, created_at, updated_at, data JSON, PRIMARY KEY(user_id, session_id))
    data 列保存完整 Session 序列化 JSON（messages / state / summary / summarized_until）。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from pathlib import Path

from .errors import SessionNotFoundError, SessionStorageError
from .models import now_iso
from .session import Session, SessionMeta, validate_id

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    user_id    TEXT NOT NULL,
    session_id TEXT NOT NULL,
    title      TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    data       TEXT NOT NULL,
    PRIMARY KEY (user_id, session_id)
)
"""

_INDEX = "CREATE INDEX IF NOT EXISTS idx_sessions_user_updated ON sessions(user_id, updated_at DESC)"


class SQLiteSessionStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        # check_same_thread=False + 自带 RLock：允许同一连接被多线程串行使用（SQLite 不支持并发写）
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=NORMAL")
                self._conn.execute(_SCHEMA)
                self._conn.execute(_INDEX)
                self._conn.commit()
            except sqlite3.Error as exc:
                raise SessionStorageError(f"初始化 SQLite 会话库失败: {exc}") from exc

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------- CRUD ----------
    def create(self, user_id: str, title: str = "新会话", session_id: str | None = None) -> Session:
        user_id = validate_id(user_id, "user_id")
        if session_id is None:
            session_id = f"sess_{uuid.uuid4().hex[:10]}"
        else:
            session_id = validate_id(session_id, "session_id")

        session = Session(id=session_id, user_id=user_id, title=title.strip() or "新会话")
        payload = json.dumps(session.to_dict(), ensure_ascii=False)
        with self._lock:
            try:
                with self._conn:  # 事务：异常自动回滚
                    self._conn.execute(
                        "INSERT INTO sessions(user_id, session_id, title, created_at, updated_at, data) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (user_id, session_id, session.title, session.created_at, session.updated_at, payload),
                    )
            except sqlite3.IntegrityError as exc:
                raise SessionStorageError(f"会话 '{session_id}' 已存在") from exc
            except sqlite3.Error as exc:
                raise SessionStorageError(f"创建会话失败: {exc}") from exc
        return session

    def get(self, user_id: str, session_id: str) -> Session:
        """按 user_id + session_id 取会话；不存在或不属于该用户都抛 SessionNotFoundError。"""
        try:
            user_id = validate_id(user_id, "user_id")
            session_id = validate_id(session_id, "session_id")
        except ValueError as exc:
            raise SessionNotFoundError(f"会话不存在: {session_id}") from exc

        with self._lock:
            try:
                row = self._conn.execute(
                    "SELECT data FROM sessions WHERE user_id = ? AND session_id = ?", (user_id, session_id)
                ).fetchone()
            except sqlite3.Error as exc:
                raise SessionStorageError(f"读取会话失败: {exc}") from exc
        if row is None:
            raise SessionNotFoundError(f"会话不存在或无权访问: {session_id}")
        try:
            session = Session.from_dict(json.loads(row["data"]))
        except (ValueError, KeyError, TypeError) as exc:
            raise SessionStorageError(f"会话数据损坏: {session_id}: {exc}") from exc
        if session.user_id != user_id or session.id != session_id:
            raise SessionStorageError(f"会话数据与索引不一致: {session_id}")
        return session

    def list(self, user_id: str) -> list[SessionMeta]:
        """列出某个用户的全部会话，按最近更新时间倒序；损坏行跳过。"""
        user_id = validate_id(user_id, "user_id")
        with self._lock:
            try:
                rows = self._conn.execute("SELECT data FROM sessions WHERE user_id = ?", (user_id,)).fetchall()
            except sqlite3.Error as exc:
                raise SessionStorageError(f"列出会话失败: {exc}") from exc

        metas: list[SessionMeta] = []
        for row in rows:
            try:
                data = json.loads(row["data"])
                metas.append(
                    SessionMeta(
                        id=str(data["id"]),
                        user_id=str(data["user_id"]),
                        title=str(data.get("title") or "新会话"),
                        created_at=str(data.get("created_at") or ""),
                        updated_at=str(data.get("updated_at") or ""),
                        message_count=len(data.get("messages", [])),
                    )
                )
            except (ValueError, KeyError, TypeError):
                continue
        metas.sort(key=lambda meta: meta.updated_at, reverse=True)
        return metas

    def save(self, session: Session) -> None:
        user_id = validate_id(session.user_id, "user_id")
        session_id = validate_id(session.id, "session_id")
        session.updated_at = now_iso()
        payload = json.dumps(session.to_dict(), ensure_ascii=False)
        with self._lock:
            try:
                with self._conn:
                    self._conn.execute(
                        "INSERT INTO sessions(user_id, session_id, title, created_at, updated_at, data) "
                        "VALUES (?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(user_id, session_id) DO UPDATE SET "
                        "title = excluded.title, updated_at = excluded.updated_at, data = excluded.data",
                        (user_id, session_id, session.title, session.created_at, session.updated_at, payload),
                    )
            except sqlite3.Error as exc:
                raise SessionStorageError(f"保存会话失败: {exc}") from exc

    def delete(self, user_id: str, session_id: str) -> None:
        user_id = validate_id(user_id, "user_id")
        session_id = validate_id(session_id, "session_id")
        with self._lock:
            try:
                with self._conn:
                    self._conn.execute(
                        "DELETE FROM sessions WHERE user_id = ? AND session_id = ?", (user_id, session_id)
                    )
            except sqlite3.Error as exc:
                raise SessionStorageError(f"删除会话失败: {exc}") from exc
