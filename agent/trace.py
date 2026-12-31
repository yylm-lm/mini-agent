"""工具调用 trace 与执行日志。

- 每次用户请求生成一个 trace_id，绑定 session_id / turn_id；
- 事件同时保存在内存（测试、CLI --show-trace 用）并追加写入 JSONL 文件（logs/trace.jsonl）；
- 记录：turn_start / llm_request / llm_returned / llm_error / llm_response / parse_error /
  tool_call / tool_result / max_steps_reached / error / persist_error / turn_end。
- 绝不记录任何 API Key 或请求头。
"""

from __future__ import annotations

import json
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .models import now_iso


def _clip(text: Any, limit: int) -> str:
    value = str(text)
    return value if len(value) <= limit else value[:limit] + "…"


@dataclass
class TraceEvent:
    trace_id: str
    session_id: str
    user_id: str
    turn_id: str
    step: int | None
    type: str
    timestamp: str
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ts": self.timestamp,
            "trace_id": self.trace_id,
            "session_id": self.session_id,
            "user_id": self.user_id,
            "turn_id": self.turn_id,
            "step": self.step,
            "event": self.type,
        }
        payload.update(self.data)
        return payload


class Tracer:
    def __init__(self, log_path: str | Path | None = None, echo: bool = False) -> None:
        self.log_path = Path(log_path) if log_path else None
        self.echo = echo
        self.events: list[TraceEvent] = []
        self._lock = threading.Lock()
        if self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def start_trace(self, *, session_id: str, user_id: str, turn_id: str) -> "TraceContext":
        return TraceContext(
            tracer=self,
            trace_id=f"trace_{uuid.uuid4().hex[:12]}",
            session_id=session_id,
            user_id=user_id,
            turn_id=turn_id,
        )

    def _append(self, event: TraceEvent) -> None:
        with self._lock:
            self.events.append(event)
            if self.log_path is not None:
                try:
                    with self.log_path.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps(event.to_dict(), ensure_ascii=False) + "\n")
                except OSError:
                    # 日志写失败不能影响主流程
                    pass
        if self.echo:
            print(f"[trace] {event.type} {json.dumps(event.data, ensure_ascii=False)}")

    # ---------- 查询辅助（测试 / CLI） ----------
    def events_of_type(self, event_type: str) -> list[TraceEvent]:
        return [e for e in self.events if e.type == event_type]

    def events_for_trace(self, trace_id: str) -> list[TraceEvent]:
        return [e for e in self.events if e.trace_id == trace_id]

    def clear(self) -> None:
        with self._lock:
            self.events.clear()


class TraceContext:
    """绑定一次用户请求（turn）的 trace 句柄。"""

    def __init__(self, tracer: Tracer, trace_id: str, session_id: str, user_id: str, turn_id: str) -> None:
        self._tracer = tracer
        self.trace_id = trace_id
        self.session_id = session_id
        self.user_id = user_id
        self.turn_id = turn_id

    def log(self, event_type: str, *, step: int | None = None, **data: Any) -> None:
        self._tracer._append(
            TraceEvent(
                trace_id=self.trace_id,
                session_id=self.session_id,
                user_id=self.user_id,
                turn_id=self.turn_id,
                step=step,
                type=event_type,
                timestamp=now_iso(),
                data=data,
            )
        )
