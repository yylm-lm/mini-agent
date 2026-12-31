"""read_docs：读取本地 docs/kb 目录下的 Markdown 文档。

安全要点：只允许读取 kb 目录内的 .md 文件，通过 resolve() + 前缀判断阻止路径穿越。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..errors import ToolExecutionError
from .base import Tool, ToolContext, ToolSpec


class ReadDocsTool(Tool):
    def __init__(self, kb_dir: Path) -> None:
        self._kb_dir = Path(kb_dir).resolve()

    spec = ToolSpec(
        name="read_docs",
        description=(
            "读取本地知识库中的 Markdown 文档。name 为文档名（可不带 .md），"
            "例如 'agent_loop'、'redis_notes'、'python_async'。返回文档正文，过长时会截断。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "文档名称，例如 'agent_loop'",
                    "minLength": 1,
                    "maxLength": 100,
                },
                "max_chars": {
                    "type": "integer",
                    "description": "最多返回的字符数，默认 1500，范围 100~4000",
                    "minimum": 100,
                    "maximum": 4000,
                },
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        idempotent=True,
    )

    def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> str:
        name = arguments["name"].strip()
        max_chars = int(arguments.get("max_chars", 1500))

        filename = name if name.endswith(".md") else f"{name}.md"
        target = (self._kb_dir / filename).resolve()
        try:
            target.relative_to(self._kb_dir)
        except ValueError as exc:
            raise ToolExecutionError("非法的文档名称") from exc

        if target.suffix != ".md" or not target.is_file():
            available = sorted(p.stem for p in self._kb_dir.glob("*.md"))
            raise ToolExecutionError(f"文档 '{name}' 不存在，可用文档: {', '.join(available) or '无'}")

        content = target.read_text(encoding="utf-8").strip()
        if len(content) > max_chars:
            content = content[:max_chars] + f"\n…（已截断，原文共 {len(content)} 字符）"
        return f"《{target.stem}》内容：\n{content}"
