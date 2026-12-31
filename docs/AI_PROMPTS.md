# AI Prompt 与问题解决记录

## 0. 使用原则

- **AI 用于辅助思考与铺量，不替代判断**：用 AI 拆解题目、列边界用例、审查代码、生成文档初稿；核心设计（主循环状态机、memory 放置方式、幂等边界、压缩策略）自己拍板并逐行核对。
- **不向 AI 提供任何真实 LLM API Key**，代码、`.env.example`、测试、日志、trace 中均不出现密钥；所有测试使用 `ScriptedLLM` / `mock`，不联网。
- **AI 生成的每一段代码都要能讲清为什么**：本仓库每个模块的注释都记录了设计理由与取舍，面试时可逐行展开。

---

## 1. 关键 Prompt 记录

### Prompt 1：题目拆解与验收清单

> 把这份后端 Agent 笔试题拆成可验收的功能点、隐藏考察点和评分风险点。重点标出「面试会一行行过代码细节」可能追问的地方（比如解析容错、压缩边界、异常分支），并给出每个功能点的最小可验证方式。

用途：把题目里「要求 1/2/3、工具相关、session 管理、context 有效管理、额外要求」转成 README 第 2 节的需求对照表和测试矩阵；识别出「最大轮次限制」「memory 召回时机与放置方式」「不泄露 LLM API」等容易被忽略的硬性要求。

### Prompt 2：主循环与数据模型设计评审

> 我打算用纯 Python 标准库实现一个 prompt-based（非原生 function calling）的 Agent Runtime：LLM 输出 JSON，字段为 thought / tool_calls / final_answer。请帮我审查这个结构：一次 turn 内 pending 消息不落盘、turn 结束时剥离 thought 再写入 session.messages；工具失败返回结构化错误喂回 LLM；解析失败追加 protocol_error 让模型重答。指出状态机里可能漏掉的分支和顺序问题。

用途：确认 `Step one → Step four` 与循环边界；补充了「解析失败次数上限」「LLM 错误分 retryable」「兜底 assistant 消息也要写入历史」「turn 结束才落盘，避免半截状态」等细节。

### Prompt 3：LLM 输出解析的边界用例

> 逐行审查这段 `parse_llm_output`：从模型输出中提取第一个合法 JSON 对象。请列出会误解析或漏解析的输入，例如：代码块包裹、前后夹杂解释文字、`<think>` 标签、arguments 被二次序列化为字符串、JSON 字符串里包含花括号、同时输出 tool_calls 和 final_answer、顶层是数组等。给出每个用例的期望行为。

用途：形成 `tests/test_protocol.py` 的 22 个用例，并确定了几条明确规则：工具调用优先于 final_answer；`final_answer` 为空串视为解析错误；数组包裹对象时容错提取；纯非对象（如 `[1,2,3]`）报错。

### Prompt 4：测试矩阵（异常分支优先）

> 为这个 Agent 主循环列出测试矩阵，按「正常路径 / 工具异常 / LLM 异常 / 解析异常 / 上下文压缩 / 会话隔离 / 追问 / 幂等」分类，每条给出输入、期望状态、期望 trace 事件。不要写测试代码，先给矩阵。

用途：对照矩阵逐项落成测试文件（第三轮迭代后共 14 个文件、172 个用例）；补齐了「持久化失败不影响返回」「trace 不泄露密钥」「压缩不能拆散工具调用对」等容易被漏测的分支。

### Prompt 7：以面试官视角做第二轮挑刺

> 假设你是面试官，要一行行过这份 Agent 代码。请从「协议解析边界、异常与降级、并发安全、上下文预算、消息/工具 ID 关联、可观测性」六个角度各挑出最可能被问住的 3 个问题，并指出当前实现里真实存在的漏洞（不要泛泛而谈）。

用途：促成第二轮加固——发现并修复了孤立 `{` 漏解析、解析纠错不回显上次输出、`reasoning_content` 丢失、同会话并发交错、单轮 pending 膨胀、重复 `call_id` 六个问题（见问题 10~15），并新增 `tests/test_concurrency.py` 与 `tests/test_integration.py`。

### Prompt 8：第三轮——从「能跑」到「经得起追问」

> 继续按生产标准挑刺：工具执行没有超时怎么办？会话存储只有 JSON 文件，并发写和查询怎么保证一致性？摘要只用规则抽取，模型能力浪费了怎么加 LLM 摘要又保证失败可回退？再补一轮随机 fuzz 测解析器和计算器，看看会不会崩。

用途：促成第三轮迭代——工具守护线程超时（`timed_out`）、`SQLiteSessionStore`（WAL + 原子 upsert）、可选 `LLMSummarizer` 与自动回退、`tests/test_sqlite_store.py`（11 例）与 `tests/test_robustness.py`（3 个 fuzz 用例），见问题 16~19。

### Prompt 5：架构设计题（第 4 题）追问

> 你在设计 Agent 工具调用的幂等与重试。请以面试官视角连续追问 10 个边界问题：超时但下游已成功怎么办、重试时 LLM 改写了参数怎么办、幂等键该不该包含 turn_id、并发重复请求怎么处理、失败结果要不要缓存、TTL 与重试窗口的关系、批量调用部分失败怎么办、框架层和业务层各自负责什么。每个问题给出「错误做法 / 正确做法」。

用途：形成 `docs/architecture.md` 的边界清单与「冻结 tool call 再重放」「业务幂等键不含 turn_id」等关键论点；同时反过来检查本仓库实现，明确了「会话级账本只覆盖同 turn 去重」的边界并写进 README 与架构文档。

### Prompt 6：文档结构与可读性

> 把 README 的信息结构整理成：快速开始（离线可跑）、要求对照表、系统设计（图 + 模块职责 + 关键流程）、memory 召回时机与放置方式（单独一节，用表格）、异常降级表、取舍与限制、测试说明。要求每一条结论都能对应到具体文件与函数。

用途：README 第 1~7 节的结构；确保「memory 的召回时机与放置方式」作为独立小节完整回答题目提交要求。

---

## 2. 问题解决记录

以下是开发与测试过程中真实暴露并修复的问题（都有对应测试或代码位置）：

### 问题 1：模型输出不是「干净的 JSON」

- **现象**：真实模型常见输出带 `<think>`、```json 代码块、前后解释文字、`arguments` 被二次序列化成字符串，甚至把对象包在数组里。
- **处理**：`protocol.py` 实现多级提取：整段 → 代码块 → 平衡括号扫描（正确处理字符串内的引号、转义与嵌套花括号）；`arguments` 为字符串时再 `json.loads` 一层；顶层数组包裹对象时容错提取其中对象；纯非对象报错。
- **验证**：`tests/test_protocol.py`（22 个用例）。

### 问题 2：thought 该不该进长期上下文

- **初始想法**：把 `thought` 一并落盘，下一轮模型能看到自己之前的思考。
- **问题**：思考过程 token 占比高、对后续轮次价值低，且会让模型锚定在过时推理上。
- **最终设计**：`thought` 只在当前 turn 的 loop 内可见（`ContextManager._render_message` 仅在 `in_progress=True` 时渲染），turn 结束落盘前统一剥离（`loop.py`），完整 thought 保留在 trace 中供排查。历史消息即使残留 thought 也不渲染（有测试 `test_thought_only_kept_in_current_turn`）。

### 问题 3：上下文压缩不能拆散「工具调用 — 工具结果」对

- **初始想法**：历史超过预算时按消息条数从最旧开始截断。
- **问题**：可能把 `assistant(tool_calls)` 截掉却留下对应的 `tool` 结果，上下文出现孤立的工具结果，模型无法理解。
- **最终设计**：`maybe_compress` 只在「user 消息」位置切分，按完整轮次淘汰，并用 `min_recent_messages` 保证最近消息不被挤掉；原始消息仍完整保留在 `session.messages` 中只用于审计。
- **验证**：`test_compression_never_splits_tool_pairs` 检查剩余消息中不存在孤立 tool 结果。

### 问题 4：幂等账本把只读操作也缓存了（真实 bug）

- **现象**：`tests/test_builtin_tools.py::test_todo_full_flow` 失败——同一 turn 内先 `list`、再 `complete #1`、再 `list`，第二次 `list` 仍返回旧的未完成列表。
- **原因**：`todo` 工具整体声明 `idempotent=False`，`ToolRegistry.execute` 对同 turn、同工具、同参数的调用直接返回账本缓存；`list` 是只读查询，被缓存成了陈旧快照。
- **修复**：在 `Tool` 上增加 `is_write_call(arguments)` 钩子，默认 `not spec.idempotent`；`TodoTool` 覆写为仅 `add/complete` 走账本，`list` 正常执行。
- **收获**：幂等判定可以细化到操作级——这也是架构设计题里「可键控幂等」的一个具体体现。

### 问题 5：解析失败不能当成网络错误重试

- **讨论**：LLM 输出无法解析时，是重试同一个 prompt，还是降级？
- **设计**：解析失败记录 `parse_error` 事件，在 messages 末尾追加 `[protocol_error]` 提示（说明解析失败原因，要求只输出 JSON），让模型在下一轮自我纠正；连续失败超过 `max_parse_retries` 后返回固定降级文案，状态 `parse_error`。与 LLM 网络错误（指数退避重试同一个请求）明确区分。

### 问题 6：LLM 错误必须区分是否可重试

- **处理**：`LLMError.retryable` 在 `OpenAICompatibleLLM` 中按状态码分类：408/409/425/429/5xx 与网络异常可重试；401/403/400 等立即失败。主循环只对可重试错误做指数退避（默认 0.5s、1s），并且有测试断言退避序列 `[0.5, 1.0]` 与尝试次数。
- **附带约束**：错误信息与 trace 不包含 API Key 和 Authorization 头，有专门测试守护。

### 问题 7：离线规则桩识别不了「一句话多个意图」

- **现象**：手工跑交互式 CLI 时输入「北京今天天气怎么样？顺便帮我记个待办：买牛奶」，只调用了 `weather`，待办没记上。
- **原因**：规则桩用 `if/elif` 单分支判断意图。
- **修复**：`rule_llm.py` 改为收集多个意图构造多个 `tool_calls`（计算 / 天气 / 待办 / 读文档 / 搜索），并补充 `test_multi_intent_in_one_sentence`。

### 问题 8：测试自身的几处错误（AI 生成测试也需要复核）

- `FlakyLLM` 直接返回了 `dict` 而不是 JSON 字符串，导致主循环把它当解析失败；修正为 `json.dumps`。
- 幂等测试访问 `TraceEvent.deduped`，实际字段在 `event.data["deduped"]`；修正断言。
- 压缩测试误以为最后两轮也会进摘要，实际 `min_recent_messages=4` 会保留最近 4 条消息（2 轮）原文；修正期望并补上「第 9 轮进摘要、第 10/11 轮保留原文」的断言。
- 纯对话追问每轮只有 1 次 LLM 调用，测试索引写成了 `calls[2]`；修正为 `calls[1]`。
- 断言「历史不含思考」时用了字符串「调用工具」，与系统提示里的「调用工具」撞词；改为断言具体 thought 文本。

### 问题 9：幂等账本只缓存成功结果

- **讨论**：失败的写操作要不要缓存？
- **决定**：不缓存。失败可能没产生副作用，应允许重试；但「超时后下游其实成功」的严格语义无法靠框架内存账本解决，必须依赖业务侧幂等键（见 `docs/architecture.md` 第 4 节）。这一边界在 README「设计取舍与已知限制」中如实说明。

### 问题 10：解析器遇到孤立 `{` 会漏掉后面的真 JSON（第二轮加固发现）

- **现象**：模型输出 `说明：用 { 表示对象，实际输出：{"final_answer": "ok"}` 时解析失败。
- **原因**：原实现只从第一个 `{` 开始做括号配平扫描，配不平就 `return`，不会尝试后面的 `{`。
- **修复**：`_iter_balanced_objects` 改为对文本中**每一个** `{` 位置独立做配平扫描（正确处理字符串与转义），总能找到后面真正的 JSON 对象。
- **验证**：新增 `test_stray_brace_before_real_json`、`test_stray_unclosed_quote_before_real_json`、`test_escaped_quotes_and_braces_in_string`。

### 问题 11：纠错时模型看不到自己上一条输出

- **现象**：解析失败后只追加「你上一条输出无法解析：…」，但上一条原始输出并没有进入 messages，模型不知道自己错在哪。
- **修复**：`[protocol_error]` 提示里回显上一条输出的开头（截断 200 字符），再给出协议要求；`test_correction_message_echoes_previous_raw_output` 断言回显内容。

### 问题 12：推理模型的 `reasoning_content` 被丢弃

- **现象**：`deepseek-reasoner` 等模型把思考过程放在 `reasoning_content` 字段，`content` 里只有最终 JSON；原客户端只取 `content`，thought 丢失。
- **修复**：`OpenAICompatibleLLM.chat` 检测到非空 `reasoning_content` 时包装成 `<think>...</think>` 前缀，复用现有解析器提取为 `thought`；用 mock 响应测试了端到端解析。

### 问题 13：同一会话并发 turn 会交错写历史（第二轮加固发现）

- **讨论**：Web 服务里同一会话可能同时收到两条消息；若两个线程同时 `run_turn`，`session.messages` 会交错、`session.state` 会互相覆盖。
- **修复**：`AgentRuntime` 按 `(user_id, session_id)` 维护 `RLock`，整个 turn 串行；锁按会话划分而不是全局锁，不同会话仍可并行。`SessionStore` 内部也加 `RLock` 保护缓存与原子写。
- **验证**：`tests/test_concurrency.py` 用计数 LLM 验证同会话最大并发为 1，用门闩 LLM 验证不同会话不会互相阻塞（若是全局锁，会话 A 会等到 2s 超时）。
- **边界**：锁仅在进程内有效，多实例部署需要分布式锁或 sticky session，已写入 README 限制。

### 问题 14：单轮多步工具链导致 pending 膨胀

- **现象**：历史有预算，但当前 turn 的 pending（多个工具结果）不受控；`max_steps=8` 时最多可累积约 8 × 800 字符的工具结果。
- **修复**：`ContextConfig` 增加 `max_pending_chars`（默认 4000）软预算，超出时从最旧的工具结果开始压缩到 `pending_old_tool_max_chars`（默认 200），最新一条始终完整保留；有测试验证压缩顺序与最新结果完整性。

### 问题 15：重复/非法 `call_id` 导致工具调用与结果无法一一对应

- **现象**：模型可能在一次输出里给多个调用相同的 `id`，或给出非 `call_` 前缀的自定义 id，导致 trace 与消息里的 `call_id` 冲突。
- **修复**：运行时统一校正：缺失、不以 `call_` 开头或重复时重新生成 `call_xxx`；测试断言两个重复 id 的调用最终 id 唯一且与历史 tool 消息一致。

### 问题 16：工具执行没有超时，慢工具会拖死整个 turn（第三轮加固发现）

- **现象**：所有工具同步执行，一个卡住的工具会让 `run_turn` 无限等待，`max_steps` 也救不了。
- **修复**：`ToolSpec` 增加 `timeout_s`（默认 5.0s），`ToolRegistry.execute` 在守护线程中执行，`done.wait(timeout)` 超时后抛 `ToolTimeoutError` 并转成 `ToolResult(ok=False, timed_out=True)` 喂回 LLM；trace 的 `tool_result` 与 `ToolEvent` 都带 `timed_out`。
- **诚实边界**：Python 线程无法安全强杀，超时后工作线程可能继续跑完。因此**有副作用的工具必须带业务幂等键**，这正是架构设计题里 `UNKNOWN` 状态的来源；生产应换成可取消的子进程/异步任务。
- **验证**：`SlowTool(timeout_s=0.05, sleep 0.5)` 断言 turn 在 0.3s 内返回、状态 `completed`、模型看到超时错误后给出兜底回答；trace 中 `timed_out=True`。

### 问题 17：SQLite 后端为什么这样写（第三轮新增）

- **讨论**：JSON 文件存储便于演示，但生产更常见的持久化是数据库；新增 `SQLiteSessionStore` 作为可选后端（`--store sqlite`），接口与 `SessionStore` 完全一致。
- **决定**：① `(user_id, session_id)` 复合主键，`save` 用 `INSERT ... ON CONFLICT DO UPDATE` 原子 upsert，避免「先查后写」的竞态；② 开启 WAL 与 `synchronous=NORMAL` 提升并发读与写入吞吐；③ 连接 `check_same_thread=False`，所有操作由 `RLock` 串行化，和运行时会话锁配合；④ 读出的 JSON 损坏或 `user_id` 与键不一致时抛 `SessionStorageError`，不静默返回脏数据；⑤ 仍强制 `validate_id` 白名单。
- **验证**：`tests/test_sqlite_store.py` 11 例覆盖增删改查、跨用户隔离、重启恢复、损坏数据、并发保存。

### 问题 18：LLM 摘要如何做到「可选且失败可回退」（第三轮新增）

- **讨论**：抽取式摘要确定性好但信息密度低；直接换成 LLM 摘要又引入额外调用失败与不可测试性。
- **决定**：`ContextManager` 接受可选 `summarizer: (old_messages, old_summary) -> str`；`LLMSummarizer(llm)` 用独立 system prompt 要求输出纯文本摘要（不是 JSON 协议）；调用抛异常、返回空串或结果为空时**自动回退抽取式摘要**，不记错也不让 turn 失败。默认 `None`，行为与之前完全一致；CLI `--llm-summary` 开启。
- **验证**：`tests/test_context.py` 的 `SummarizerHookTest` 6 例覆盖正常调用、传参内容、异常回退、空串回退、默认不调用、摘要长度上限。

### 问题 19：fuzz 测试暴露的 `SyntaxWarning` 与超大整数（第三轮新增）

- **现象**：随机生成含反斜杠的表达式喂给 `calculator` 时，Python 3.12+ 在 `ast.parse` 阶段打印 `SyntaxWarning: invalid escape sequence` 到 stderr，污染 CLI 输出；另外 `10**10000` 这类输入虽然指数 ≤ 1000 的检查能拦一部分，但嵌套幂（如 `(10**100)**100`）仍可构造出超大整数导致内存与计算耗时暴涨。
- **修复**：`execute` 中用 `warnings.catch_warnings()` 忽略 `SyntaxWarning`，捕获 `(SyntaxError, ValueError)` 统一转 `ToolValidationError`；`Pow` 求值前检查指数范围、并用 `bit_length()` 估算整数结果位数，超过 `MAX_RESULT_BITS=14000` 直接拒绝；`_MAX_LENGTH=200` 限制表达式长度。
- **验证**：`tests/test_robustness.py` 用固定种子随机生成 300 条畸形输入喂给 `parse_llm_output` 与 `calculator`，断言不崩溃、要么返回合法结果要么抛受控异常。

---

## 3. AI 生成内容的复核方式

- **逐行过代码**：所有 `agent/` 下代码按模块人工检查；重点检查边界条件（空输入、非法类型、bool 是 int 子类、除零、指数爆炸、路径穿越、ID 白名单）。
- **测试驱动**：先列测试矩阵，再实现；172 个用例全部通过后才写文档。
- **反向验证**：故意用错误输入跑 demo（未知工具、错误参数、非 JSON 输出、LLM 抛错、磁盘写失败）确认降级路径与 trace 正确。
- **第二轮加固**：完成第一版后，以「面试官会怎么挑刺」的视角重新审查，又修掉了孤立花括号漏解析、纠错不回显、`reasoning_content` 丢失、同会话并发交错、pending 膨胀、重复 `call_id` 六个问题，并补齐了并发测试与 5 轮长对话集成测试。
- **第三轮迭代**：补上工具超时控制（守护线程 + `timed_out`）、可选 SQLite 存储后端、可选 LLM 摘要器（失败自动回退），并用固定种子 fuzz 测试解析器与计算器，修复了 `SyntaxWarning` 污染输出与超大整数结果两个问题；测试增至 14 个文件 172 例。
- **安全复查**：全局搜索确认仓库没有任何真实 Key / Bearer Token；`.gitignore` 覆盖 `.env`、`data/`、`logs/`；`.env.example` 仅占位符。

---

## 4. 反思

- AI 很擅长快速铺出边界用例、检查协议解析漏洞、把设计点写成结构化文档；但「哪些记忆该进上下文、thought 要不要落盘、幂等键要不要含 turn_id」这类判断题必须自己拍板，并且要能解释取舍。
- 本次最值钱的一次修正来自**自己写的测试暴露了设计缺陷**（问题 4：只读操作被幂等账本缓存），而不是 AI 直接写对的代码——说明测试矩阵和逐行复核比「生成速度」更重要。
- 对「幂等与重试」的讨论反过来影响了代码设计（`is_write_call` 的操作级细化、只缓存成功结果的边界说明），架构题与代码实现是互相印证的。
