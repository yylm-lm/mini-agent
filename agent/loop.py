"""Agent 主循环（核心 Runtime，完全自实现）。

一次用户输入（turn）的流程：
    Step one   接收用户输入（校验 + 写入 pending）
    Step two   调 LLM，解析输出，判断是直接回复还是调用工具
    Step three 调用工具（Schema 校验 → 幂等账本 → 执行 → 异常捕获）
    Step four  把工具结果喂回 LLM，判断继续 loop 还是返回最终答案（受 max_steps 限制）

健壮性约定：
- 工具失败 / 参数错误 / 未知工具：转成 tool 结果喂回 LLM 自纠，循环继续；
- LLM 输出无法解析：追加协议纠错提示重试，超过次数后降级为固定回复；
- LLM 网络/限流错误：按 retryable 指数退避重试，仍失败则降级回复，会话不崩；
- 任何未预期异常：兜底为 error 状态并记录 trace；
- turn 结束时才把 pending 消息落入 session.messages（思考过程剥离，只留 trace），再持久化。
"""

from __future__ import annotations

import copy
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable

from .context import ContextManager
from .errors import LLMError, LLMParseError
from .llm import LLMClient
from .models import Message, ToolCall, now_iso
from .protocol import parse_llm_output
from .session import Session, SessionStore
from .tools.base import ToolContext, ToolRegistry
from .trace import TraceContext, Tracer

FALLBACK_MAX_STEPS = "已达到最大工具调用步数（{max_steps}），我先停在这里。你可以补充信息后继续提问。"
FALLBACK_LLM_ERROR = "抱歉，模型服务暂时不可用，请稍后再试。"
FALLBACK_PARSE_ERROR = "抱歉，我暂时无法正确理解并处理这个请求，请换一种说法再试一次。"
FALLBACK_INTERNAL_ERROR = "抱歉，处理过程中出现了内部错误，请稍后再试。"
ORPHAN_TOOL_RESULT = "ERROR: 工具调用未完成（本轮执行被中断，未产生有效结果）"


def _clip(value: Any, limit: int) -> str:
    text = str(value)
    return text if len(text) <= limit else text[:limit] + "…"


def _repair_pending_tool_calls(pending: list[Message]) -> list[Message]:
    """保证落盘的每条 assistant(tool_calls) 后面都有与之一一对应的 tool 结果。

    异常兜底路径下，pending 里可能已经追加了 assistant(tool_calls)，但工具结果还没来得及
    追加就抛异常了；如果直接落盘，就会留下孤立的工具调用（后续压缩/回放都会困惑）。
    这里为缺失结果的 call 补一条 ok=False 的合成 tool 消息。
    """
    repaired: list[Message] = []
    index = 0
    while index < len(pending):
        message = pending[index]
        repaired.append(message)
        if message.role == "assistant" and message.tool_calls:
            next_index = index + 1
            present: set[str] = set()
            while next_index < len(pending) and pending[next_index].role == "tool":
                tool_message = pending[next_index]
                repaired.append(tool_message)
                present.add(tool_message.tool_call_id)
                next_index += 1
            for call in message.tool_calls:
                if call.id not in present:
                    repaired.append(
                        Message(
                            role="tool",
                            content=ORPHAN_TOOL_RESULT,
                            tool_name=call.name,
                            tool_call_id=call.id,
                            tool_ok=False,
                        )
                    )
            index = next_index
        else:
            index += 1
    return repaired


@dataclass
class AgentConfig:
    max_steps: int = 8  # 单个 turn 内最多调用 LLM 的轮次（含工具步骤）
    max_llm_retries: int = 2  # LLM 调用失败后的最大重试次数（总尝试 = 1 + retries）
    retry_backoff_s: float = 0.5  # 指数退避基数（测试中可注入 sleep_fn 跳过等待）
    max_parse_retries: int = 2  # 连续解析失败时允许纠错重答的次数
    sleep_fn: Callable[[float], None] = time.sleep


@dataclass
class ToolEvent:
    """一次工具调用的执行记录（供调用方 / 测试 / 审计使用）。"""

    step: int
    call_id: str
    tool: str
    arguments: dict[str, Any]
    ok: bool
    output: str
    error: str | None = None
    deduped: bool = False
    timed_out: bool = False
    duration_ms: float = 0.0


@dataclass
class TurnResult:
    answer: str
    status: str  # completed | max_steps | llm_error | parse_error | error
    steps: int
    trace_id: str
    session_id: str
    tool_events: list[ToolEvent] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "completed"


class AgentRuntime:
    def __init__(
        self,
        llm: LLMClient,
        registry: ToolRegistry,
        store: SessionStore,
        context: ContextManager | None = None,
        tracer: Tracer | None = None,
        config: AgentConfig | None = None,
    ) -> None:
        self.llm = llm
        self.registry = registry
        self.store = store
        self.context = context or ContextManager()
        self.tracer = tracer or Tracer()
        self.config = config or AgentConfig()
        # 每个 (user_id, session_id) 一把可重入锁：同一会话的 turn 串行执行，
        # 不同会话互不阻塞（避免同一会话并发写历史/状态导致消息交错或状态覆盖）。
        # 用引用计数管理：没有 turn 在使用时移除条目，避免长期运行后锁字典无限增长。
        self._session_locks: dict[tuple[str, str], list[Any]] = {}
        self._session_locks_guard = threading.Lock()

    @contextmanager
    def _session_lock(self, session: Session):
        key = (session.user_id, session.id)
        with self._session_locks_guard:
            entry = self._session_locks.get(key)
            if entry is None:
                entry = [threading.RLock(), 0]
                self._session_locks[key] = entry
            entry[1] += 1  # 先计数再等锁：等待中的线程也持有引用，避免锁被提前回收
            lock = entry[0]
        lock.acquire()
        try:
            yield
        finally:
            lock.release()
            with self._session_locks_guard:
                entry[1] -= 1
                if entry[1] == 0 and self._session_locks.get(key) is entry:
                    del self._session_locks[key]

    def _llm_meta(self) -> tuple[str, str | None]:
        """trace 用的模型元信息（不含任何密钥/请求头）。"""
        model = getattr(self.llm, "model", None)
        if not isinstance(model, str) or not model:
            model = type(self.llm).__name__
        base_url = getattr(self.llm, "base_url", None)
        if not isinstance(base_url, str) or not base_url:
            base_url = None
        return model, base_url

    # ------------------------------------------------------------------ 主流程
    def run_turn(self, session: Session, user_input: str) -> TurnResult:
        if not isinstance(user_input, str) or not user_input.strip():
            raise ValueError("用户输入不能为空")
        with self._session_lock(session):
            return self._run_turn_locked(session, user_input.strip())

    def _run_turn_locked(self, session: Session, user_input: str) -> TurnResult:
        turn_id = f"turn_{uuid.uuid4().hex[:10]}"
        trace = self.tracer.start_trace(session_id=session.id, user_id=session.user_id, turn_id=turn_id)
        model_name, base_url = self._llm_meta()
        trace.log("turn_start", user_input=_clip(user_input, 200), model=model_name, base_url=base_url)

        # 旧版本曾把幂等账本写进 session.state["_idempotency"]；现在账本只在内存按 turn 存在，
        # 这里顺手清理历史遗留数据，避免继续随会话落盘。
        session.state.pop("_idempotency", None)
        turn_ledger: dict[str, Any] = {}

        pending: list[Message] = [Message(role="user", content=user_input)]
        tool_events: list[ToolEvent] = []
        status = "completed"
        answer = ""
        steps = 0
        correction: str | None = None
        parse_failures = 0
        started = time.perf_counter()
        is_first_turn = len(session.messages) == 0

        try:
            for step in range(1, self.config.max_steps + 1):
                steps = step
                extra = [{"role": "user", "content": f"[protocol_error] {correction}"}] if correction else None
                messages = self.context.build(session, pending, self.registry.specs(), extra=extra)

                # ---- Step two: 调用 LLM ----
                try:
                    raw = self._call_llm(messages, trace, step)
                except LLMError as exc:
                    status = "llm_error"
                    answer = FALLBACK_LLM_ERROR
                    trace.log("llm_failed", step=step, error=str(exc))
                    break

                try:
                    response = parse_llm_output(raw)
                    correction = None
                except LLMParseError as exc:
                    parse_failures += 1
                    trace.log("parse_error", step=step, error=str(exc), raw_preview=_clip(raw, 300))
                    if parse_failures > self.config.max_parse_retries:
                        status = "parse_error"
                        answer = FALLBACK_PARSE_ERROR
                        break
                    # 回显模型上一条输出的开头，帮助它定位自己错在哪（否则模型看不到自己的错误输出）
                    correction = (
                        f"你上一条输出无法解析为合法协议：{exc}。"
                        f"你上一条输出的开头是：{_clip(raw, 200)}。"
                        "请只输出一个符合协议的 JSON 对象，不要包含其他文字。"
                    )
                    continue

                # 为每次工具调用分配唯一 call_id：缺失、格式不符或模型重复给出相同 id 时重新生成
                seen_call_ids: set[str] = set()
                for call in response.tool_calls:
                    if not call.id.startswith("call_") or call.id in seen_call_ids:
                        call.id = f"call_{uuid.uuid4().hex[:10]}"
                    seen_call_ids.add(call.id)

                trace.log(
                    "llm_response",
                    step=step,
                    action=response.action,
                    thought=_clip(response.thought, 500),
                    tool_calls=[c.to_dict() for c in response.tool_calls],
                    final_answer=_clip(response.final_answer or "", 500),
                    raw_preview=_clip(raw, 1500),
                )

                # ---- 直接回复 ----
                if response.action == "final":
                    answer = response.final_answer or ""
                    pending.append(Message(role="assistant", content=answer, thought=response.thought))
                    status = "completed"
                    break

                # ---- Step three: 调用工具（可能一次多个）----
                pending.append(
                    Message(role="assistant", content="", thought=response.thought, tool_calls=response.tool_calls)
                )
                for call in response.tool_calls:
                    event = self._execute_tool_call(call, session, turn_id, step, trace, turn_ledger)
                    tool_events.append(event)
                    pending.append(
                        Message(
                            role="tool",
                            content=event.output,
                            tool_name=call.name,
                            tool_call_id=call.id,
                            tool_ok=event.ok,
                        )
                    )
                # ---- Step four: 带着工具结果进入下一轮循环，由 LLM 判断继续调用还是最终回答 ----
            else:
                status = "max_steps"
                answer = FALLBACK_MAX_STEPS.format(max_steps=self.config.max_steps)
                trace.log("max_steps_reached", steps=steps)
        except Exception as exc:  # noqa: BLE001 - 兜底，任何异常都不能让会话崩溃
            status = "error"
            answer = FALLBACK_INTERNAL_ERROR
            trace.log("error", step=steps or None, error=f"{type(exc).__name__}: {exc}")

        # 异常/中断可能留下没有工具结果的 assistant(tool_calls)，落盘前补齐配对
        pending = _repair_pending_tool_calls(pending)
        if status != "completed":
            pending.append(Message(role="assistant", content=answer))

        # ---- 落盘前处理：思考过程只留在 trace，不进入长期上下文 ----
        for message in pending:
            if message.role == "assistant" and message.thought:
                message.thought = None
        session.messages.extend(pending)
        # 首轮对话自动用用户第一句话命名会话（用户/CLI 自定义了标题则保留）
        if is_first_turn and session.title in ("", "新会话"):
            session.title = _clip(user_input, 24)
        session.updated_at = now_iso()
        try:
            self.store.save(session)
        except Exception as exc:  # noqa: BLE001 - 持久化失败不影响本次返回
            trace.log("persist_error", error=str(exc))

        trace.log(
            "turn_end",
            status=status,
            steps=steps,
            answer=_clip(answer, 300),
            duration_ms=round((time.perf_counter() - started) * 1000, 2),
            tool_calls=len(tool_events),
        )
        return TurnResult(
            answer=answer,
            status=status,
            steps=steps,
            trace_id=trace.trace_id,
            session_id=session.id,
            tool_events=tool_events,
        )

    # ------------------------------------------------------------------ 内部方法
    def _call_llm(self, messages: list[dict[str, Any]], trace: TraceContext, step: int) -> str:
        """调用 LLM，对可重试错误做指数退避；全部失败后抛出最后一次 LLMError。"""
        attempts = self.config.max_llm_retries + 1
        last_error: LLMError | None = None
        model_name, base_url = self._llm_meta()
        for attempt in range(1, attempts + 1):
            trace.log(
                "llm_request",
                step=step,
                attempt=attempt,
                model=model_name,
                base_url=base_url,
                message_count=len(messages),
                chars=sum(len(str(m.get("content", ""))) for m in messages),
            )
            started = time.perf_counter()
            try:
                raw = self.llm.chat(messages)
                trace.log(
                    "llm_returned",
                    step=step,
                    attempt=attempt,
                    duration_ms=round((time.perf_counter() - started) * 1000, 2),
                    chars=len(raw),
                )
                return raw
            except LLMError as exc:
                last_error = exc
                trace.log("llm_error", step=step, attempt=attempt, error=str(exc), retryable=exc.retryable)
                if not exc.retryable or attempt >= attempts:
                    break
                delay = self.config.retry_backoff_s * (2 ** (attempt - 1))
                if delay > 0:
                    self.config.sleep_fn(delay)
        raise last_error or LLMError("LLM 调用失败")

    def _execute_tool_call(
        self,
        call: ToolCall,
        session: Session,
        turn_id: str,
        step: int,
        trace: TraceContext,
        ledger: dict[str, Any],
    ) -> ToolEvent:
        trace.log("tool_call", step=step, call_id=call.id, tool=call.name, arguments=call.arguments)
        # 状态写隔离（copy-on-write）：工具只拿到 session.state 的深拷贝，成功且未超时才提交回去。
        # 超时后仍在后台运行的守护线程只能改到自己的副本，不会与同一 turn 后续工具并发写同一个 dict；
        # 工具失败/超时也不会留下半截状态。
        state_copy = copy.deepcopy(session.state)
        ctx = ToolContext(
            session_id=session.id,
            user_id=session.user_id,
            turn_id=turn_id,
            call_id=call.id,
            state=state_copy,
            ledger=ledger,
        )
        started = time.perf_counter()
        result = self.registry.execute(call.name, call.arguments, ctx)
        if result.ok and not result.timed_out:
            session.state.clear()
            session.state.update(state_copy)
        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        output = result.to_text()
        trace.log(
            "tool_result",
            step=step,
            call_id=call.id,
            tool=call.name,
            ok=result.ok,
            deduped=result.deduped,
            timed_out=result.timed_out,
            duration_ms=duration_ms,
            output=_clip(output, 500),
            error=result.error,
        )
        return ToolEvent(
            step=step,
            call_id=call.id,
            tool=call.name,
            arguments=call.arguments,
            ok=result.ok,
            output=output,
            error=result.error,
            deduped=result.deduped,
            timed_out=result.timed_out,
            duration_ms=duration_ms,
        )
