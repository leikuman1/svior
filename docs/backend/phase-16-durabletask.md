# Phase 16 — SQLite Durable Task Scheduler

## Goal

重构 Svior 的任务调度系统，以 SQLite Task 表作为唯一持久化任务来源，实现可靠入队、原子认领、并发执行及崩溃恢复。

**不引入新的消息中间件或第三方任务队列，也不实现完整的分布式调度系统。**

本阶段仅支持单机、单实例、多 asyncio Worker。继续使用现有 `InstanceLock` 保证同一数据目录只有一个 Svior 实例运行。

## 1. 执行前检查

首先阅读现有实现：

- `svior/orchestration/orchestrator.py`
- `svior/orchestration/graph.py`
- `svior/storage.py`
- `svior/types.py`
- `svior/instance.py`
- 相关测试及 Phase 14 的遗留设计

明确当前 Task / Run 状态机、`asyncio.Queue`、`_queued` / `_inflight`、Worker Pool、启动恢复、阶段执行记录及 LangGraph Checkpoint 的关系。

执行前简述重构计划、涉及文件和主要风险，然后开始实现。不要修改与本阶段无关的功能。

## 2. SQLite 作为持久化任务队列

不再将 Task ID 投递到 `asyncio.Queue` 作为任务执行的必要步骤。

任务提交后直接保存到 SQLite，Worker 从数据库发现并认领待执行任务。

要求：

- Task 创建使用 INSERT，避免 UPSERT 意外覆盖已存在的任务。
- Task ID 保持现有接口兼容性；如需调整 ID 生成方式，必须处理旧数据兼容。
- 提供可选的稳定请求幂等键 `dedupe_key`，使用唯一约束避免重复创建。
- Task 及执行所需的初始阶段记录应原子提交，或采用可证明安全的初始化与恢复协议，防止 Worker 领取尚未初始化完成的任务。
- 不得因为 Worker 忙碌或调度队列容量不足而将任务标记为失败。
- 不产生需要额外可靠投递的第二份任务消息。

## 3. 原子任务认领

在 Storage 中实现 `claim_next(worker_id)`，使用 SQLite 事务或单条条件 UPDATE 完成任务认领。

可以使用 `UPDATE ... RETURNING`，避免先 SELECT 再无条件 UPDATE 的竞争问题。

建议增加最少量的领取元数据：

- `claim_owner`：当前 Worker 标识。
- `claim_generation`：每次重新领取递增的版本号。

具体字段和状态转换应服从现有 TaskState 设计，不要让调度状态覆盖业务状态。

要求：

- 同一任务不能被两个 Worker 同时成功认领。
- 领取操作完成后立即提交事务。
- 不在 SQLite 事务内执行 LLM 调用、LangGraph 或外部工具。
- 结果及状态写入必须校验有效 Claim，避免已取消或失效的执行者覆盖新状态。
- 对 `queued`、`rework` 以及历史兼容状态明确定义可领取条件。
- 通过索引优化待执行任务查询，避免不必要的全表扫描。

## 4. Async Worker Pool

保留现有 asyncio Worker Pool、并发数配置和 LangGraph 执行逻辑。

Worker 执行流程：

```text
Worker 空闲
    ↓
Storage.claim_next()
    ↓
无任务 → 等待后重试
    ↓
认领成功
    ↓
检查任务持久化状态和恢复条件
    ↓
LangGraph 执行
    ↓
持久化业务结果及阶段记录
    ↓
确认并释放 Claim
    ↓
继续领取下一任务
```

要求：

- 使用 `asyncio.to_thread` 或现有 Storage 异步适配层，避免同步 SQLite 查询阻塞 Event Loop。
- 无任务时使用可配置的短间隔轮询，避免忙等待。
- 可使用 `asyncio.Event` 实现新任务提交后的即时唤醒，但它只能是性能优化，不能成为可靠性的依赖。
- 不再依赖 `_queued` / `_inflight` 及易失性 Queue 实现持久化调度。
- 保留任务取消传播、超时处理和正常关闭行为。

## 5. 完成确认与安全恢复

沿用 Svior 已有的 LangGraph Checkpoint、阶段记录以及 `_recover_task()` 恢复机制。

任务完成后，必须先确保持久化业务结果成功，再确认任务结束和释放 Claim。

对于进程重启：

1. 新实例必须先成功取得 InstanceLock。
2. 检查上一次执行留下的 Claim 和 Task 状态。
3. 未开始执行的任务可以重新进入待执行状态。
4. 已完成且具有持久化记录的阶段，优先复用已有结果。
5. 执行过程中的外部副作用无法确认时，进入 `takeover`，禁止盲目重放。
6. 已结束但事件或交付通知不完整的任务，继续执行现有补偿逻辑。

不要在启动时简单清空所有 Claim 并重新执行任务。

本阶段不引入 Lease、Heartbeat 或跨进程 Fencing Token。单实例独占与 Claim Generation 用于当前并发控制和防止过期状态写入。

需要明确这一方案不支持多个独立实例同时处理同一个数据库。

## 6. 代码组织

优先复用现有模块：

- `storage.py`：Task 原子创建、认领、确认和领取状态管理。
- `orchestrator.py`：Worker 调度循环与恢复集成。
- `types.py`：必要的领取字段和请求幂等标识。
- 数据库迁移及相关测试。

如确实有必要，可以新增一个轻量 `scheduler.py`，但不应引入新的调度框架、抽象层或通用 Broker。

不要重写 RuntimeEngine、LangGraph 或 Deep Agents。

## 7. 测试与验收

必须使用真实 SQLite 文件添加或更新自动化测试。

重点覆盖：

1. Task 提交成功后，重启仍可发现并执行。
2. 创建事务中途失败时，不留下可被误领取的不完整任务。
3. 重复 `dedupe_key` 不创建重复业务 Task。
4. 多个 asyncio Worker 并发认领时，同一任务只有一个有效领取者。
5. Worker 忙碌时，新任务仍然保留并最终得到调度。
6. 进程在认领完成、实际执行开始前崩溃，重启后安全恢复。
7. 进程在工具执行后、结果持久化前崩溃，不盲目重复外部副作用。
8. Worker 取消或失效后，旧执行结果不能覆盖任务终态。
9. LangGraph Checkpoint 与阶段记录能够保持原有恢复语义。
10. 任务取消、返工、人工接管、事件补偿和应用关闭流程不发生回归。

至少覆盖正常执行、并发竞争、取消竞争、异常退出和重启恢复。

运行完整项目测试，并验证原有 Windows 桌面启动行为。

## 8. 非目标

本阶段明确不实现：

- PostgreSQL / Redis / RabbitMQ / Honker 集成。
- 跨主机分布式调度。
- 多实例 Lease、Heartbeat 和自动故障转移。
- 通用消息发布订阅系统。
- 独立死信队列服务。
- 与任务可靠性无关的架构重构。

不追求 Exactly-once Execution。

可靠性目标是：**已持久化的任务不会因为内存队列丢失而消失；同一实例内不会重复有效认领；执行中断后能够依据持久化证据安全恢复或转入人工接管。**

## 9. 交付要求

实施完成后提供：

- 修改文件及职责说明。
- 新旧任务调度流程对比。
- SQLite 原子认领和完成确认的关键 SQL。
- 崩溃恢复与副作用保护机制。
- 自动化测试结果。
- 当前仍然存在的可靠性边界。

如果发现现有状态机存在会导致重复执行或任务遗失的问题，优先修复核心问题，不要为了通过测试而隐藏异常。

**最终原则：最小实现、复用现有机制、可靠性可验证。不要把一个单机任务调度问题过度设计成分布式消息队列。**

## 10. 实施说明

### 文件职责

- `svior/storage.py`：旧库幂等迁移；Task INSERT 与初始阶段记录原子提交；稳定请求键去重；原子认领；带 Claim 校验的 Task / Run / 阶段写入；结果落库与 Claim 释放原子提交。
- `svior/types.py`：追加 `dedupe_key`、`claim_owner`、`claim_generation`，保留原有 Task ID 和业务状态。
- `svior/orchestration/orchestrator.py`：数据库 Worker 循环、可配置轮询间隔、Event 唤醒、恢复隔离、取消传播和阶段复用。返工期间保留 Claim。
- `svior/app.py`、`svior/web/server.py`：创建任务接口透传可选 `dedupe_key`。
- `tests/test_durable_storage.py`、`tests/test_durable_scheduler.py`、`tests/test_durable_api.py`：真实 SQLite 事务、并发、取消、重启和 API 验证。原有 orchestration / framework / exploration 测试同步调整持久化边界和终态规则。

### 调度流程变化

旧流程：分别保存 Task 和初始阶段记录 → 向有容量上限的内存 Queue 投递 Task ID → Worker 出队执行。队列满会让业务任务失败，内存集合承担去重。

新流程：一个事务保存 Task 与初始阶段记录 → Worker 从 Task 表原子认领 → 带 Claim 校验执行原有 LangGraph → 一个事务保存终态结果、Run 和必要阶段记录并释放 Claim。`asyncio.Event` 仅降低发现延迟，丢失唤醒后仍由轮询发现任务；`queue_size` 保留构造参数兼容性，不再限制持久化任务数量。`poll_interval` 默认 0.25 秒，可在构造 Orchestrator 时配置为有限正数。

### 关键 SQL

创建在 `BEGIN IMMEDIATE` / `COMMIT` 内执行普通 `INSERT INTO tasks ... RETURNING ...` 和 `INSERT INTO kv(key,value) ...`；任一失败均回滚。非空 `dedupe_key` 由唯一部分索引约束，相同键返回先创建的 Task，不替换目标、阶段记录或终态；调用方应只为同一逻辑请求重用同一键。

认领在短事务内执行：

```sql
UPDATE tasks
SET claim_owner = ?, claim_generation = claim_generation + 1
WHERE id = (
    SELECT id FROM tasks INDEXED BY idx_tasks_claimable
    WHERE claim_owner IS NULL
      AND state IN ('created','queued','rework','planned','leased','executing','reviewing')
    ORDER BY created_at, id LIMIT 1
)
AND claim_owner IS NULL
AND state IN ('created','queued','rework','planned','leased','executing','reviewing')
RETURNING ...;
```

`idx_tasks_claimable(created_at,id)` 使用与查询一致的部分条件，避免扫描终态历史和额外排序。认领不改变业务状态，也不在事务内调用模型或工具。

结果确认的核心条件为：

```sql
BEGIN IMMEDIATE;
UPDATE tasks
SET state = ?, result = ?, ..., claim_owner = NULL
WHERE id = ? AND claim_owner IS ? AND claim_generation = ?
  AND state NOT IN ('accepted','failed','cancelled','takeover');
-- 仅成功更新一行后，写入同一事务的阶段记录和 Run 投影。
COMMIT;
```

普通阶段 KV / Run 写入也在同一事务内校验 owner、generation 和非终态。取消 / 人工接管先获取更高 generation，阻断旧 Worker，再原子提交终态、interrupted 阶段记录、Run 和 Claim 释放，并通知原执行的取消 Event。过期执行的结果不能恢复已结束的任务。

### 恢复和副作用保护

应用先取得已有 `InstanceLock`，再初始化和恢复。启动先将遗留非终态任务置于恢复 Claim 下，逐个分类完成后才启动 Worker；分类异常的任务保持隔离，禁止直接执行。此操作不会简单清除旧 Claim 并重跑。

- 认领后尚无开始执行证据的 `created` / `queued` 可安全释放供 Worker 再认领。
- 存在 `running` / `interrupted` 阶段时转 `takeover`；不重复执行可能已有外部副作用的角色。
- 已完成阶段从记录恢复纯状态；存在有效 Checkpoint 时从待执行节点续跑。存在阶段但 Checkpoint 丢失时转 `takeover`。
- Checkpoint 已保存 outcome 时仅补投影终态，不再调用角色。终态事件与交付继续由现有补偿逻辑处理。
- 历史 `delivered` 不直接进入 Worker；有可恢复 Checkpoint 则依据证据处理，否则保守转 `takeover`。
- 正常关闭会取消并等待 Worker / runtime 子任务；未确认完成的 Claim 和阶段证据保留供下次恢复检查。

### 验证与边界

自动化用真实 SQLite 文件覆盖创建失败回滚、重复请求、多个连接竞争认领、过期 Task / Run / 阶段写入拒绝、结果与 Claim 原子完成、旧库迁移、繁忙 Worker 的持久 backlog、认领后崩溃、工具中断、取消迟到结果和分类失败隔离。Checkpoint 恢复测试使用明确的提交边界，避免把流式节点 update 误当成已经持久化的 Checkpoint。

自动化测试结果（2026-11-13）：`uv run --locked pytest -q` → **288 passed, 1 skipped**。跳过项是原有测试的条件跳过。

验证命令：`uv run --locked pytest -q`；Windows 打包 `uv run --locked pyinstaller --noconfirm --distpath dist/phase16 svior.spec`；冻结烟测 `uv run --locked python scripts/smoke_exe.py --exe dist/phase16/svior.exe`。烟测覆盖诊断、离线模型任务、产物验证和 Web 服务启动，不需要真实模型或 QQ 凭据。

可靠性边界：仅单机、由 `InstanceLock` 独占数据目录的一个应用实例；直接使用 Storage / Orchestrator 的调用者必须遵守同样的独占约定。没有 Lease / Heartbeat，也不会对仍在运行的独立实例自动接管。外部副作用不保证 exactly-once；不确定执行需要人工检查。事件和交付为现有补偿语义，可能重试。WAL 使用现有 `synchronous=NORMAL`，覆盖进程异常退出，不承诺机器断电或存储介质故障后的所有已确认写入均保留。
