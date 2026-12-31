"""统一异常定义。

设计原则：
- 所有业务异常都继承 AgentError，方便调用方（CLI / 上层服务）统一兜底；
- 工具执行失败不会以异常形式穿透到主循环，而是被 ToolRegistry 转成 ToolResult(ok=False)；
- LLM 异常区分 retryable，主循环据此决定是否退避重试。
"""

from __future__ import annotations


class AgentError(Exception):
    """Agent 运行时所有可预期异常的基类。"""


class ToolNotFoundError(AgentError):
    """请求了未注册的工具。"""


class ToolValidationError(AgentError):
    """工具参数不符合 JSON Schema。"""


class ToolExecutionError(AgentError):
    """工具执行失败（业务错误 / 非法输入 / 依赖不可用等）。"""


class ToolTimeoutError(ToolExecutionError):
    """工具执行超时。注意：超时不代表没有产生副作用（见架构题 UNKNOWN 状态）。"""


class LLMError(AgentError):
    """LLM 调用失败。retryable 表示是否值得重试（网络错误 / 429 / 5xx 为 True）。"""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


class LLMParseError(AgentError):
    """LLM 输出不符合协议，无法解析为 JSON 动作。"""


class SessionError(AgentError):
    """会话相关错误基类。"""


class SessionNotFoundError(SessionError):
    """会话不存在，或不属于当前用户（统一按不存在处理，避免泄露他人会话是否存在）。"""


class SessionStorageError(SessionError):
    """会话持久化失败（磁盘 / 序列化错误）。"""


class ConfigurationError(AgentError):
    """配置缺失或非法（例如未设置 LLM 环境变量）。"""
