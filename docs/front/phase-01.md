# Phase 01 — Minimal Personal Agent

**Goal：通过 QQ 向个人 Agent 下达任务，让 Agent 在后台执行，并在完成后主动返回结果。**

关于整个项目的详细信息在docs/project.md

## Tech Stack

- Python
- Pydantic AI Harness
- NapCat / OneBot v11
- asyncio
- uv

## Build

### 1. QQ Gateway

通过 NapCat 的 WebSocket 接入 QQ。

- 接收指定 QQ 用户的私聊消息。
- 将消息传递给 Agent。
- Agent 执行完成后，主动发送结果。
- 只允许配置的 QQ 用户访问。

### 2. Agent Runtime

基于 Pydantic AI Harness 创建一个 Agent。

- 配置 LLM Provider 和模型。
- 复用框架已有的 Agent Loop 与工具调用能力。
- 提供指定 Workspace 内的文件读取、写入能力。
- 使用 `asyncio` 在后台运行 Agent，避免阻塞 QQ 消息接收。

不自行实现 Agent Loop、Function Calling 或上下文管理算法。

### 3. Minimal Task Execution

只支持一个 Agent、一个正在执行的任务。

- 收到任务后，立即回复「任务已接收」。
- 后台执行 Agent。
- 任务完成后，通过 QQ 返回结果。
- 执行失败时，返回错误信息。
- 运行期间收到新任务，直接提示「当前任务正在执行」。
- 除了read,其他操作运只在项目根目录下的workspace目录进行

不实现任务队列、数据库持久化、状态机和故障恢复。

## Acceptance Criteria

**Test 1 — 基础对话**

QQ 发送：

> 你好，介绍一下你自己。

Agent 正常回复。

**Test 2 — 文件操作**

QQ 发送：

> 阅读 workspace 下的 README.md，总结项目结构，并将结果写入 review.md。

预期：

1. QQ 立即收到任务接收通知。
2. Agent 在后台读取 README.md。
3. Agent 生成 review.md。
4. 任务结束后，QQ 收到完成通知及结果摘要。

**Test 3 — 基础异常**

模型调用失败或工具执行报错后，QQ 收到失败通知，程序仍可处理下一条消息。

## Constraints

- 单用户、单 Agent、单任务并发。
- 只支持 QQ 私聊。
- 文件操作限制在专用 Workspace 内；不开放宿主机任意 Shell。
- 尽可能复用 Harness 已有能力。
- 不提前为未来功能设计复杂抽象。

## Non-Goals

- SQLite / Task Persistence
- Task Queue / Task State Machine
- 多轮会话持久化
- Memory / RAG
- Multi-Agent
- Hooks / 自定义权限系统
- Browser / MCP
- Skills 管理
- AgentOps / Tracing / Evals
- 自动重试与崩溃恢复
- Web UI
- 自主探索

## Definition of Done

**能够通过 QQ 下达一项文件处理任务，Agent 在后台完成工作，并主动向 QQ 返回结果。**

完成这个闭环，Phase 01 即结束。