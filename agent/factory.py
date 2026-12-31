"""装配工厂：把各模块组装成一个可直接运行的 AgentRuntime。"""

from __future__ import annotations

from pathlib import Path

from .context import ContextConfig, ContextManager
from .llm import LLMClient
from .loop import AgentConfig, AgentRuntime
from .session import SessionStore
from .tools import build_default_registry
from .trace import Tracer

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def create_runtime(
    llm: LLMClient,
    *,
    data_dir: str | Path | None = None,
    log_path: str | Path | None = None,
    kb_dir: str | Path | None = None,
    agent_config: AgentConfig | None = None,
    context_config: ContextConfig | None = None,
    echo_trace: bool = False,
) -> AgentRuntime:
    data_dir = Path(data_dir) if data_dir else PROJECT_ROOT / "data" / "sessions"
    log_path = Path(log_path) if log_path else PROJECT_ROOT / "logs" / "trace.jsonl"
    kb_dir = Path(kb_dir) if kb_dir else PROJECT_ROOT / "docs" / "kb"

    store = SessionStore(data_dir)
    registry = build_default_registry(kb_dir=kb_dir)
    context = ContextManager(context_config)
    tracer = Tracer(log_path=log_path, echo=echo_trace)
    return AgentRuntime(
        llm=llm,
        registry=registry,
        store=store,
        context=context,
        tracer=tracer,
        config=agent_config,
    )
