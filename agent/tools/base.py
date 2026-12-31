"""工具抽象、JSON Schema 校验与工具注册表。

工具注册机制三要素（题目要求）：
- name        工具唯一名称（小写字母/数字/下划线）
- description 给 LLM 看的自然语言说明
- parameters  参数 JSON Schema（自实现轻量校验器，零第三方依赖）

ToolRegistry.execute() 是主循环调用工具的唯一入口，统一负责：
1. 未知工具 → 结构化错误（不抛异常，喂回 LLM 自纠）
2. 参数 Schema 校验 → 结构化错误
3. 幂等账本：对声明 idempotent=False 的工具，按
   (session_id, turn_id, tool_name, 规范化参数) 生成幂等键，同一 turn 内重复调用只执行一次。
   账本由运行时按 turn 创建、只存在内存中，turn 结束即丢弃（不写入 session.state，不落盘）；
4. 工具内部异常 → 捕获并转成 ToolResult(ok=False)，保证主循环永不因工具崩溃
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from ..errors import ToolExecutionError, ToolTimeoutError
from ..models import ToolResult

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")


@dataclass(frozen=True)
class ToolSpec:
    """工具的静态元数据。idempotent 表示「重试是否安全 / 是否天然幂等」。

    timeout_s 为单次工具执行的超时时间（秒）；<=0 表示不限制。
    超时后框架返回结构化错误并继续循环，不会阻塞主循环。
    """

    name: str
    description: str
    parameters: dict[str, Any]
    idempotent: bool = True
    timeout_s: float = 5.0


@dataclass
class ToolContext:
    """单次工具调用的运行时上下文。

    state 是当前会话状态（Session.state）的**深拷贝**：工具只修改这份私有副本，
    成功且未超时后由运行时提交回 Session.state；超时/失败则丢弃。
    这样超时后仍在后台运行的线程只能改到自己的副本，不会与同一 turn 后续工具并发写同一个 dict。

    ledger 是当前 turn 的内存幂等账本（同 turn 多次调用共享），不落盘、不进入 session.state。
    """

    session_id: str
    user_id: str
    turn_id: str
    call_id: str
    state: dict[str, Any] = field(default_factory=dict)
    ledger: dict[str, Any] = field(default_factory=dict)


class Tool(ABC):
    """所有工具继承此类。execute 返回给 LLM 看的文本；业务失败请抛 ToolExecutionError。"""

    spec: ToolSpec

    def is_write_call(self, arguments: dict[str, Any]) -> bool:
        """本次调用是否属于「需要幂等账本保护」的写操作。

        默认：工具级声明 idempotent=False 即视为写操作。
        对于同时包含读写动作的复合工具（如 todo: add/complete 是写，list 是读），
        子类可以细化到操作级别，避免只读调用被账本缓存成陈旧结果。
        """
        return not self.spec.idempotent

    @abstractmethod
    def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> str:  # pragma: no cover
        raise NotImplementedError


def validate_schema(value: Any, schema: dict[str, Any], path: str = "arguments") -> list[str]:
    """极简 JSON Schema 校验器，支持本项目中用到的关键字。

    支持：type(object/string/integer/number/boolean/array/null)、required、properties、
    additionalProperties=false、enum、minimum/maximum、minLength/maxLength、
    minItems/maxItems、items。
    返回错误信息列表（空列表表示通过）。
    """
    errors: list[str] = []
    if not isinstance(schema, dict):
        return errors

    expected_type = schema.get("type")
    type_ok = True
    if expected_type == "object":
        if not isinstance(value, dict):
            return [f"{path} 必须是对象"]
        properties = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"缺少必填参数 '{key}'")
        for key, item in value.items():
            if key not in properties:
                if schema.get("additionalProperties") is False:
                    errors.append(f"不支持的参数 '{key}'")
                continue
            errors.extend(validate_schema(item, properties[key], f"{path}.{key}"))
    elif expected_type == "string":
        if not isinstance(value, str):
            type_ok = False
            errors.append(f"{path} 必须是字符串")
        else:
            if "minLength" in schema and len(value) < schema["minLength"]:
                errors.append(f"{path} 长度不能小于 {schema['minLength']}")
            if "maxLength" in schema and len(value) > schema["maxLength"]:
                errors.append(f"{path} 长度不能超过 {schema['maxLength']}")
            if "enum" in schema and value not in schema["enum"]:
                errors.append(f"{path} 必须是 {schema['enum']} 之一")
    elif expected_type == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            type_ok = False
            errors.append(f"{path} 必须是整数")
        else:
            errors.extend(_check_range(value, schema, path))
    elif expected_type == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            type_ok = False
            errors.append(f"{path} 必须是数字")
        else:
            errors.extend(_check_range(value, schema, path))
    elif expected_type == "boolean":
        if not isinstance(value, bool):
            type_ok = False
            errors.append(f"{path} 必须是布尔值")
    elif expected_type == "array":
        if not isinstance(value, list):
            type_ok = False
            errors.append(f"{path} 必须是数组")
        else:
            if "minItems" in schema and len(value) < schema["minItems"]:
                errors.append(f"{path} 元素个数不能少于 {schema['minItems']}")
            if "maxItems" in schema and len(value) > schema["maxItems"]:
                errors.append(f"{path} 元素个数不能超过 {schema['maxItems']}")
            item_schema = schema.get("items")
            if isinstance(item_schema, dict):
                for index, item in enumerate(value):
                    errors.extend(validate_schema(item, item_schema, f"{path}[{index}]"))
    elif expected_type == "null":
        if value is not None:
            type_ok = False
            errors.append(f"{path} 必须是 null")

    # 类型已经不匹配时不再追加 enum 错误，避免同一条参数报两遍（例如给 string 传了 int）
    if "enum" in schema and expected_type != "string" and type_ok and value not in schema["enum"]:
        errors.append(f"{path} 必须是 {schema['enum']} 之一")
    return errors


def _check_range(value: float, schema: dict[str, Any], path: str) -> list[str]:
    errors: list[str] = []
    if "minimum" in schema and value < schema["minimum"]:
        errors.append(f"{path} 不能小于 {schema['minimum']}")
    if "maximum" in schema and value > schema["maximum"]:
        errors.append(f"{path} 不能大于 {schema['maximum']}")
    return errors


def build_idempotency_key(session_id: str, turn_id: str, tool_name: str, arguments: dict[str, Any]) -> str:
    """确定性幂等键：同一 turn 内、同工具、同参数 → 同一个 key。

    注意：key 不包含随机 call_id / 时间戳，否则重试时无法命中；
    包含 turn_id 是为了允许用户在新的一轮里再次执行同样的写操作（例如再次添加同一条待办）。
    账本本身只在当前 turn 的内存中存在（turn 结束即丢弃），因此 key 不需要跨 turn 稳定，
    也不会随 session.state 持久化而无限增长。
    """
    canonical = json.dumps(arguments, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    raw = f"{session_id}|{turn_id}|{tool_name}|{canonical}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


class ToolRegistry:
    """工具注册表：注册、Schema 导出、统一执行。"""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    # ---------- 注册 ----------
    def register(self, tool: Tool) -> None:
        spec = getattr(tool, "spec", None)
        if not isinstance(spec, ToolSpec):
            raise ValueError("工具必须提供 ToolSpec 类型的 spec 属性")
        if not _NAME_RE.match(spec.name):
            raise ValueError(f"非法工具名 '{spec.name}'：需匹配 {_NAME_RE.pattern}")
        if not spec.description.strip():
            raise ValueError(f"工具 '{spec.name}' 缺少 description")
        if not isinstance(spec.parameters, dict) or spec.parameters.get("type") != "object":
            raise ValueError(f"工具 '{spec.name}' 的 parameters 必须是 type=object 的 JSON Schema")
        if spec.name in self._tools:
            raise ValueError(f"工具 '{spec.name}' 已注册，不能重复注册")
        self._tools[spec.name] = tool

    def names(self) -> list[str]:
        return list(self._tools)

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def specs(self) -> list[dict[str, Any]]:
        """导出给 LLM 的工具清单（按注册顺序）。"""
        return [
            {
                "name": tool.spec.name,
                "description": tool.spec.description,
                "parameters": tool.spec.parameters,
            }
            for tool in self._tools.values()
        ]

    # ---------- 执行 ----------
    @staticmethod
    def _execute_with_timeout(tool: Tool, arguments: dict[str, Any], ctx: ToolContext) -> Any:
        """在守护线程中执行工具并等待 timeout_s。

        超时抛 ToolTimeoutError（由 execute 转成 ToolResult(timed_out=True)）。
        说明：Python 无法安全强杀线程，超时后工作线程仍可能继续运行并完成副作用——
        这正是架构设计题里「超时进入 UNKNOWN、写操作必须靠幂等键/查询状态」的现实来源。
        """
        timeout = tool.spec.timeout_s
        if timeout is None or timeout <= 0:
            return tool.execute(arguments, ctx)

        box: list[tuple[str, Any]] = []
        done = threading.Event()

        def target() -> None:
            try:
                box.append(("ok", tool.execute(arguments, ctx)))
            except BaseException as exc:  # noqa: BLE001 - 原样传回调用线程
                box.append(("err", exc))
            finally:
                done.set()

        worker = threading.Thread(target=target, name=f"tool-{tool.spec.name}", daemon=True)
        worker.start()
        if not done.wait(timeout):
            raise ToolTimeoutError(f"工具 '{tool.spec.name}' 执行超时（超过 {timeout} 秒）")
        kind, payload = box[0]
        if kind == "ok":
            return payload
        raise payload

    def execute(self, name: str, arguments: Any, ctx: ToolContext) -> ToolResult:
        tool = self._tools.get(name)
        if tool is None:
            return ToolResult(
                ok=False,
                error=f"未知工具 '{name}'，可用工具: {', '.join(self.names()) or '无'}",
            )
        if not isinstance(arguments, dict):
            return ToolResult(ok=False, error="工具参数必须是一个 JSON 对象")

        errors = validate_schema(arguments, tool.spec.parameters)
        if errors:
            return ToolResult(ok=False, error="参数校验失败: " + "; ".join(errors))

        ledger: dict[str, Any] | None = None
        key = ""
        if tool.is_write_call(arguments):
            key = build_idempotency_key(ctx.session_id, ctx.turn_id, name, arguments)
            ledger = ctx.ledger
            cached = ledger.get(key)
            if isinstance(cached, dict) and "content" in cached:
                return ToolResult(ok=True, content=str(cached["content"]), deduped=True)

        try:
            content = self._execute_with_timeout(tool, arguments, ctx)
            if not isinstance(content, str):
                content = str(content)
        except ToolTimeoutError as exc:
            # 超时：结果未知（写操作可能已在后台线程完成），标记 timed_out 供上层/ trace 识别
            return ToolResult(ok=False, error=str(exc), timed_out=True)
        except ToolExecutionError as exc:
            return ToolResult(ok=False, error=str(exc))
        except Exception as exc:  # 工具内部未预期异常也不能打崩主循环
            return ToolResult(ok=False, error=f"工具内部错误: {type(exc).__name__}: {exc}")

        if ledger is not None:
            # 只缓存成功结果：失败（可能没产生副作用）允许重试；
            # 严格「超时后不重复写」需要后端幂等键兜底，见 docs/architecture.md
            ledger[key] = {"tool": name, "content": content}
        return ToolResult(ok=True, content=content)
