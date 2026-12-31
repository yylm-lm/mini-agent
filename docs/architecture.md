# 架构设计题 第 4 题：Agent 的幂等性与重试设计

> 题目：LLM 输出是非确定性的，工具调用可能超时。重试一次工具调用时，怎么保证不产生副作用（比如重复下单）？如何让 agent 框架感知「这个工具是幂等的」？
>
> 说明：本文给出通用的生产级方案，并在最后一节映射到本仓库 `mini-agent` 的实际实现与边界。

---

## 1. 先把问题拆开：哪些重试会产生重复副作用？

Agent 一次工具调用链路上有 4 个重试点，风险完全不同：

| 层级 | 重试的对象 | 是否有副作用风险 | 说明 |
| --- | --- | --- | --- |
| ① 用户 / 前端重发 | 整个 turn | **高** | 用户没等到回答又点了一次「发送」，同一意图可能被执行两遍 |
| ② turn 级重跑 | 整个 Agent loop | **高** | 服务重启、超时补偿时从某个 checkpoint 重跑，已成功的写工具会被再次调用 |
| ③ 单次工具调用重试 | 一个 tool call | **高** | 框架或工具内部对超时 / 5xx 做重试；**超时时下游可能已经成功**，盲目重试就是重复下单 |
| ④ LLM 请求重试 | 一次 `chat/completions` | 低（但会放大 ③） | LLM 请求本身无副作用，可安全重试；但重试后模型可能**重新生成不同的 tool_calls 或改写参数**，使幂等键失效 |

因此有两层不确定性叠加：

1. **LLM 输出不确定**：重试一次 LLM，可能把 `{"action":"add","content":"买牛奶"}` 改成 `{"action":"add","content":"买 1 盒牛奶"}`，或把一次调用拆成两次；
2. **执行结果不确定**：工具调用超时，调用方不知道下游是「没收到」「执行失败」还是「执行成功但响应丢了」。

结论：**幂等不能只靠框架内存里的去重，必须是「框架账本 + 业务侧幂等键」的双层防御**。框架层尽量做到 at-most-once 的调用尝试与结果重放，业务层保证同一幂等键的写操作恰好生效一次（effectively-once）。

---

## 2. 让框架感知工具是否幂等

### 2.1 声明式元数据 + 保守默认 + 操作级细化

在工具注册时（`ToolSpec`）声明能力，而不是让框架猜：

```python
@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict
    # ---- 幂等与重试元数据 ----
    idempotent: bool = False          # 重试是否安全（未声明默认 False，保守）
    side_effect: str = "write"        # none | read | write
    idempotency: str = "none"         # none | natural | keyed
    retry_policy: RetryPolicy = RetryPolicy(max_attempts=1)   # 默认不重试
    timeout_ms: int = 5000
    dedupe_scope: str = "turn"        # turn | session | business_key
```

三种幂等类型对应三种策略：

| 类型 | 例子 | 框架策略 |
| --- | --- | --- |
| **天然幂等** `natural` | `calculator`、`search`、`weather`、`read_docs`、`query_order` | 可自由重试（退避 + 次数上限），无需账本 |
| **可键控幂等** `keyed` | `todo.add`、`create_order`、`pay`、发券 | 必须带幂等键；框架生成/透传 key，业务侧按键去重；超时后按 key 查结果再决定是否重试 |
| **不可幂等** `none` | 发短信/推送、部分无幂等键的第三方 API | 默认最多执行一次（at-most-once）；超时进入 `UNKNOWN`，只能查询/人工/对账，**禁止自动重试** |

两个容易忽略的点：

- **默认值必须保守**：没声明 `idempotent` 的工具一律按非幂等处理，否则新工具上线时一个遗漏就会造成重复下单。
- **幂等性可以细化到操作级**：同一个工具可能既有读也有写。本仓库的 `todo` 工具 `action=list` 是只读、`add/complete` 是写，因此用 `Tool.is_write_call(arguments)` 判定本次调用是否走幂等账本（这个设计正是开发中被测试逼出来的，见 `docs/AI_PROMPTS.md` 问题 4）。

### 2.2 工具内部的重试也算数

工具内部对下游 HTTP 的重试（比如 SDK 自动重试 3 次）同样可能重复下单，所以 `retry_policy` 要统一由框架下发/约束，或者要求工具把下游幂等键一路透传。

---

## 3. 幂等键设计（最关键的部分）

### 3.1 三种 ID 不要混用

| ID | 谁生成 | 作用 | 是否参与业务去重 |
| --- | --- | --- | --- |
| `call_id` | 框架（`call_xxx`） | 关联一次工具调用的请求、结果、trace | 否（仅框架账本主键） |
| `idempotency_key` | 框架按规则派生，或业务显式传入 | 业务侧去重键 | **是** |
| `downstream_request_id` | 工具适配层 | 透传给下游（支付/订单系统的幂等键） | 由下游决定 |

### 3.2 框架幂等键：稳定、可复现、含意图边界

```text
idempotency_key = sha256( tenant_id | session_id | turn_id | tool_name | canonical_json(arguments) )
```

- `canonical_json`：key 排序、无多余空格、数字规范化（`1` 与 `1.0` 统一）、剔除 `timestamp/request_id` 等非业务字段，保证同一逻辑参数得到同一 key；
- **包含 `turn_id`**：用户在新的一轮里再次说「记个待办：买牛奶」是两次合理的独立意图，应该产生两条待办；同一 turn 内的重复调用（模型重复输出、框架重试）才是要去掉的重复；
- **不包含 `call_id` / 时间戳 / 随机数**：否则重试时 key 变了，去重失效。

### 3.3 最大的坑：重试时重新问 LLM，参数被改写

如果工具超时后框架的做法是「把错误喂回 LLM 让它重新决策」，模型可能生成语义相同但字面不同的参数，上面的 hash 立刻失效。正确做法是**先冻结、再执行、重放冻结参数**：

```text
Step 1  LLM 输出 tool_calls
Step 2  框架为每个 call 生成 call_id + idempotency_key，写入 ToolCallRecord（PENDING，参数冻结）
Step 3  执行工具
Step 4  失败重试时：重放 ToolCallRecord 里冻结的 name + arguments，绝不重新问 LLM
Step 5  只有「显式重新规划」（换方案、改参数）才生成新的 call_id / 新 key
```

LLM 重试（④）和工具重试（③）因此被解耦：LLM 重试只发生在「还没产生 tool call」之前；一旦工具调用被记录，后续重试只走账本，不再消耗模型的不确定性。

### 3.4 业务幂等键：不同业务用不同来源

| 场景 | 幂等键来源 | 说明 |
| --- | --- | --- |
| 通用写工具（todo、发券） | 框架派生 `(session, turn, tool, args)` | 同 turn 去重，新 turn 是新意图 |
| 下单 / 支付 | 业务单号 `order_draft_id` / `pay_no`，由 LLM 入参或前置步骤生成 | **不能含 `turn_id`**：用户重发、turn 重跑、跨天重试都应命中同一单，否则重复下单 |
| 第三方 API | 下游要求的 `Idempotency-Key` | 适配层透传业务幂等键 |

一句话：**去重粒度要等于业务意图粒度**。待办的意图粒度是「这一轮说的一句话」，订单的意图粒度是「这笔订单」。

---

## 4. 执行状态机与存储

### 4.1 单次工具调用的状态机

```text
                 ┌─────────┐  预占成功   ┌─────────┐  成功   ┌───────────┐
 新调用 ────────▶│ PENDING │───────────▶│ RUNNING │────────▶│ SUCCEEDED │──┐
                 └─────────┘            └────┬────┘         └───────────┘  │ 重放结果
                                             │ 超时/连接断开                   │
                                        ┌────▼────┐   查状态确认未执行  ┌─────▼─────┐
                                        │ UNKNOWN │──────────────────▶│ 可重试     │
                                        └────┬────┘                    └───────────┘
                                             │ 查询确认已成功
                                             ▼
                                        SUCCEEDED（返回缓存结果）
   业务明确拒绝 / 参数错误 ──▶ FAILED_FINAL（不重试）
   网络 5xx 且可确认未执行 ──▶ FAILED_RETRYABLE（退避重试）
```

- **超时 ≠ 失败**：超时进入 `UNKNOWN`，先按幂等键查询业务侧状态（订单是否已创建），确认未执行才重试；
  - 对应到本仓库实现：`ToolRegistry.execute` 超时后返回 `ToolResult(timed_out=True)`，框架**不会**自动重放，而是把超时作为错误喂回 LLM 由模型决定下一步；同时工具只拿到 `session.state` 的深拷贝，成功且未超时才提交回会话，所以超时线程不会并发写会话状态（但外部世界的副作用仍可能发生）。因为 Python 线程无法强杀，写工具若在超时后仍完成，必须靠业务侧幂等键兜底。生产实现应把 `timed_out=True` 的写调用直接记为 `UNKNOWN` 并触发按 key 查询。
- **`FAILED_FINAL` 不重试**：业务规则拒绝、参数非法等重试也不会成功；
- **`SUCCEEDED` 重放**：重复请求直接返回第一次的结果，不再执行。

### 4.2 Redis 方案（热路径、低延迟）

```text
Key:  idem:{idempotency_key}          Hash
      ├─ status   : RUNNING | SUCCEEDED | FAILED
      ├─ tool     : todo.add
      ├─ args_hash: sha256(...)
      ├─ result   : 序列化后的 ToolResult（成功时写入）
      ├─ owner    : 实例/请求标识（排查与超时接管）
      └─ created_at / updated_at
TTL:  业务可接受的重试窗口（如 24h；支付类 7d 或跟随订单生命周期）
```

执行伪代码（预占 + 幂等执行）：

```python
def execute_with_idempotency(call, tool, ctx):
    key = call.idempotency_key
    # 1) 原子预占：只有第一个请求能 SET NX 成功
    if redis.set(f"idem:{key}", json({"status": "RUNNING", "tool": call.name,
                                      "args_hash": hash(call.arguments)}),
                 nx=True, ex=TTL):
        try:
            result = tool.execute(call.arguments, ctx)          # 真正的副作用在这里
            redis.hset(f"idem:{key}", mapping={"status": "SUCCEEDED",
                                                "result": json(result)})
            redis.expire(f"idem:{key}", TTL)
            return result
        except RetryableError:
            # 关键：失败时不要直接删 key 让后来者重试；置为 UNKNOWN/FAILED 由策略决定
            redis.hset(f"idem:{key}", mapping={"status": "FAILED"})
            raise

    # 2) 已有记录：按状态处理
    record = redis.hgetall(f"idem:{key}")
    if record["status"] == "SUCCEEDED":
        return deserialize(record["result"])                    # 结果重放，不再执行
    if record["status"] == "RUNNING":
        return InProgress()                                      # 并发重复请求：让调用方等待/轮询
    if record["status"] == "FAILED":
        return query_and_decide(call, tool, ctx)                 # 先查业务状态，再决定是否接管重试
```

- 并发重复请求只有一个能 `SET NX` 成功，其余返回 `InProgress` 或轮询等待结果；
- `RUNNING` 需要租约/超时接管（`owner` + TTL），防止第一个实例崩溃后 key 永远卡住；
- 如果下游本身支持幂等键，应把 `key` 作为下游的 `Idempotency-Key` 透传，让业务侧成为最终权威。

### 4.3 数据库方案（权威账本）

```sql
CREATE TABLE tool_call_ledger (
  idempotency_key VARCHAR(64) PRIMARY KEY,   -- 唯一约束即幂等保证
  session_id      VARCHAR(64) NOT NULL,
  turn_id         VARCHAR(64) NOT NULL,
  call_id         VARCHAR(64) NOT NULL,
  tool            VARCHAR(64) NOT NULL,
  args_json       JSON        NOT NULL,      -- 冻结的参数，重试时重放
  status          VARCHAR(16) NOT NULL,      -- PENDING/RUNNING/SUCCEEDED/FAILED_FINAL/UNKNOWN
  result_json     JSON        NULL,
  attempts        INT         NOT NULL DEFAULT 0,
  created_at      DATETIME    NOT NULL,
  updated_at      DATETIME    NOT NULL,
  UNIQUE KEY uk_call (call_id)
);
```

- **与业务写在同一个本地事务**：`INSERT INTO tool_call_ledger(...) ON DUPLICATE KEY` 与 `INSERT INTO orders ...` 放在同一事务，要么都成功要么都回滚；重复请求会命中主键冲突，读取已提交结果返回；
- 跨服务/跨库时用 **Outbox 表**：业务事务写 outbox 事件，异步投递到下游，下游按事件 id 去重；
- Redis 负责热路径加速，DB 是最终权威；两者不一致时以 DB 为准。

---

## 5. 重试策略

### 5.1 错误分类

| 错误 | 可重试 | 处理 |
| --- | --- | --- |
| 连接超时、读超时 | 视情况 | 读超时 → `UNKNOWN`，先查状态；连接失败（确定未送达）→ 可重试 |
| 429 限流 | 是 | 指数退避 + jitter，尊重 `Retry-After` |
| 500/502/503/504 | 是（幂等工具/带幂等键） | 退避重试，受 `max_attempts` 与总 deadline 约束 |
| 400 参数错误、401/403、业务规则拒绝 | 否 | 直接返回给 LLM 或用户，不重试 |
| LLM 输出解析失败 | 不是工具重试 | 追加协议纠错提示重答（新一次 LLM 调用），超过次数降级 |

### 5.2 退避与预算

- 指数退避 + **full jitter**：`delay = random(0, min(cap, base * 2^attempt))`，避免大量会话同时重试打爆下游；
- **总 deadline 预算**：重试不能超过本 turn 的剩余时间（例如首 token 2s 的硬件对话场景，工具重试预算可能只有几百毫秒，宁可返回「正在处理」也不能拖垮响应）；
- **熔断**：下游持续失败时快速失败，避免重试风暴；
- **重试次数按工具配置**：只读工具 2~3 次，写工具在幂等键保护下 2 次，不可幂等工具 0 次。

### 5.3 turn 级重跑：用账本做 checkpoint

```text
turn 开始 → 写 turn 记录（user_input、状态）
每个 tool call 完成后 → 账本记录 call_id + 结果（checkpoint）
进程重启/重试 turn 时：
  1. 读取该 turn 已 SUCCEEDED 的 call_id 集合；
  2. 重新执行 loop 时，遇到相同 call_id 直接重放账本结果，不重新执行；
  3. 只补做尚未成功的调用；已完成步骤的副作用不会重复。
```

LLM 请求本身是只读的，可以安全重试；但**工具调用一旦产生就必须冻结并记账**，重试只重放账本，不重新让模型生成参数。

### 5.4 批量工具调用部分失败

一次 LLM 返回多个 `tool_calls` 时，每个调用独立记账、独立重试；不要因为其中一个失败就把整批重跑（否则已成功的调用会被重复执行）。

---

## 6. 与本仓库 `mini-agent` 的映射

| 设计点 | 本仓库实现 | 位置 |
| --- | --- | --- |
| 工具声明幂等性 | `ToolSpec.idempotent`，默认 `True`（内置工具显式声明），写工具 `todo` 为 `False` | `agent/tools/base.py`、`agent/tools/todo.py` |
| 操作级幂等判定 | `Tool.is_write_call(arguments)`：`todo` 的 `list` 不走账本，`add/complete` 走账本 | `agent/tools/base.py`、`agent/tools/todo.py` |
| 框架幂等键 | `sha256(session_id \| turn_id \| tool_name \| 规范化参数)[:32]` | `tools/base.py::build_idempotency_key` |
| 幂等账本 | 运行时按 turn 创建的**内存**字典 `turn_ledger`（不写 `session.state`、不落盘，turn 结束丢弃）：命中直接返回上次成功结果并标记 `deduped=True`；只缓存成功结果 | `agent/loop.py`、`tools/base.py::ToolRegistry.execute` |
| call_id 追踪 | 运行时为每次调用补齐 `call_id`，`tool_call` / `tool_result` trace 通过它关联 | `agent/loop.py`、`agent/trace.py` |
| LLM 重试 | 仅对 `retryable` 错误指数退避（默认 0.5s、1s），401 等立即失败；重试发生在产生 tool call 之前 | `agent/loop.py::_call_llm`、`agent/llm.py` |
| 解析失败 | 不作为工具重试，追加 `[protocol_error]` 让模型重答，超限降级 | `agent/loop.py` |
| 状态写隔离 | 工具拿到 `session.state` 深拷贝，成功且未超时才提交回会话，超时/失败丢弃副本 | `agent/loop.py::_execute_tool_call` |
| 测试 | 同 turn 重复写只生效一次、新 turn 再次生效、不同参数不去重、账本仅内存不落盘、超时线程状态修改被丢弃 | `tests/test_idempotency.py`、`tests/test_registry.py`、`tests/test_loop.py` |

**已知边界**（如实说明）：本仓库的账本只在当前 turn 的内存中（`turn_ledger`），是单进程实现，只解决「同一 turn 内重复调用 / 框架重试」的去重，不覆盖跨进程并发、跨 turn 重跑与「下游已成功但响应丢失」的场景；生产环境需要把账本换成 4.2 / 4.3 的 Redis + DB 权威账本，并要求业务接口自身支持幂等键。此外当前只缓存成功结果，失败后重试是 at-least-once，严格语义同样依赖业务侧幂等键兜底。

---

## 7. 边界情况清单

- **超时但下游已成功**：`UNKNOWN` → 按幂等键查业务状态 → 已成功则重放结果，未执行才重试；
- **幂等键 TTL 早于重试窗口**：key 过期后重试会重复执行；TTL 必须 ≥ 最大重试窗口 + 业务对账周期；
- **同一 turn 内模型重复输出两个相同调用**：同 key 命中账本，只执行一次（本仓库有测试）；
- **模型把一次调用改写成两次不同参数**：key 不同，账本拦不住 → 依赖业务侧幂等键（如订单号）或对写操作做意图级约束；
- **并发重复请求**：Redis `SET NX` 只有一个成功，其余 `InProgress`；DB 唯一约束冲突返回已提交结果；
- **账本写入成功但结果回填失败**：`RUNNING` 租约到期后由其他实例接管，先查业务状态再决定重放还是重试；
- **LLM 重试导致温度采样不同**：重试只发生在工具调用之前，不影响已冻结的工具调用；
- **敏感参数**：账本里的 `args_json` 可能含个人信息，需加密/脱敏并设置保留期限；
- **可观测性**：trace 中以 `call_id`、`idempotency_key`、`deduped` 为索引，能快速定位「是否重复执行、重放了几次」。

---

## 8. 一句话总结

**让工具用声明式元数据告诉框架「我能不能重试、按什么键去重」；框架把每次工具调用冻结进账本、用稳定幂等键做状态机与结果重放；业务侧用同一幂等键做唯一约束兜底。** 三者缺一不可：只有框架内存去重扛不住进程重启，只有业务幂等键则会被 LLM 重写参数绕过，只有重试没有账本则超时必然重复。

---

## 附：面试追问速答

**Q1：超时了，你怎么知道下游有没有执行成功？**
A：不知道，所以超时不能当失败。状态置为 `UNKNOWN`，按幂等键向业务侧查询状态（订单是否存在/支付单状态），确认未执行才重试；确认已成功就重放结果。这就是为什么写工具必须有幂等键，而不是靠框架猜。

**Q2：幂等键里为什么要包含 `turn_id`？下单为什么又不能包含？**
A：去重粒度要等于业务意图粒度。待办的意图是「这一轮用户说的话」，新 turn 再说一次是新的合理意图，所以要含 `turn_id`；订单的意图是「这笔订单」，用户重发、turn 重跑、跨天重试都应命中同一单，所以要用业务单号，绝不能含 `turn_id`。

**Q3：重试工具时重新问 LLM 会怎样？**
A：模型可能把参数改写（「买牛奶」→「买 1 盒牛奶」），幂等键变化导致去重失效；也可能把一次调用拆成两次。正确做法是第一次产生 tool call 就把它冻结进账本（call_id + 参数 + 幂等键），重试只重放冻结参数，不再重新问 LLM；只有显式重新规划才生成新 key。

**Q4：LLM 请求重试安全吗？**
A：LLM 请求本身无副作用，安全；但要在「产生 tool call 之前」重试，不能让重试后的模型输出覆盖已经执行的工具调用。解析失败是另一种情况：不是重试工具，而是把错误回显给模型让它重答（本仓库 `[protocol_error]`）。

**Q5：并发两个相同请求同时到达怎么办？**
A：Redis 用 `SET NX PX` 预占，只有一个成功进入执行，其余读到 `RUNNING` 返回 `InProgress` 或等待结果；数据库用唯一约束，冲突方读已提交结果。还要给 `RUNNING` 配租约/超时接管，防止第一个实例崩溃后 key 永久卡住。

**Q6：失败的写操作要不要缓存结果？**
A：不缓存。失败可能没有产生副作用，应该允许重试；但「超时后下游其实成功」无法靠框架内存判断，必须依赖业务侧幂等键。本仓库账本只缓存成功结果，并在 README 中明确了这个边界。

**Q7：框架怎么知道一个新工具是不是幂等的？默认值怎么定？**
A：注册时通过 `ToolSpec` 声明（`idempotent`、`side_effect`、`idempotency`、`retry_policy`、`timeout`）；未声明默认按非幂等（保守）。同一个工具还可以细化到操作级，例如 `todo.list` 只读不走账本、`todo.add` 走账本（`Tool.is_write_call`）。

**Q8：批量 tool_calls 部分失败怎么重试？**
A：每个调用独立 `call_id` + 独立幂等键 + 独立状态；只重试失败的调用，已成功的直接重放结果，不能整批重跑。

**Q9：幂等键 TTL 怎么定？**
A：TTL ≥ 最大重试窗口 + 业务对账周期（支付类通常跟订单生命周期一致）。TTL 太短，过期后重试会重复执行；太长则存储成本高、且可能误拦截合法的重复业务（因此业务键不应随意复用）。

**Q10：这套设计在你们代码里落地了多少？**
A：框架侧落地了 `ToolSpec.idempotent`、`Tool.is_write_call`、稳定幂等键、同 turn 账本去重、`call_id` 追踪、LLM 可重试错误退避、解析纠错与降级（`agent/tools/base.py`、`agent/loop.py`、`tests/test_idempotency.py`）；Redis/DB 权威账本、`UNKNOWN` 查询、跨进程锁属于生产方案，文档中给出了数据结构、状态机与伪代码，代码中未强行模拟。
