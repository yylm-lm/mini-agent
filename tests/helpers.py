"""测试公共工具：脚本化 LLM、测试夹具、协议输出构造器。"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from agent import (
    AgentConfig,
    AgentRuntime,
    ContextConfig,
    ContextManager,
    ScriptedLLM,
    SessionStore,
    Tracer,
    build_default_registry,
)
from agent.errors import LLMError
from agent.llm import LLMClient
from agent.tools import Tool, ToolSpec

PROJECT_ROOT = Path(__file__).resolve().parent.parent
KB_DIR = PROJECT_ROOT / "docs" / "kb"


def tool(name: str, **arguments: Any) -> dict[str, Any]:
    """构造一次工具调用的协议输出。"""
    return {"thought": "需要调用工具来完成", "tool_calls": [{"name": name, "arguments": arguments}]}


def multi_tool(*calls: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    """构造一次返回多个工具调用的协议输出。"""
    return {
        "thought": "一次调用多个工具",
        "tool_calls": [{"name": name, "arguments": args} for name, args in calls],
    }


def final(text: str, thought: str = "直接回答") -> dict[str, Any]:
    """构造最终回答的协议输出。"""
    return {"thought": thought, "final_answer": text}


class FlakyLLM(LLMClient):
    """按预设抛错的桩模型：用于测试 LLM 重试逻辑。"""

    def __init__(self, failures: int, final_text: str = "最终回答", retryable: bool = True) -> None:
        self.failures = failures
        self.final_text = final_text
        self.retryable = retryable
        self.attempts = 0

    def chat(self, messages: list[dict[str, Any]]) -> str:
        self.attempts += 1
        if self.attempts <= self.failures:
            raise LLMError(f"模拟第 {self.attempts} 次失败", retryable=self.retryable)
        return json.dumps(final(self.final_text), ensure_ascii=False)


class AlwaysFailLLM(LLMClient):
    def __init__(self, retryable: bool = True) -> None:
        self.retryable = retryable
        self.attempts = 0

    def chat(self, messages: list[dict[str, Any]]) -> str:
        self.attempts += 1
        raise LLMError("模拟服务不可用", retryable=self.retryable)


class SlowTool(Tool):
    """执行 0.5s、超时 0.05s 的测试工具（守护线程不会阻塞进程退出）。"""

    spec = ToolSpec(
        name="slow",
        description="慢工具（测试超时）",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        timeout_s=0.05,
    )

    def execute(self, arguments, ctx):
        time.sleep(0.5)
        return "done"


class AgentTestCase(unittest.TestCase):
    """提供隔离的临时目录、SessionStore、Tracer 与运行时工厂。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = SessionStore(self.root / "sessions")
        self.tracer = Tracer(log_path=self.root / "trace.jsonl")
        self.registry = build_default_registry(kb_dir=KB_DIR)
        self.sleeps: list[float] = []

    def make_runtime(
        self,
        script: list[Any] | None = None,
        *,
        llm: LLMClient | None = None,
        config: AgentConfig | None = None,
        context_config: ContextConfig | None = None,
    ) -> AgentRuntime:
        if llm is None:
            self.llm = ScriptedLLM(script or [])
        else:
            self.llm = llm
        self.runtime = AgentRuntime(
            llm=self.llm,
            registry=self.registry,
            store=self.store,
            context=ContextManager(context_config),
            tracer=self.tracer,
            config=config or AgentConfig(sleep_fn=self.sleeps.append),
        )
        return self.runtime

    def new_session(self, user_id: str = "alice", title: str = "测试会话"):
        return self.store.create(user_id, title=title)
