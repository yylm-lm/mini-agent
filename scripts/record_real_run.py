"""用真实 LLM 跑一次固定场景，并把可复核的运行记录写入 docs/REAL_RUN.md。

为什么需要这个脚本：
- 单元测试全部使用 ScriptedLLM / mock，不联网；面试官会问「真实模型跑过没有、解析失败过几次、怎么修的」。
- 这个脚本把「真实多步工具调用 + 一次解析纠错」的实际 trace 落成 Markdown 记录，
  并且**不记录任何 API Key**（只记录 model 与 base_url）。

用法（在仓库根目录执行）：
    # 1) 先在本机 .env 或环境变量里配置自己的 Key（.env 已被 gitignore，不要提交）
    #    AGENT_LLM_BASE_URL=https://api.deepseek.com/v1
    #    AGENT_LLM_MODEL=deepseek-chat
    #    AGENT_LLM_API_KEY=你的 Key
    # 2) 运行（会真实调用模型并产生少量 token 费用）
    python scripts/record_real_run.py
    # 可选：指定输出文件
    python scripts/record_real_run.py --output docs/REAL_RUN.md
    # 离线自检：不联网，用本地桩模型验证报告生成逻辑（输出标记为 dry-run，不要提交）
    python scripts/record_real_run.py --dry-run --output /tmp/real_run_dry.md

注意：脚本默认会在第 1 次 LLM 调用时注入一段**非 JSON 文本**（模拟真实模型偶发不按协议输出），
用来验证「parse_error → 协议纠错提示 → 模型重答成功」这条链路；其余调用全部是真实模型返回。
"""

from __future__ import annotations

import argparse
import json
import platform
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.cli import load_dotenv  # noqa: E402
from agent.errors import ConfigurationError  # noqa: E402
from agent.factory import create_runtime  # noqa: E402
from agent.llm import LLMClient, OpenAICompatibleLLM, ScriptedLLM  # noqa: E402
from agent.loop import AgentConfig  # noqa: E402
from agent.session import SessionStore  # noqa: E402

SCENARIO = [
    "请帮我完成两件事：先计算 (12 + 8) * 3 的结果，再查询北京今天的天气，最后把两个结果一起告诉我。",
    "顺便帮我记一条待办：买牛奶，然后查看当前待办列表。",
]
INJECTED_TEXT = "好的，我先分析一下：用户需要计算 (12 + 8) * 3，然后查询北京今天的天气。"


class FaultInjectingLLM(LLMClient):
    """包装真实客户端：第 fail_on_call 次调用返回一段非 JSON 文本，其余调用透传给真实模型。

    只用于验证解析纠错链路，报告中会明确标注这是注入的一次模拟失败。
    """

    def __init__(self, inner: LLMClient, fail_on_call: int | None = 1) -> None:
        self.inner = inner
        self.model = getattr(inner, "model", type(inner).__name__)
        self.base_url = getattr(inner, "base_url", None)
        self.fail_on_call = fail_on_call
        self.calls = 0
        self.injected = 0

    def chat(self, messages: list[dict[str, Any]]) -> str:
        self.calls += 1
        if self.fail_on_call is not None and self.calls == self.fail_on_call:
            self.injected += 1
            return INJECTED_TEXT
        return self.inner.chat(messages)


def _clip(value: Any, limit: int = 300) -> str:
    text = str(value).replace("\n", "\\n").replace("|", "\\|")
    return text if len(text) <= limit else text[:limit] + "…"


def _md_cell(value: Any, limit: int = 120) -> str:
    return _clip(value, limit)


def _dry_run_inner() -> ScriptedLLM:
    """离线自检用的桩模型：按真实协议返回，模拟一次多步工具链。"""
    return ScriptedLLM(
        [
            {
                "thought": "先计算，再查天气。",
                "tool_calls": [
                    {"name": "calculator", "arguments": {"expression": "(12 + 8) * 3"}},
                    {"name": "weather", "arguments": {"city": "北京", "day": "今天"}},
                ],
            },
            {"thought": "两个结果都有了。", "final_answer": "(12 + 8) × 3 = 60；北京今天晴，8~18℃。"},
            {
                "thought": "先添加待办，再查看列表。",
                "tool_calls": [
                    {"name": "todo", "arguments": {"action": "add", "content": "买牛奶"}},
                    {"name": "todo", "arguments": {"action": "list"}},
                ],
            },
            {"thought": "待办已记录。", "final_answer": "已记下待办：买牛奶。"},
        ]
    )


def run_scenario(llm: LLMClient, *, dry_run: bool = False) -> dict[str, Any]:
    """在临时目录里跑完整场景，返回收集到的运行数据（不写任何报告文件）。"""
    tmp = tempfile.TemporaryDirectory()
    try:
        store = SessionStore(Path(tmp.name) / "sessions")
        runtime = create_runtime(
            llm,
            store=store,
            log_path=Path(tmp.name) / "trace.jsonl",
            agent_config=AgentConfig(max_steps=8),
        )
        session = store.create("alice", title="真实模型运行记录")
        turns: list[dict[str, Any]] = []
        for user_input in SCENARIO:
            result = runtime.run_turn(session, user_input)
            turns.append(
                {
                    "input": user_input,
                    "answer": result.answer,
                    "status": result.status,
                    "steps": result.steps,
                    "trace_id": result.trace_id,
                    "tool_events": [
                        {
                            "step": e.step,
                            "tool": e.tool,
                            "arguments": e.arguments,
                            "ok": e.ok,
                            "deduped": e.deduped,
                            "timed_out": e.timed_out,
                            "duration_ms": e.duration_ms,
                            "output": e.output,
                        }
                        for e in result.tool_events
                    ],
                }
            )
        events = [e.to_dict() for e in runtime.tracer.events]
        return {
            "dry_run": dry_run,
            "model": getattr(llm, "model", type(llm).__name__),
            "base_url": getattr(llm, "base_url", None),
            "python": platform.python_version(),
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "turns": turns,
            "events": events,
            "injected_failures": getattr(llm, "injected", 0),
            "injected_text": INJECTED_TEXT if getattr(llm, "injected", 0) else "",
            "llm_calls": sum(1 for e in events if e["event"] == "llm_returned"),
        }
    finally:
        tmp.cleanup()


def build_report(data: dict[str, Any]) -> str:
    events = data["events"]
    event_counts = Counter(e["event"] for e in events)
    parse_errors = [e for e in events if e["event"] == "parse_error"]
    llm_requests = [e for e in events if e["event"] == "llm_request"]
    llm_responses = [e for e in events if e["event"] == "llm_response"]
    tool_calls = [e for e in events if e["event"] == "tool_call"]
    tool_results = [e for e in events if e["event"] == "tool_result"]

    lines: list[str] = []
    lines.append("# 真实模型运行记录")
    lines.append("")
    if data["dry_run"]:
        lines.append("> **⚠️ 这是一次 dry-run 离线自检记录（桩模型），不是真实模型调用结果，请勿提交。**")
        lines.append("")
    lines.append("> 本文件由 `python scripts/record_real_run.py` 自动生成，内容来自本次运行的真实 trace；")
    lines.append("> 只记录 model / base_url / 事件，**不包含任何 API Key、Authorization 头或请求体**。")
    lines.append("")
    lines.append(f"- 生成时间：{data['timestamp']}")
    lines.append(f"- 模型：`{data['model']}` ｜ Base URL：`{data['base_url'] or '（本地桩，无网络）'}`")
    lines.append(f"- 运行环境：Python {data['python']}")
    injected_text = data.get("injected_text") or ""
    injected_errors = [
        e for e in parse_errors if injected_text and str(e.get("raw_preview", "")).startswith(injected_text[:20])
    ]
    real_errors = [e for e in parse_errors if e not in injected_errors]
    real_llm_calls = max(data["llm_calls"] - len(injected_errors), 0)
    lines.append(f"- 总 LLM 调用次数（llm_returned 事件）：{data['llm_calls']}（其中脚本注入模拟输出 {len(injected_errors)} 次）")
    lines.append(
        f"- 解析失败次数（parse_error 事件）：{len(parse_errors)}"
        f"（脚本注入模拟失败 {len(injected_errors)} 次，真实模型自然失败 {len(real_errors)} 次）"
    )
    if real_llm_calls:
        lines.append(
            f"- 真实模型解析失败率（本次小样本）：{len(real_errors)}/{real_llm_calls} ≈ {len(real_errors) / real_llm_calls:.1%}"
        )
    lines.append(f"- 工具调用次数：{len(tool_calls)}")
    lines.append("")
    lines.append("## 1. 运行场景与结果")
    lines.append("")
    lines.append("| 轮次 | 用户输入 | 状态 | steps | 工具调用 | 最终回答 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for index, turn in enumerate(data["turns"], start=1):
        tools = "、".join(f"`{e['tool']}`" for e in turn["tool_events"]) or "无"
        lines.append(
            f"| {index} | {_md_cell(turn['input'], 80)} | `{turn['status']}` | {turn['steps']} | "
            f"{tools} | {_md_cell(turn['answer'], 100)} |"
        )
    lines.append("")
    lines.append("## 2. 工具调用明细")
    lines.append("")
    lines.append("| # | step | 工具 | 参数 | 成功 | 耗时(ms) | 输出摘要 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for index, event in enumerate(tool_calls, start=1):
        call_id = event.get("call_id")
        matched = next((r for r in tool_results if r.get("call_id") == call_id), {})
        lines.append(
            f"| {index} | {event.get('step')} | `{event.get('tool')}` | "
            f"`{_md_cell(json.dumps(event.get('arguments', {}), ensure_ascii=False), 80)}` | "
            f"{matched.get('ok')} | {matched.get('duration_ms')} | {_md_cell(matched.get('output', ''), 80)} |"
        )
    if not tool_calls:
        lines.append("| - | - | - | - | - | - | 本次运行没有工具调用 |")
    lines.append("")
    lines.append("## 3. 解析纠错链路")
    lines.append("")
    if parse_errors:
        for error in parse_errors:
            tag = "脚本注入" if error in injected_errors else "真实模型自然失败"
            lines.append(
                f"- `parse_error`（step={error.get('step')}，{tag}）：{_clip(error.get('error'), 160)}；"
                f"原始输出开头：`{_clip(error.get('raw_preview'), 160)}`"
            )
            after = [
                r
                for r in llm_responses
                if r.get("trace_id") == error.get("trace_id")
                and r["ts"] >= error["ts"]
                and (r.get("step") or 0) > (error.get("step") or 0)
            ]
            if after:
                response = after[0]
                calls = response.get("tool_calls") or []
                names = "、".join(c.get("name", "?") for c in calls) or "（直接回答）"
                lines.append(
                    f"  - 纠错后的 `llm_response`（step={response.get('step')}）：action=`{response.get('action')}`，"
                    f"tool_calls={names}；raw_preview：`{_clip(response.get('raw_preview'), 180)}`"
                )
        recovered = sum(1 for t in data["turns"] if t["status"] == "completed")
        lines.append(
            f"- 结论：本次注入 {len(injected_errors)} 次非 JSON 输出，真实模型自然产生 {len(real_errors)} 次解析失败"
            f"（真实调用 {real_llm_calls} 次）；共 {len(parse_errors)} 次 parse_error 后均通过 `[protocol_error]` 纠错重答恢复，"
            f"最终状态：{', '.join(t['status'] for t in data['turns'])}（{recovered}/{len(data['turns'])} 轮 completed）。"
        )
    else:
        lines.append("- 本次运行没有发生解析失败。")
    lines.append("")
    lines.append("## 4. Trace 事件统计")
    lines.append("")
    lines.append("| 事件 | 次数 |")
    lines.append("| --- | --- |")
    for name in sorted(event_counts):
        lines.append(f"| `{name}` | {event_counts[name]} |")
    lines.append("")
    lines.append("## 5. Trace 关键事件摘录")
    lines.append("")
    lines.append("```json")
    keep = {"turn_start", "llm_request", "parse_error", "llm_response", "tool_call", "tool_result", "turn_end"}
    for event in events:
        if event["event"] in keep:
            lines.append(json.dumps(event, ensure_ascii=False))
    lines.append("```")
    lines.append("")
    lines.append("## 6. 说明与边界")
    lines.append("")
    lines.append(
        f"- 多步工具调用与解析纠错均来自上面的真实 trace；其中 {len(injected_errors)} 次解析失败由脚本注入模拟，"
        f"另有 {len(real_errors)} 次为真实模型自然产生（本次样本很小，失败率仅供直观参考；要统计稳定失败率需不注入多次运行）。"
    )
    lines.append("- 真实模型自然失败时可能直接输出自然语言而不是 JSON，运行时会回显其输出开头并要求重答；")
    lines.append("  某些模型在重答时还会把 `[protocol_error]` 提示原文附在 JSON 之后，解析器按平衡括号扫描只取第一个合法 JSON 对象，因此仍能正确解析。")
    lines.append("- 真实模型输出受随机性影响，工具调用可能是单次多工具或分多步完成，本记录如实反映本次运行。")
    lines.append("- 报告中不含任何密钥；API Key 只从本机环境变量 / `.env` 读取。")
    lines.append("")
    report = "\n".join(lines)
    # 防御性检查：确保报告里没有配置的 Key
    import os

    key = (os.environ.get("AGENT_LLM_API_KEY") or "").strip()
    if key and key in report:
        raise RuntimeError("报告中检测到 API Key，已中止写入")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="用真实 LLM 跑固定场景并生成 docs/REAL_RUN.md")
    parser.add_argument("--output", default=str(ROOT / "docs" / "REAL_RUN.md"), help="输出 Markdown 路径")
    parser.add_argument("--dry-run", action="store_true", help="不联网，用本地桩模型自检报告生成")
    parser.add_argument(
        "--no-fault-injection",
        action="store_true",
        help="不注入模拟解析失败（默认第 1 次调用返回非 JSON 文本，用于验证纠错链路）",
    )
    args = parser.parse_args(argv)

    load_dotenv()
    if args.dry_run:
        inner: LLMClient = _dry_run_inner()
    else:
        try:
            inner = OpenAICompatibleLLM.from_env()
        except ConfigurationError as exc:
            print(f"[配置缺失] {exc}", file=sys.stderr)
            print("请在本机 .env 或环境变量中配置 AGENT_LLM_API_KEY / AGENT_LLM_MODEL 后重试。", file=sys.stderr)
            return 2

    llm = FaultInjectingLLM(inner, fail_on_call=None if args.no_fault_injection else 1)
    data = run_scenario(llm, dry_run=args.dry_run)
    report = build_report(data)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(report, encoding="utf-8")
    print(f"已写入 {output}")
    print(
        f"model={data['model']} base_url={data['base_url']} llm_calls={data['llm_calls']} "
        f"parse_errors={sum(1 for e in data['events'] if e['event'] == 'parse_error')} "
        f"tool_calls={sum(1 for e in data['events'] if e['event'] == 'tool_call')} "
        f"statuses={[t['status'] for t in data['turns']]}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
