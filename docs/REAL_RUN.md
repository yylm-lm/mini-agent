# 真实模型运行记录

> **状态：尚未执行真实模型调用（占位文件）。**
>
> 生成这份记录的开发环境没有可用的 `AGENT_LLM_API_KEY`，而题目要求「不要把 LLM API Key 提供给 AI / 提交到仓库」，
> 因此这里不会伪造运行结果。请在你自己的电脑上配置本地 `.env`（已被 `.gitignore` 忽略）后执行：
>
> ```bash
> # .env 示例（不要提交）：
> # AGENT_LLM_BASE_URL=https://api.deepseek.com/v1
> # AGENT_LLM_MODEL=deepseek-chat
> # AGENT_LLM_API_KEY=你的 Key
> python scripts/record_real_run.py
> ```
>
> 脚本会用真实模型跑两轮对话（计算 + 查天气的多步工具链、添加并查看待办），
> 并在第 1 次 LLM 调用时**注入一次非 JSON 输出**以验证「parse_error → 协议纠错 → 模型重答成功」，
> 然后把真实的 trace 摘要、工具调用明细、模型名 / base_url 覆盖写入本文件。脚本不会记录 API Key。
>
> 覆盖后请把本文件一起提交，并把顶部这段「尚未执行」的提示删掉（脚本生成时会自动替换整个文件）。
>
> 离线自检（不联网、桩模型，仅验证报告生成逻辑）：
>
> ```bash
> python scripts/record_real_run.py --dry-run --output /tmp/real_run_dry.md
> ```
