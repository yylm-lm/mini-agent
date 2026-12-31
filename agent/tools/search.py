"""search：mock 知识库检索工具（无需外部依赖）。

实现一个很小的关键词打分检索：英文/数字按词切分，中文按 bigram 切分，
标题命中 3 分、标签命中 2 分、正文命中 1 分，按总分取 top_k。
"""

from __future__ import annotations

import re
from typing import Any

from .base import Tool, ToolContext, ToolSpec

_ASCII_RE = re.compile(r"[a-z0-9_]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")

_CORPUS: list[dict[str, Any]] = [
    {
        "id": "doc-agent-loop",
        "title": "Agent 的基本循环",
        "tags": ["agent", "loop", "工具", "思考"],
        "content": (
            "一个最小 Agent 的主循环包含四步：接收用户输入、判断直接回复还是调用工具、"
            "执行工具、根据工具结果决定继续循环还是返回最终答案。"
            "循环必须有最大步数限制，避免模型陷入无限调用。"
        ),
    },
    {
        "id": "doc-redis",
        "title": "Redis 缓存与限流",
        "tags": ["redis", "缓存", "限流", "后端"],
        "content": (
            "Redis 常用于缓存、分布式锁、滑动窗口限流与会话存储。"
            "滑动窗口限流可以用 ZSET 按时间戳记录请求，或者用 Lua 脚本保证原子性。"
        ),
    },
    {
        "id": "doc-rag",
        "title": "RAG 与向量检索",
        "tags": ["rag", "向量", "检索", "embedding"],
        "content": (
            "RAG 通过检索外部知识来增强大模型回答，常见流程是文档切分、向量化、"
            "召回 top-k 片段再拼进上下文。检索质量决定了生成质量的上限。"
        ),
    },
    {
        "id": "doc-context",
        "title": "上下文窗口与压缩",
        "tags": ["context", "压缩", "摘要", "token"],
        "content": (
            "上下文窗口有限，长对话需要压缩：可以保留最近若干轮原文，"
            "把更早的轮次摘要成短文本放在系统提示中，同时用状态快照保存关键事实。"
        ),
    },
    {
        "id": "doc-idempotency",
        "title": "幂等性与重试",
        "tags": ["幂等", "重试", "idempotency", "分布式"],
        "content": (
            "幂等性保证同一操作执行多次与执行一次效果相同。"
            "常见做法是客户端生成幂等键，服务端用唯一约束或 SETNX 记录执行结果，"
            "超时后先查询状态再决定是否重试，避免重复下单等副作用。"
        ),
    },
    {
        "id": "doc-python-asyncio",
        "title": "Python asyncio 入门",
        "tags": ["python", "asyncio", "并发", "协程"],
        "content": (
            "asyncio 通过事件循环调度协程，适合 IO 密集型任务。"
            "使用 asyncio.gather 并发执行多个协程，注意不要在协程里调用阻塞函数。"
        ),
    },
]


def tokenize(text: str) -> list[str]:
    lowered = text.lower()
    tokens: list[str] = _ASCII_RE.findall(lowered)
    for segment in _CJK_RE.findall(lowered):
        if len(segment) == 1:
            tokens.append(segment)
        else:
            tokens.extend(segment[i : i + 2] for i in range(len(segment) - 1))
    return tokens


class SearchTool(Tool):
    spec = ToolSpec(
        name="search",
        description=(
            "在本地 mock 知识库中检索资料（模拟搜索引擎）。输入关键词，返回最相关的若干条结果。"
            "适合查询技术概念，例如 'Redis 限流'、'幂等性'、'RAG'。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "检索关键词",
                    "minLength": 1,
                    "maxLength": 100,
                },
                "top_k": {
                    "type": "integer",
                    "description": "返回条数，默认 3，范围 1~5",
                    "minimum": 1,
                    "maximum": 5,
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        idempotent=True,
    )

    def __init__(self, corpus: list[dict[str, Any]] | None = None) -> None:
        self._corpus = corpus if corpus is not None else _CORPUS

    def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> str:
        query = arguments["query"].strip()
        top_k = int(arguments.get("top_k", 3))
        query_tokens = tokenize(query)
        if not query_tokens:
            return f"未找到与「{query}」相关的资料，请尝试换一个关键词。"

        scored: list[tuple[int, int, dict[str, Any]]] = []
        for index, item in enumerate(self._corpus):
            title = item["title"].lower()
            tags = [str(t).lower() for t in item.get("tags", [])]
            content = item["content"].lower()
            score = 0
            for token in set(query_tokens):
                if token in title:
                    score += 3
                if any(token in tag or tag in token for tag in tags):
                    score += 2
                if token in content:
                    score += 1
            if score > 0:
                scored.append((score, -index, item))

        if not scored:
            return f"未找到与「{query}」相关的资料，请尝试换一个关键词。"

        scored.sort(reverse=True)
        lines = [f"共找到 {len(scored)} 条与「{query}」相关的结果（展示前 {min(top_k, len(scored))} 条）："]
        for rank, (score, _, item) in enumerate(scored[:top_k], start=1):
            snippet = item["content"]
            if len(snippet) > 120:
                snippet = snippet[:120] + "…"
            lines.append(f"{rank}. 《{item['title']}》（相关度 {score}）\n   {snippet}")
        return "\n".join(lines)
