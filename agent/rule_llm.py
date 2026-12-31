"""离线演示用的规则桩模型（不联网、不调用任何真实 LLM）。

仅用于：没有配置 AGENT_LLM_API_KEY 时，依然可以完整体验「LLM 决策 → 工具调用 → 结果回填 → 最终回答」
的主循环与 session / context / trace 机制。配置了真实 LLM 后不会使用本类。
它按简单规则从最后一条用户消息里识别意图（支持一句话多个意图），输出与真实模型相同的 JSON 协议。
"""

from __future__ import annotations

import json
import re
from typing import Any

from .llm import LLMClient

_CITIES = ["北京", "上海", "广州", "厦门", "深圳", "杭州", "成都"]
_DOC_NAMES = ["agent_loop", "redis_notes", "python_async"]
_MATH_CHARS = set("0123456789+-*/().% ")


def _final(thought: str, answer: str) -> str:
    return json.dumps({"thought": thought, "final_answer": answer}, ensure_ascii=False)


class RuleBasedLLM(LLMClient):
    def chat(self, messages: list[dict[str, Any]]) -> str:
        if not messages:
            return _final("", "你好，我是一个最小可用的 Agent。")
        last = str(messages[-1].get("content", "")).strip()

        # 上一条是工具结果 → 把本轮所有工具结果整理成最终回答
        if last.startswith("[tool_result]"):
            results = self._current_tool_results(messages)
            return _final("根据工具返回的结果整理回答。", "\n".join(results) if results else "工具没有返回内容。")

        text = last
        calls: list[dict[str, Any]] = []
        for builder in (
            lambda: self._calculator_call(text),
            lambda: self._weather_call(text, messages),
            lambda: self._todo_call(text),
            lambda: self._docs_call(text),
            lambda: self._search_call(text),
        ):
            call = builder()
            if call is not None:
                calls.append(call)

        if calls:
            return json.dumps({"thought": "识别到需要调用工具。", "tool_calls": calls}, ensure_ascii=False)
        return _final("没有匹配到需要调用工具的意图，直接回复。", self._chat_reply(text))

    # ---------- 各意图识别（返回 {"name", "arguments"} 或 None） ----------
    def _calculator_call(self, text: str) -> dict[str, Any] | None:
        expression = self._extract_expression(text)
        if expression is None:
            return None
        return {"name": "calculator", "arguments": {"expression": expression}}

    def _weather_call(self, text: str, messages: list[dict[str, Any]]) -> dict[str, Any] | None:
        follow_up = ("那明天" in text) or ("那后天" in text) or ("明天呢" in text) or ("后天呢" in text)
        if "天气" not in text and not follow_up:
            return None
        city = next((c for c in _CITIES if c in text), None) or self._recent_city(messages) or "北京"
        day = "后天" if "后天" in text else ("明天" if "明天" in text else "今天")
        return {"name": "weather", "arguments": {"city": city, "day": day}}

    def _todo_call(self, text: str) -> dict[str, Any] | None:
        if not any(k in text for k in ("待办", "提醒我", "记个", "记一下")):
            return None
        if any(k in text for k in ("有哪些", "查看", "列出", "看看", "什么")) or text.rstrip("？?") in ("待办", "我的待办"):
            return {"name": "todo", "arguments": {"action": "list"}}
        if "完成" in text:
            match = re.search(r"\d+", text)
            if match:
                return {"name": "todo", "arguments": {"action": "complete", "index": int(match.group())}}
            return {"name": "todo", "arguments": {"action": "list"}}
        content = self._extract_todo_content(text)
        if content:
            return {"name": "todo", "arguments": {"action": "add", "content": content}}
        return {"name": "todo", "arguments": {"action": "list"}}

    def _docs_call(self, text: str) -> dict[str, Any] | None:
        if "文档" not in text or not ("读" in text or "看" in text):
            return None
        name = next((n for n in _DOC_NAMES if n in text), None)
        if name is None:
            match = re.search(r"[A-Za-z][A-Za-z0-9_\-]{2,}", text)
            name = match.group() if match else "agent_loop"
        return {"name": "read_docs", "arguments": {"name": name}}

    def _search_call(self, text: str) -> dict[str, Any] | None:
        for keyword in ("搜索", "搜一下", "查资料", "检索"):
            if keyword in text:
                query = text.split(keyword, 1)[1].strip(" ：:，。？?") or text
                return {"name": "search", "arguments": {"query": query[:100]}}
        return None

    # ---------- 辅助 ----------
    @staticmethod
    def _chat_reply(text: str) -> str:
        return (
            f"（离线演示模式）我收到了你的消息：「{text}」。"
            "当前未配置真实大模型 API，正在用规则桩演示 Agent 主循环；"
            "设置 AGENT_LLM_API_KEY 与 AGENT_LLM_MODEL 后即可接入真实 LLM。"
        )

    @staticmethod
    def _extract_expression(text: str) -> str | None:
        pure_math = bool(text) and all(ch in _MATH_CHARS for ch in text) and any(ch.isdigit() for ch in text)
        triggered = any(k in text for k in ("计算", "算一下", "算算", "等于多少", "帮我算"))
        if not (pure_math or triggered):
            return None
        expression = "".join(ch for ch in text if ch in _MATH_CHARS).strip()
        expression = re.sub(r"\s+", " ", expression)
        if not any(ch.isdigit() for ch in expression):
            return None
        if len(expression) < 3 and not any(op in expression for op in "+-*/"):
            return None
        return expression[:200]

    @staticmethod
    def _recent_city(messages: list[dict[str, Any]]) -> str | None:
        for message in reversed(messages):
            content = str(message.get("content", ""))
            for city in _CITIES:
                if city in content:
                    return city
        return None

    @staticmethod
    def _extract_todo_content(text: str) -> str | None:
        for sep in ("：", ":"):
            if sep in text:
                candidate = text.split(sep)[-1].strip(" 。！!？?")
                if candidate:
                    return candidate[:200]
        cleaned = text
        for phrase in ("顺便帮我", "帮我", "记个待办", "记一下", "记个", "添加待办", "提醒我", "待办", "请", "，"):
            cleaned = cleaned.replace(phrase, "")
        cleaned = cleaned.strip(" 。！!？?")
        return cleaned[:200] or None

    @staticmethod
    def _current_tool_results(messages: list[dict[str, Any]]) -> list[str]:
        # 找到本轮真正的用户输入（非工具结果、非协议纠错）
        start = len(messages) - 1
        for i in range(len(messages) - 1, -1, -1):
            content = str(messages[i].get("content", ""))
            if (
                messages[i].get("role") == "user"
                and not content.startswith("[tool_result]")
                and not content.startswith("[protocol_error]")
            ):
                start = i
                break
        results: list[str] = []
        for message in messages[start + 1 :]:
            content = str(message.get("content", ""))
            if content.startswith("[tool_result]"):
                lines = content.splitlines()
                body = "\n".join(lines[1:]).strip() if len(lines) > 1 else ""
                results.append(body or lines[0])
        return results
