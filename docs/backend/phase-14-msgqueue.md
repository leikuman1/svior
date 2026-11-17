你现在需要重构 Svior 的任务调度与分发模块，引入 [Honker](https://github.com/russellromney/honker) 作为基于 SQLite 的持久化任务队列，替换现有 `asyncio.Queue` 的任务分发职责。

## 一、执行前要求

先阅读项目现有架构和相关源码，重点检查：

- `svior/orchestration/orchestrator.py`
- `svior/orchestration/graph.py`
- `svior/storage.py`
- `svior/types.py`
- `svior/runtime/engine.py`
- 现有 Task / Run 状态机、Worker Pool、Checkpoint、阶段执行记录、启动恢复及事件投递机制
- 已有的相关测试

同时阅读 Honker 最新官方 README、Python API 文档及其事务、Claim、ACK、Heartbeat、Retry 和 Fencing 相关实现。

**禁止凭空假设 Honker 的 API。**

先简要说明现有架构、拟修改的文件、迁移方案及风险，然后开始实施。发现方案需要改变时，应先说明原因。

## 二、重构目标

保持 Python + SQLite 技术栈，不引入 Redis、RabbitMQ、PostgreSQL 等额外服务。

目标架构：

```text
用户提交 Task
       ↓
SQLite 事务
  ├─ 持久化业务 Task
  └─ Honker 入队 Task ID
       ↓
Honker Claim
       ↓
现有 Async Worker Pool
       ↓
LangGraph + Deep Agents
       ↓
持久化业务结果与执行记录
       ↓
Honker ACK
```

具体要求：

### 1. 持久化与入队原子性

- Task 创建和 Honker 消息入队必须具备原子性。
- 优先使用同一个 SQLite 文件、同一事务提交业务数据和队列消息。
- 先核实 Honker 的事务 API 是否能够与当前 Storage 实现集成。
- 如果当前数据库连接和 Honker 事务无法共享，不允许简单地连续执行两次独立提交并声称具有原子性。
- 如无法可靠实现原子入队，应说明限制并提出最小替代方案。
- 队列消息仅保存 Task ID，不重复持久化完整业务任务。

### 2. 可靠认领与并发

- 使用 Honker 原生 Claim 机制。
- 保留现有基于 `asyncio` 的 Worker Pool。
- 多 Worker 不得同时拥有同一消息的有效认领权。
- 不再依赖 `_queued`、`_inflight` 等内存集合实现跨进程可靠性保证。
- 确认 Honker Python SDK 如何与异步 Worker 集成，避免在 Event Loop 中执行长时间阻塞操作。
- 不要重复开发 Honker 已提供的队列机制。

### 3. ACK、Lease 与 Heartbeat

- 只有在业务状态及必要执行记录成功持久化后，才确认队列消息。
- 长时间运行的 Agent 需要在后台定期续租。
- ACK、Heartbeat、Retry 必须使用 Honker 支持的有效 Claim / Attempt Token。
- Worker 失去租约后，不允许继续提交业务任务终态。
- 处理正常退出、任务取消、租约过期和异常终止。
- 明确数据库业务状态提交与 Honker ACK 之间仍可能存在崩溃窗口，并通过任务终态检查和幂等处理保证重复投递安全。

### 4. 幂等性与安全恢复

分别处理三个层次：

**任务创建幂等**

为业务 Task 提供稳定的 `dedupe_key`，通过 SQLite 唯一约束防止相同请求重复创建任务。

**任务消费幂等**

Worker 领取消息后先查询 Task 状态。已完成的任务不得再次执行，只需按安全规则处理重复投递。

**工具副作用安全**

保留现有 LangGraph Checkpoint 和阶段记录。

不要因为 Honker 重新投递消息，就直接重新执行之前可能已经产生外部副作用的 Shell、文件修改、Git 操作或其他工具。

对于执行结果不确定的任务，沿用 `takeover` 人工接管机制。

不能宣称实现 Exactly-once Execution；目标是 At-least-once Delivery 与业务层安全恢复。

### 5. 状态机与职责边界

Honker 只负责：

- 消息持久化
- 任务领取
- 租约与续租
- ACK / Retry / Dead Letter

Svior 继续负责：

- Task / Run 业务状态
- LangGraph 执行与 Checkpoint
- 阶段记录与验收
- 取消、返工与人工接管
- 事件通知与交付

避免维护两套互相冲突的任务重试状态机。

迁移时保留对旧数据库和历史未完成任务的兼容性，避免升级后遗失任务。

## 三、测试要求

必须添加或更新自动化测试，覆盖：

1. Task 创建与入队事务同时成功或同时回滚。
2. 重复提交同一个 `dedupe_key` 不创建第二个 Task。
3. 多 Worker 同时争抢同一消息，仅一个认领成功。
4. Worker 正常执行完成后 ACK，不再重复投递。
5. Worker 崩溃后，未完成消息能够恢复领取。
6. Agent 执行时间超过初始 Lease，Heartbeat 能持续续租。
7. 租约过期后，旧 Worker 无法 ACK 或覆盖新执行者的业务结果。
8. 业务结果持久化成功、ACK 前崩溃，重新投递时不会重复执行业务。
9. 外部工具执行状态不确定时进入 `takeover`，不盲目重放。
10. 任务取消、有限返工及终态事件投递不发生回归。

优先使用真实 SQLite 文件进行集成测试，而不只是 Mock。

额外验证 Windows 环境下 Honker 的原生扩展兼容性及项目打包行为。

## 四、实现约束

- 尽量复用现有 `Storage`、`Orchestrator`、`RuntimeEngine` 和类型定义。
- 不更换 LangGraph 或 Deep Agents。
- 不新增独立的通用任务调度框架。
- 不为了迁移而重写整个 Runtime。
- 不引入与当前问题无关的功能。
- 不以吞掉异常、无限重试或强制标记完成掩盖可靠性问题。
- 如果 Honker 的实际实现不能满足关键要求，停止相关迁移，说明具体阻塞点，不要自行编造替代 API 或悄悄实现完整队列。

## 五、交付要求

实施完成后提供：

1. 修改文件及各自职责。
2. 新旧任务分发流程对比。
3. Honker 实际使用的 API 和关键保证。
4. 事务原子性、ACK、Lease、Fencing 的具体实现位置。
5. 自动化测试结果。
6. 尚未解决的可靠性风险。

**验收标准：Svior 不再依赖易失性 `asyncio.Queue` 作为后台任务的唯一分发机制；任务在进程退出后仍然存在，能够安全恢复，且不会因重复投递而盲目重复执行 Agent 的外部副作用。**

优先完成可靠性改造，保持架构简单，不做无关功能扩展。