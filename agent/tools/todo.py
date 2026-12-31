"""todo：会话级待办工具（有状态、非幂等，演示 session.state 与幂等账本）。"""

from __future__ import annotations

from typing import Any

from ..errors import ToolExecutionError
from ..models import now_iso
from .base import Tool, ToolContext, ToolSpec


class TodoTool(Tool):
    spec = ToolSpec(
        name="todo",
        description=(
            "管理当前会话的待办事项。action=add 添加（需 content）；action=list 查看全部；"
            "action=complete 标记完成（需 index，从 1 开始）。待办按会话隔离存储。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "操作类型：add / list / complete",
                    "enum": ["add", "list", "complete"],
                },
                "content": {
                    "type": "string",
                    "description": "待办内容（action=add 时必填）",
                    "minLength": 1,
                    "maxLength": 200,
                },
                "index": {
                    "type": "integer",
                    "description": "待办序号，从 1 开始（action=complete 时必填）",
                    "minimum": 1,
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        # 写操作：同一 turn 内若因重试被重复调用，需要幂等账本去重
        idempotent=False,
    )

    def is_write_call(self, arguments: dict[str, Any]) -> bool:
        # list 是只读查询，不能走幂等账本（否则同 turn 内会返回陈旧的列表快照）
        return arguments.get("action") in ("add", "complete")

    def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> str:
        action = arguments["action"]
        todos: list[dict[str, Any]] = ctx.state.setdefault("todos", [])

        if action == "add":
            content = arguments.get("content")
            if not content or not content.strip():
                raise ToolExecutionError("action=add 时必须提供非空的 content")
            content = content.strip()
            todos.append({"content": content, "done": False, "created_at": now_iso()})
            return f"已添加待办 #{len(todos)}：{content}"

        if action == "list":
            if not todos:
                return "当前没有待办事项。"
            lines = ["当前待办事项："]
            for index, item in enumerate(todos, start=1):
                mark = "x" if item.get("done") else " "
                lines.append(f"{index}. [{mark}] {item['content']}")
            return "\n".join(lines)

        if action == "complete":
            index = arguments.get("index")
            if index is None:
                raise ToolExecutionError("action=complete 时必须提供 index")
            if index < 1 or index > len(todos):
                raise ToolExecutionError(f"待办序号 {index} 不存在，当前共有 {len(todos)} 条待办")
            item = todos[index - 1]
            if item.get("done"):
                return f"待办 #{index} 已经是完成状态：{item['content']}"
            item["done"] = True
            return f"已完成待办 #{index}：{item['content']}"

        raise ToolExecutionError(f"不支持的 action: {action}")
