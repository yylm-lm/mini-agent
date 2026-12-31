"""LLM 客户端抽象与实现。

- LLMClient：抽象接口，chat(messages) -> 模型原始文本；
- OpenAICompatibleLLM：兼容 OpenAI / DeepSeek / 通义等 /chat/completions 接口，仅用标准库 urllib；
  API Key 只从环境变量读取，代码与仓库中不包含任何密钥；
- ScriptedLLM / MockLLM：测试与离线演示用的脚本化桩模型，不发起任何网络请求。
"""

from __future__ import annotations

import json
import os
import socket
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from typing import Any, Callable, Iterable

from .errors import ConfigurationError, LLMError

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_TIMEOUT_S = 60.0


class LLMClient(ABC):
    """LLM 客户端接口。实现方只需返回模型输出的原始文本。"""

    @abstractmethod
    def chat(self, messages: list[dict[str, Any]]) -> str:  # pragma: no cover
        raise NotImplementedError


class OpenAICompatibleLLM(LLMClient):
    """OpenAI Chat Completions 兼容客户端。

    环境变量：
      AGENT_LLM_BASE_URL  例如 https://api.deepseek.com/v1（默认 https://api.openai.com/v1）
      AGENT_LLM_API_KEY   必填，只存在本地环境变量 / .env（已被 .gitignore 忽略）
      AGENT_LLM_MODEL     必填，例如 deepseek-chat / gpt-4o-mini / qwen-plus
      AGENT_LLM_TIMEOUT   可选，秒，默认 60
    """

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT_S,
        temperature: float = 0.2,
        max_tokens: int = 1024,
    ) -> None:
        if not api_key:
            raise ConfigurationError("缺少 AGENT_LLM_API_KEY")
        if not model:
            raise ConfigurationError("缺少 AGENT_LLM_MODEL")
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.temperature = temperature
        self.max_tokens = max_tokens

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "OpenAICompatibleLLM":
        source = os.environ if env is None else env
        api_key = (source.get("AGENT_LLM_API_KEY") or "").strip()
        model = (source.get("AGENT_LLM_MODEL") or "").strip()
        base_url = (source.get("AGENT_LLM_BASE_URL") or DEFAULT_BASE_URL).strip()
        if not api_key or not model:
            raise ConfigurationError(
                "未配置 LLM：请设置环境变量 AGENT_LLM_API_KEY 与 AGENT_LLM_MODEL"
                "（可选 AGENT_LLM_BASE_URL，参考 .env.example）。"
            )
        try:
            timeout = float(source.get("AGENT_LLM_TIMEOUT", DEFAULT_TIMEOUT_S))
        except ValueError:
            timeout = DEFAULT_TIMEOUT_S
        return cls(api_key=api_key, model=model, base_url=base_url, timeout=timeout)

    def _endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    def chat(self, messages: list[dict[str, Any]]) -> str:
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        request = urllib.request.Request(
            self._endpoint(),
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:  # noqa: BLE001 - 读错误体失败不影响主错误
                pass
            retryable = exc.code in (408, 409, 425, 429) or exc.code >= 500
            raise LLMError(f"LLM 接口返回 HTTP {exc.code}: {detail}", retryable=retryable) from exc
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as exc:
            raise LLMError(f"LLM 请求网络异常: {exc}", retryable=True) from exc

        try:
            data = json.loads(body)
            message = data["choices"][0]["message"]
            content = message.get("content")
            reasoning = message.get("reasoning_content")
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"LLM 响应格式异常: {body[:200]}", retryable=True) from exc

        if isinstance(content, list):
            # 部分兼容接口返回分段 content: [{"type": "text", "text": "..."}]
            content = "".join(
                str(part.get("text", "")) for part in content if isinstance(part, dict)
            )
        if not isinstance(content, str) or not content.strip():
            raise LLMError("LLM 返回了空内容", retryable=True)
        # 推理模型（如 deepseek-reasoner）会把思考过程放在 reasoning_content，
        # 这里统一包装成 <think>...</think>，由 protocol.parse_llm_output 提取为 thought
        if isinstance(reasoning, str) and reasoning.strip():
            return f"<think>{reasoning.strip()}</think>\n{content}"
        return content


class ScriptedLLM(LLMClient):
    """脚本化桩模型：按顺序返回预设输出，并记录每次收到的 messages，便于测试与离线 demo。

    预设项可以是 str、dict（自动 json.dumps）或 callable(messages) -> str。
    """

    def __init__(self, script: Iterable[str | dict[str, Any] | Callable[[list[dict[str, Any]]], str]]) -> None:
        self._script: list[str | dict[str, Any] | Callable[[list[dict[str, Any]]], str]] = list(script)
        self.calls: list[list[dict[str, Any]]] = []

    def chat(self, messages: list[dict[str, Any]]) -> str:
        # 记录深拷贝，避免后续上下文构建修改影响断言
        self.calls.append(json.loads(json.dumps(messages, ensure_ascii=False)))
        if not self._script:
            raise LLMError("ScriptedLLM 脚本已耗尽", retryable=False)
        item = self._script.pop(0)
        if callable(item):
            return item(messages)
        if isinstance(item, dict):
            return json.dumps(item, ensure_ascii=False)
        return str(item)

    @property
    def remaining(self) -> int:
        return len(self._script)


class MockLLM(ScriptedLLM):
    """ScriptedLLM 的别名，语义上表示「测试用 mock 模型」。"""
