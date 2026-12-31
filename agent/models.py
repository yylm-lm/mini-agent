"""核心数据模型：工具调用、消息、工具执行结果。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


def now_iso() -> str:
    """统一的 UTC ISO-8601 时间戳（毫秒精度），用于落盘与 trace。"""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@dataclass
class ToolCall:
    """LLM 决策出的一次工具调用。id 由运行时补齐，用于关联 tool 结果与 trace。"""

    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "arguments": self.arguments}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ToolCall":
        return cls(
            name=str(data.get("name", "")),
            arguments=dict(data.get("arguments") or {}),
            id=str(data.get("id", "")),
        )


@dataclass
class Message:
    """会话历史中的一条消息。

    role:
      - user      用户输入
      - assistant 助手输出（可能是工具调用步骤，也可能是最终回答）
      - tool      工具执行结果

    说明：assistant 的 thought（思考过程）只在「当前 turn 的 loop 内」存在，
    turn 结束时会被剥离（不落盘到会话历史），只保留在 trace 日志里。
    """

    role: str
    content: str = ""
    thought: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_name: str | None = None
    tool_call_id: str | None = None
    tool_ok: bool | None = None
    created_at: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "role": self.role,
            "content": self.content,
            "created_at": self.created_at,
        }
        if self.thought:
            data["thought"] = self.thought
        if self.tool_calls:
            data["tool_calls"] = [c.to_dict() for c in self.tool_calls]
        if self.tool_name is not None:
            data["tool_name"] = self.tool_name
        if self.tool_call_id is not None:
            data["tool_call_id"] = self.tool_call_id
        if self.tool_ok is not None:
            data["tool_ok"] = self.tool_ok
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Message":
        return cls(
            role=str(data.get("role", "user")),
            content=str(data.get("content", "")),
            thought=data.get("thought"),
            tool_calls=[ToolCall.from_dict(c) for c in data.get("tool_calls", [])],
            tool_name=data.get("tool_name"),
            tool_call_id=data.get("tool_call_id"),
            tool_ok=data.get("tool_ok"),
            created_at=str(data.get("created_at") or now_iso()),
        )


@dataclass
class ToolResult:
    """工具执行结果。ok=False 时 error 给出可读原因，主循环会把它喂回给 LLM 让它自纠。"""

    ok: bool
    content: str = ""
    error: str | None = None
    deduped: bool = False  # True 表示命中幂等账本，未重复执行
    timed_out: bool = False  # True 表示执行超时（结果未知，写操作可能已在后台完成）

    def to_text(self) -> str:
        """渲染给 LLM 的文本。"""
        if self.ok:
            return self.content
        return f"ERROR: {self.error or '工具执行失败'}"
