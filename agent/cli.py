"""命令行入口：交互式 REPL + 离线演示（--demo）。

用法：
    python -m agent                 # 有 AGENT_LLM_API_KEY 用真实 LLM，否则用离线规则桩
    python -m agent --demo          # 脚本化演示：calculator / weather + todo / todo list
    python -m agent --session sess_xxx --user alice --show-trace
    python -m agent --store sqlite  # 使用 SQLite 会话库（默认 JSON 文件存储）
    python -m agent --llm-summary   # 接入真实 LLM 时，用 LLM 生成上下文压缩摘要
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from .context import LLMSummarizer
from .errors import AgentError, ConfigurationError
from .factory import PROJECT_ROOT, create_runtime
from .llm import OpenAICompatibleLLM, ScriptedLLM
from .loop import AgentConfig, AgentRuntime, TurnResult
from .rule_llm import RuleBasedLLM
from .session import Session, SessionStore
from .sqlite_store import SQLiteSessionStore


def load_dotenv(path: str | os.PathLike[str] | None = None) -> dict[str, str]:
    """极简 .env 加载器：仅补齐尚未设置的环境变量，已存在的环境变量优先。

    .env 已被 .gitignore 忽略；仓库里只有不含密钥的 .env.example。
    """
    from pathlib import Path

    file_path = Path(path) if path is not None else PROJECT_ROOT / ".env"
    loaded: dict[str, str] = {}
    if not file_path.is_file():
        return loaded
    try:
        lines = file_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return loaded
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if not key or key in os.environ:
            continue
        os.environ[key] = value
        loaded[key] = value
    return loaded

DEMO_SCRIPT: list[dict[str, Any]] = [
    {
        "thought": "用户要求计算 (12 + 8) * 3，调用 calculator。",
        "tool_calls": [{"name": "calculator", "arguments": {"expression": "(12 + 8) * 3"}}],
    },
    {"thought": "计算结果是 60，直接回答。", "final_answer": "(12 + 8) × 3 = 60。"},
    {
        "thought": "需要查询北京今天的天气，并添加一条待办，两个工具可以一次调用。",
        "tool_calls": [
            {"name": "weather", "arguments": {"city": "北京", "day": "今天"}},
            {"name": "todo", "arguments": {"action": "add", "content": "买牛奶"}},
        ],
    },
    {
        "thought": "已拿到天气和待办添加结果，整理成最终回答。",
        "final_answer": "北京今天晴，8~18℃，西北风 3 级；已帮你记下待办：买牛奶。",
    },
    {
        "thought": "用户想查看待办列表，调用 todo list。",
        "tool_calls": [{"name": "todo", "arguments": {"action": "list"}}],
    },
    {
        "thought": "待办列表里有 1 条未完成事项。",
        "final_answer": "你当前有 1 条待办：1. [ ] 买牛奶。",
    },
]

DEMO_INPUTS = [
    "帮我算一下 (12 + 8) * 3 等于多少？",
    "北京今天天气怎么样？顺便帮我记个待办：买牛奶",
    "我有哪些待办？",
]


def _print_turn(result: TurnResult, show_trace: bool = False) -> None:
    for event in result.tool_events:
        mark = "✓" if event.ok else "✗"
        extra = "（幂等命中，未重复执行）" if event.deduped else ""
        print(f"  [工具] {mark} {event.tool}({json.dumps(event.arguments, ensure_ascii=False)}){extra}")
    print(f"Agent> {result.answer}")
    if not result.ok:
        print(f"  [状态] {result.status}（steps={result.steps}, trace={result.trace_id}）")
    if show_trace:
        print(f"  [trace] {result.trace_id} steps={result.steps} status={result.status}")


def _run_demo(runtime: AgentRuntime, store: SessionStore, user_id: str, show_trace: bool) -> None:
    session = store.create(user_id, title="离线 Demo")
    print(f"=== 离线 Demo（session={session.id}，脚本化桩模型，不访问网络）===")
    for text in DEMO_INPUTS:
        print(f"\n用户> {text}")
        result = runtime.run_turn(session, text)
        _print_turn(result, show_trace)
    print(f"\n会话已保存：{session.id}；可用 --session {session.id} --user {user_id} 继续对话。")
    if show_trace:
        print("\n=== 最近一次 turn 的 trace 事件 ===")
        last_trace = runtime.tracer.events[-1].trace_id
        for event in runtime.tracer.events_for_trace(last_trace):
            print(" ", json.dumps(event.to_dict(), ensure_ascii=False)[:220])


def _print_help() -> None:
    print(
        "可用命令：\n"
        "  /new [标题]      新建会话（新窗口）\n"
        "  /sessions        列出当前用户的全部会话\n"
        "  /switch <id>     切换到指定会话\n"
        "  /history         查看当前会话历史消息\n"
        "  /state           查看当前会话状态（待办等）\n"
        "  /trace           查看上一次回答的 trace 事件\n"
        "  /help            显示帮助\n"
        "  /quit            退出"
    )


def _repl(runtime: AgentRuntime, store: SessionStore, session: Session, user_id: str, show_trace: bool) -> None:
    print(f"已进入会话 {session.id}（{session.title}），用户 {user_id}。输入 /help 查看命令。")
    last_trace_id: str | None = None
    while True:
        try:
            text = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n再见。")
            return
        if not text:
            continue
        if text in ("/quit", "/exit"):
            print("再见。")
            return
        if text == "/help":
            _print_help()
            continue
        if text.startswith("/new"):
            title = text[4:].strip() or "新会话"
            session = store.create(user_id, title=title)
            print(f"已新建并切换到会话 {session.id}（{session.title}）")
            continue
        if text == "/sessions":
            metas = store.list(user_id)
            if not metas:
                print("暂无会话。")
            for meta in metas:
                current = " *" if meta.id == session.id else ""
                print(f"  {meta.id}  {meta.title}  ({meta.message_count} 条消息, 更新于 {meta.updated_at}){current}")
            continue
        if text.startswith("/switch"):
            target = text[7:].strip()
            try:
                session = store.get(user_id, target)
                print(f"已切换到会话 {session.id}（{session.title}）")
            except AgentError as exc:
                print(f"切换失败：{exc}")
            continue
        if text == "/history":
            if not session.messages:
                print("当前会话还没有历史消息。")
            for message in session.messages:
                preview = message.content.replace("\n", " ")[:80]
                if message.role == "assistant" and message.tool_calls:
                    preview = "调用工具 " + ", ".join(c.name for c in message.tool_calls)
                print(f"  [{message.role}] {preview}")
            continue
        if text == "/state":
            state = {k: v for k, v in session.state.items() if not k.startswith("_")}
            print(json.dumps(state, ensure_ascii=False, indent=2))
            continue
        if text == "/trace":
            if last_trace_id is None:
                print("还没有可查看的 trace。")
            else:
                for event in runtime.tracer.events_for_trace(last_trace_id):
                    print(" ", json.dumps(event.to_dict(), ensure_ascii=False)[:220])
            continue
        if text.startswith("/"):
            print("未知命令，输入 /help 查看帮助。")
            continue

        try:
            result = runtime.run_turn(session, text)
        except AgentError as exc:
            print(f"处理失败：{exc}")
            continue
        last_trace_id = result.trace_id
        _print_turn(result, show_trace)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m agent", description="最小可用 Agent（从零实现）")
    parser.add_argument("--user", default="demo", help="用户 ID（不同用户会话互相隔离）")
    parser.add_argument("--session", default=None, help="继续指定会话 ID；不传则新建会话")
    parser.add_argument("--demo", action="store_true", help="运行脚本化离线演示（不访问网络）")
    parser.add_argument("--show-trace", action="store_true", help="打印工具调用 trace 摘要")
    parser.add_argument(
        "--store",
        choices=["json", "sqlite"],
        default="json",
        help="会话存储后端：json（默认，文件）或 sqlite（单文件数据库，WAL + 事务）",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="会话存储位置：json 为目录（默认 data/sessions），sqlite 为数据库文件（默认 data/agent.db）",
    )
    parser.add_argument("--log-file", default=None, help="trace JSONL 日志路径（默认 logs/trace.jsonl）")
    parser.add_argument("--max-steps", type=int, default=8, help="单个 turn 最大循环步数（默认 8）")
    parser.add_argument(
        "--llm-summary",
        action="store_true",
        help="接入真实 LLM 时，用 LLM 生成上下文压缩摘要（默认确定性抽取式摘要；失败自动回退）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    load_dotenv()

    if args.demo:
        llm = ScriptedLLM(DEMO_SCRIPT)
    elif os.environ.get("AGENT_LLM_API_KEY") and os.environ.get("AGENT_LLM_MODEL"):
        try:
            llm = OpenAICompatibleLLM.from_env()
        except ConfigurationError as exc:
            print(f"配置错误：{exc}", file=sys.stderr)
            return 2
        print(f"[LLM] 使用 OpenAI 兼容接口：model={llm.model} base_url={llm.base_url}")
    else:
        print("[提示] 未检测到 AGENT_LLM_API_KEY / AGENT_LLM_MODEL，使用离线规则桩模型（仅用于演示主循环）。")
        llm = RuleBasedLLM()

    summarizer = None
    if args.llm_summary:
        if isinstance(llm, OpenAICompatibleLLM):
            summarizer = LLMSummarizer(llm)
        else:
            print("[提示] --llm-summary 仅在接入真实 LLM 时生效，当前继续使用确定性抽取式摘要。")

    if args.store == "sqlite":
        db_path = Path(args.data_dir) if args.data_dir else PROJECT_ROOT / "data" / "agent.db"
        store: SessionStore | SQLiteSessionStore = SQLiteSessionStore(db_path)
    else:
        sessions_dir = Path(args.data_dir) if args.data_dir else PROJECT_ROOT / "data" / "sessions"
        store = SessionStore(sessions_dir)

    runtime = create_runtime(
        llm,
        store=store,
        log_path=args.log_file,
        agent_config=AgentConfig(max_steps=args.max_steps),
        summarizer=summarizer,
        echo_trace=args.show_trace,
    )

    try:
        if args.demo:
            _run_demo(runtime, runtime.store, args.user, args.show_trace)
            return 0
        if args.session:
            session = runtime.store.get(args.user, args.session)
        else:
            session = runtime.store.create(args.user)
    except AgentError as exc:
        print(f"启动失败：{exc}", file=sys.stderr)
        return 1

    _repl(runtime, runtime.store, session, args.user, args.show_trace)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
