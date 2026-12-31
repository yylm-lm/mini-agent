"""内置工具集合与默认注册。"""

from __future__ import annotations

from pathlib import Path

from .base import Tool, ToolContext, ToolRegistry, ToolSpec, build_idempotency_key, validate_schema
from .calculator import CalculatorTool
from .read_docs import ReadDocsTool
from .search import SearchTool
from .todo import TodoTool
from .weather import WeatherTool

__all__ = [
    "Tool",
    "ToolContext",
    "ToolRegistry",
    "ToolSpec",
    "build_idempotency_key",
    "validate_schema",
    "CalculatorTool",
    "SearchTool",
    "WeatherTool",
    "TodoTool",
    "ReadDocsTool",
    "build_default_registry",
]


def build_default_registry(kb_dir: Path | None = None) -> ToolRegistry:
    """注册全部内置工具：calculator / search / weather / todo / read_docs。"""
    if kb_dir is None:
        kb_dir = Path(__file__).resolve().parent.parent.parent / "docs" / "kb"
    registry = ToolRegistry()
    registry.register(CalculatorTool())
    registry.register(SearchTool())
    registry.register(WeatherTool())
    registry.register(TodoTool())
    registry.register(ReadDocsTool(kb_dir=kb_dir))
    return registry
