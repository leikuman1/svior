# Phase 40 — 移除 Deep Agents / LangChain，切换为官方 OpenAI SDK 原生 ReAct 循环

## 背景与目标

在前置阶段完成架构瘦身后，`deepagents` + `langchain-openai` 在本项目中已仅承担极薄的壳层：子代理、`FilesystemMiddleware` 与 LangSmith 追踪均被禁用，压缩逻辑与工具执行均已自研，反而带来以下负担：
1. `SviorChatOpenAI._astream` 深度依赖 LangChain 私有内部函数，小版本升级风险高；
2. `ToolRegistry` 原本持有的标准 OpenAI JSON Schema 被包装成 `StructuredTool` 后又在运行时转回 OpenAI dict；
3. 拖入 `deepagents`、`langchain*`、`langgraph*`、`langsmith`、`tiktoken` 等 **37 个**冗余依赖包，拖慢冷启动并增大打包体积。

Phase 40 彻底移除 Deep Agents / LangChain 栈，以官方 `openai` Python SDK（`AsyncOpenAI`）手写清晰、透明、顺序执行的原生 ReAct 循环，并补齐 DeepSeek 思考模型同轮 `reasoning_content` 续传能力。

---

## 核心改动

### 1. 官方 `openai` SDK 客户端（`svior/runtime/llm.py`）
- 移除 `SviorChatOpenAI` 及所有 LangChain / DeepAgents 私有导入；
- `LLMClient` 保留共享 `httpx.AsyncClient`（兼容所有 `httpx.MockTransport` 测试）与 `CircuitBreaker`，通过 `openai.AsyncOpenAI(..., http_client=self.client, max_retries=0)` 提供统一 `complete()` 接口：
  - 原生支持 `with_raw_response.create()`、`stream_options` 降级重试与非 SSE JSON 响应兜底；
  - 完整聚合 SSE 分片中的 `content`、`reasoning_content` / `reasoning`、`tool_calls` 与 DeepSeek/Anthropic/OpenAI 缓存 `usage`；
  - 使用标准 `max_completion_tokens` 与既有上游协议保持一致。

### 2. 原生 ReAct 循环与同轮思考续传（新增 `svior/runtime/loop.py`，删除 `middleware.py`）
- 新增 `ReActRunner` 与 `StreamDeltaEmitter`，完全替代 `RuntimeMiddleware(AgentMiddleware)` 与 `StreamDeltaCallback(AsyncCallbackHandler)`：
  - **显式顺序 ReAct 循环**：工具天然串行执行（不再需要 `tool_lock` 抵消 LangGraph 并发），完整保留策略判定、L0 `auto_query`、人工审批、`rules_revision` 二次校验、`NodeOfflineError` 后台挂起、`ErrorStreakTracker` 限流、`<system-reminder>` 清洗与跨分片密钥脱敏；
  - **同轮 `reasoning_content` 续传、跨轮彻底剥离**：单次任务多步 `tool_calls` 循环中，`assistant(tool_calls)` 消息保留 `reasoning_content` 回传模型继续思考；任务产出最终回答后，仅将最终完成结果写入 `ContextHub` WAL 持久化历史，跨轮请求与压缩边界均不残留思考过程；
  - **原子块轮内前缀保留压缩**：`_split_atomic_blocks()` 按“完整交互块”切分（永不拆散 `assistant(tool_calls)` 与对应 `tool` 回复），避免产生孤立 tool message 导致上游 API 400。

### 3. `ToolRegistry` 与 `RuntimeEngine` 瘦身
- **`svior/runtime/registry.py`**：移除 `StructuredTool` 包装，`build_run_tools()` 直接输出标准 OpenAI 工具 Schema 列表；新增 `execute_bound()` 统一调度常规工具与按需加载元工具（`describe_tool` / `call_tool`）；
- **`svior/runtime/engine.py`**：移除 `create_deep_agent` / `StateBackend` / `FilesystemMiddleware` / `SummarizationMiddleware` / `tracing_context`，直接驱动 `ReActRunner`，对外签名、返回体与事件契约 **100% 不变**。

### 4. 依赖与打包瘦身
- **`pyproject.toml` & `uv.lock`**：移除 `deepagents` 与 `langchain-openai`，改为直接依赖 `openai>=1.60`；`uv sync --all-extras` 一次性卸载 **37 个**冗余传递依赖包；
- **`svior/__main__.py`、`svior.spec`、`scripts/smoke_exe.py`**：`--diagnose` 与 PyInstaller 打包清单同步收敛至 `openai` / `fastapi` / `httpx` / `uvicorn`。

---

## 验收结果

- **新增专项回归**：`tests/test_phase40_native_react_loop.py`（验证多步 SSE+JSON 工具循环中 `reasoning_content` 同轮回传与跨轮 WAL/历史完全剥离、原子压缩不拆散 tool 对、运行态零 LangChain/DeepAgents 模块加载）；
- **后端全量回归**（纯净去 LangChain 环境）：`uv run pytest -q` — **`321 passed, 9 skipped`（29.37s，较 Phase 39 的 45.80s 提速 36%）**；
- **离线诊断与烟测**：
  - `uv run svior --diagnose` 退出码 `0`（`frameworks: {"openai": "3.46.0", "fastapi": "0.162.2", "httpx": "0.28.1"}`）；
  - `uv run svior --framework-smoke` 退出码 `0`（`model_calls: 2`, `artifact_verified: true`, `delivery_receipt: true`）。
