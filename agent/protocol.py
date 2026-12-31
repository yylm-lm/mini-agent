"""LLM 输出协议与解析逻辑。

我们不依赖任何框架 / 原生 function calling，而是让模型输出一个 JSON 对象：

    调用工具:
    {"thought": "先算一下", "tool_calls": [{"name": "calculator", "arguments": {"expression": "1+2"}}]}

    直接回答:
    {"thought": "已经知道答案", "final_answer": "结果是 3"}

解析器需要尽可能鲁棒：
1. 支持 <think>...</think> 包裹的思考过程（推理模型常见格式）；
2. 支持 ```json 代码块、JSON 前后夹杂解释文字；
3. arguments 允许是 JSON 字符串（部分模型会二次编码）；
4. 任何无法解析的情况抛 LLMParseError，由运行时决定是让模型重答还是降级回复。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterator

from .errors import LLMParseError
from .models import ToolCall

_THINK_RE = re.compile(r"<think>(.*?)</think>", re.IGNORECASE | re.DOTALL)
_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.DOTALL)


@dataclass
class LLMResponse:
    """一次 LLM 输出解析后的结构化结果。"""

    thought: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    final_answer: str | None = None

    @property
    def action(self) -> str:
        # 同时给出 tool_calls 与 final_answer 时，以工具调用优先（模型可能误输出多余字段）
        return "tool" if self.tool_calls else "final"


def _iter_balanced_objects(text: str) -> Iterator[str]:
    """从文本中依次找出所有括号配平的 {...} 片段（正确处理字符串与转义）。

    对每一个 '{' 位置独立尝试配平，而不是从第一个 '{' 失败后直接放弃：
    模型输出里可能先出现孤立的花括号（例如解释文字 "用 { 表示对象"），
    如果只从第一个 '{' 扫描到文本末尾都不配平就 return，会漏掉后面真正的 JSON。
    只做扫描，不保证是合法 JSON；调用方逐个尝试 json.loads。
    """
    n = len(text)
    for start, ch in enumerate(text):
        if ch != "{":
            continue
        depth = 0
        in_string = False
        escaped = False
        end = -1
        for i in range(start, n):
            current = text[i]
            if in_string:
                if escaped:
                    escaped = False
                elif current == "\\":
                    escaped = True
                elif current == '"':
                    in_string = False
                continue
            if current == '"':
                in_string = True
            elif current == "{":
                depth += 1
            elif current == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        if end != -1:
            yield text[start : end + 1]


def _load_json_object(text: str) -> dict[str, Any]:
    """从模型原始输出里提取第一个合法的 JSON 对象。"""
    candidates: list[str] = []
    stripped = text.strip()
    if stripped:
        candidates.append(stripped)
    candidates.extend(m.group(1).strip() for m in _FENCE_RE.finditer(text))
    candidates.extend(_iter_balanced_objects(text))

    seen: set[str] = set()
    parsed_non_dict = False
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        try:
            data = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            return data
        parsed_non_dict = True

    if parsed_non_dict:
        raise LLMParseError("顶层必须是 JSON 对象（{...}），而不是数组或其他类型")
    raise LLMParseError("输出中未找到合法的 JSON 对象")


def _extract_tool_calls(data: dict[str, Any]) -> list[ToolCall]:
    raw_calls = data.get("tool_calls")
    if raw_calls is None:
        raw_calls = data.get("tool_call")
    if raw_calls is None:
        return []
    if isinstance(raw_calls, dict):
        raw_calls = [raw_calls]
    if not isinstance(raw_calls, list):
        raise LLMParseError("tool_calls 必须是数组")

    calls: list[ToolCall] = []
    for index, item in enumerate(raw_calls, start=1):
        if not isinstance(item, dict):
            raise LLMParseError(f"第 {index} 个工具调用必须是对象")
        name = item.get("name") or item.get("tool")
        if not isinstance(name, str) or not name.strip():
            raise LLMParseError(f"第 {index} 个工具调用缺少 name")
        name = name.strip()

        arguments: Any = item.get("arguments", item.get("args", {}))
        if arguments is None:
            arguments = {}
        if isinstance(arguments, str):
            # 部分模型会把 arguments 再序列化成字符串，这里兼容一层
            try:
                arguments = json.loads(arguments) if arguments.strip() else {}
            except json.JSONDecodeError as exc:
                raise LLMParseError(f"工具 '{name}' 的 arguments 不是合法 JSON: {exc}") from exc
        if not isinstance(arguments, dict):
            raise LLMParseError(f"工具 '{name}' 的 arguments 必须是 JSON 对象")

        call_id = item.get("id")
        calls.append(
            ToolCall(
                name=name,
                arguments=arguments,
                id=str(call_id) if call_id else "",
            )
        )
    return calls


def parse_llm_output(raw: str) -> LLMResponse:
    """解析模型原始输出为 LLMResponse；失败抛 LLMParseError。"""
    if not isinstance(raw, str) or not raw.strip():
        raise LLMParseError("模型输出为空")

    text = raw.strip()
    think_tag = ""
    match = _THINK_RE.search(text)
    if match:
        think_tag = match.group(1).strip()
        text = _THINK_RE.sub("", text).strip()

    data = _load_json_object(text)

    thought = data.get("thought")
    if thought is not None and not isinstance(thought, str):
        thought = str(thought)
    thought = (thought or "").strip() or think_tag

    tool_calls = _extract_tool_calls(data)

    final_answer: str | None = None
    for key in ("final_answer", "answer", "final"):
        if key in data and data[key] is not None:
            value = data[key]
            final_answer = value if isinstance(value, str) else str(value)
            break

    if not tool_calls:
        if final_answer is None:
            raise LLMParseError("输出既没有 tool_calls 也没有 final_answer")
        if not final_answer.strip():
            raise LLMParseError("final_answer 不能为空")
        final_answer = final_answer.strip()
    else:
        # 工具调用优先；此时不把 final_answer 当作最终答案
        final_answer = None

    return LLMResponse(thought=thought, tool_calls=tool_calls, final_answer=final_answer)
