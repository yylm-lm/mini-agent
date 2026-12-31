"""会话（Session）与持久化存储（SessionStore）。

会话隔离设计：
- 每个 session 属于一个 user_id，磁盘路径为 <root>/<user_id>/<session_id>.json；
- 同一个用户的多个窗口 = 多个 session，各自持有独立的 messages 与 state（待办等）；
- 访问他人会话时，在对方的目录下找不到文件，统一抛 SessionNotFoundError，不泄露会话是否存在；
- user_id / session_id 都做白名单校验，防止路径穿越。
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import SessionNotFoundError, SessionStorageError
from .models import Message, now_iso

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def validate_id(value: str, label: str) -> str:
    """校验 user_id / session_id：只允许字母、数字、下划线和连字符，长度 1~64（防路径穿越/注入）。"""
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise ValueError(f"非法{label}: {value!r}（只允许字母、数字、下划线和连字符，长度 1~64）")
    return value


@dataclass
class Session:
    id: str
    user_id: str
    title: str = "新会话"
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)
    messages: list[Message] = field(default_factory=list)
    state: dict[str, Any] = field(default_factory=dict)
    # 上下文压缩：messages[:summarized_until] 已被摘要进 summary
    summary: str = ""
    summarized_until: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "messages": [m.to_dict() for m in self.messages],
            "state": self.state,
            "summary": self.summary,
            "summarized_until": self.summarized_until,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Session":
        messages = [Message.from_dict(m) for m in data.get("messages", [])]
        summarized_until = int(data.get("summarized_until", 0))
        summarized_until = max(0, min(summarized_until, len(messages)))
        return cls(
            id=str(data["id"]),
            user_id=str(data["user_id"]),
            title=str(data.get("title") or "新会话"),
            created_at=str(data.get("created_at") or now_iso()),
            updated_at=str(data.get("updated_at") or now_iso()),
            messages=messages,
            state=dict(data.get("state") or {}),
            summary=str(data.get("summary") or ""),
            summarized_until=summarized_until,
        )


@dataclass
class SessionMeta:
    id: str
    user_id: str
    title: str
    created_at: str
    updated_at: str
    message_count: int


class SessionStore:
    """基于 JSON 文件的会话存储，单文件原子写（写临时文件 + os.replace）。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._cache: dict[tuple[str, str], Session] = {}
        # 进程内线程安全：同一实例可能被多个线程/会话共享（跨进程并发需文件锁/数据库，见 README 限制）
        self._lock = threading.RLock()

    # ---------- 路径与校验 ----------
    @staticmethod
    def _check_id(value: str, label: str) -> str:
        return validate_id(value, label)

    def _user_dir(self, user_id: str) -> Path:
        return self.root / self._check_id(user_id, "user_id")

    def _path(self, user_id: str, session_id: str) -> Path:
        return self._user_dir(user_id) / f"{self._check_id(session_id, 'session_id')}.json"

    # ---------- CRUD ----------
    def create(self, user_id: str, title: str = "新会话", session_id: str | None = None) -> Session:
        with self._lock:
            user_dir = self._user_dir(user_id)
            user_dir.mkdir(parents=True, exist_ok=True)
            if session_id is None:
                session_id = f"sess_{uuid.uuid4().hex[:10]}"
            else:
                self._check_id(session_id, "session_id")
                if (user_dir / f"{session_id}.json").exists():
                    raise SessionStorageError(f"会话 '{session_id}' 已存在")
            session = Session(id=session_id, user_id=user_id, title=title.strip() or "新会话")
            self.save(session)
            return session

    def get(self, user_id: str, session_id: str) -> Session:
        """按 user_id + session_id 取会话；不存在或不属于该用户都抛 SessionNotFoundError。"""
        try:
            key = (self._check_id(user_id, "user_id"), self._check_id(session_id, "session_id"))
        except ValueError as exc:
            raise SessionNotFoundError(f"会话不存在: {session_id}") from exc
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                return cached

            path = self._path(user_id, session_id)
            if not path.is_file():
                raise SessionNotFoundError(f"会话不存在或无权访问: {session_id}")
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                session = Session.from_dict(data)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise SessionStorageError(f"会话文件损坏: {path.name}: {exc}") from exc
            if session.user_id != user_id or session.id != session_id:
                raise SessionStorageError(f"会话文件内容与路径不一致: {path.name}")
            self._cache[key] = session
            return session

    def list(self, user_id: str) -> list[SessionMeta]:
        """列出某个用户的全部会话，按最近更新时间倒序。损坏的文件跳过并记录 warning 由调用方决定。"""
        with self._lock:
            user_dir = self._user_dir(user_id)
            if not user_dir.is_dir():
                return []
            metas: list[SessionMeta] = []
            for path in user_dir.glob("*.json"):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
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
                except (OSError, ValueError, KeyError, TypeError):
                    continue
            metas.sort(key=lambda m: m.updated_at, reverse=True)
            return metas

    def save(self, session: Session) -> None:
        with self._lock:
            path = self._path(session.user_id, session.id)
            path.parent.mkdir(parents=True, exist_ok=True)
            session.updated_at = now_iso()
            tmp_path = path.with_suffix(f".json.{uuid.uuid4().hex[:6]}.tmp")
            try:
                payload = json.dumps(session.to_dict(), ensure_ascii=False, indent=2)
                tmp_path.write_text(payload, encoding="utf-8")
                os.replace(tmp_path, path)
            except OSError as exc:
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except OSError:
                    pass
                raise SessionStorageError(f"保存会话失败: {exc}") from exc
            self._cache[(session.user_id, session.id)] = session

    def delete(self, user_id: str, session_id: str) -> None:
        with self._lock:
            path = self._path(user_id, session_id)
            self._cache.pop((user_id, session_id), None)
            if path.is_file():
                path.unlink()
