# Phase 38：接入 DeepSeek 官方联网搜索与网页抓取工具（`web_search` / `web_fetch`）

## 1. 背景与方案选择

DeepSeek API 为 `deepseek-flash` 提供两套联网能力：服务端托管工具（`deepseek_web_search` / `deepseek_read_url`）与独立 REST Tool API（`/v1/tools/search`、`/v1/tools/fetch`）。本阶段采用**独立 REST API 封装为 `WebToolProvider`** 的方案：

- 直接复用现有 `DEEPSEEK_API_KEY`（当 `llm.base_url` 指向 `*.deepseek.com` 时自动启用，零额外配置）；
- 统一纳入 Svior `ToolRegistry`、只读权限治理（`web:search` / `web:fetch`）、流式工具胶囊与 Context Window 调试面板，同时保持 OpenAI-compatible 协议与多模型兼容性。

## 2. 核心变更

- **工具实现（[svior/runtime/web_tools.py](../../svior/runtime/web_tools.py)）**：
  - `web_search`：调用 `POST https://api.deepseek.com/v1/tools/search`，支持 `query`（1–128 字符，含 `site:` / `after:` 等检索语法）、`count`（1–10，默认 5）、`ori_question`；优先采用 DeepSeek 内置短摘要 `snippet`（单条上限 280 字符、单次总上限 3,200 字符），避免长摘要撑爆单轮上下文并稀释 KV-Cache 命中率。
  - `web_fetch`：调用 `POST https://api.deepseek.com/v1/tools/fetch`，返回清洗后的网页标题与 Markdown 正文（上限 12,000 字符）。
  - 安全防线：拒绝内网/回环 IP（防 SSRF）、拒绝带内嵌账号密码的 URL，并对全部外部网页内容执行 `sanitize_system_reminders` 防间接提示词注入。
- **注册、权限与提示词**：
  - [svior/runtime/registry.py](../../svior/runtime/registry.py) 新增 `WebToolProvider`（核心命名空间 `web`，不触发外部懒加载隐藏）；
  - [svior/governance.py](../../svior/governance.py) 将 `web_search` / `web_fetch` 列入 `READ_ONLY_TOOLS` 与 `BUILTIN_CANONICAL_NAMES`；
  - [svior/config.py](../../svior/config.py) 将原 Phase 28–37 默认工具白名单纳入 `_LEGACY_DEFAULT_TOOL_SETS`，已有 `svior.json` 重启即可自动获得 `web_search` / `web_fetch`；同时 `LLMConfig.resolve_key()` 增加 `DEEPSEEK_API_KEY` 环境变量回退；
  - [svior/runtime/prompts.py](../../svior/runtime/prompts.py) 在 `<tools>` 中按需追加 1 条精简 Web 路由与克制说明。

## 3. 架构边界说明（三层解耦的准入例外规则）

按 Svior 的三层解耦原则，云端主程序（Core）原则上仅内置与中枢状态/宿主工作区强绑定的内核原语（`cloud:*`、`memory:*`、`task:*`），外部 `always_on` 能力拆至云端 MCP 池，`device_bound` 能力拆至本机边缘节点。

`web_search` / `web_fetch` 本质上属于无状态外部网络工具，本阶段将其封装为 Core 内置 `WebToolProvider` 属于**受控架构例外**。仅当某项能力**同时满足以下 4 条准入规则**时，才允许内嵌进 Core：

1. **同源凭据**：与主模型供应商同源，复用已有配置与 API Key，不是独立第三方服务；
2. **纯读无副作用**：只读查询类能力，不产生外部状态变更；
3. **紧耦合上下文优化**：属于高频基础能力，需免受外部工具 `lazy_schema_threshold` Schema 折叠（`core` 命名空间始终一级直调），并对特定响应结构做**字段级语义裁剪**以保护 KV-Cache（`need_content: False`，优先取 ≤280 字符 `snippet`、缺失时回退 `summary`，单次总预算 3,200 字符）；
4. **无厂商锁死**：主模型切离 DeepSeek（`base_url` 非 `*.deepseek.com`）时 `WebToolProvider` 不注册、能力自动停用，由用户在 MCP 池按需接入外部搜索服务承接。

**运行时约束**：内嵌进 Core 仅是部署位置优化，不抬高信任级别、不豁免 `Governance` 权限规则（`web_search` / `web_fetch` 已列入 `READ_ONLY_TOOLS`，canonical 名为 `web:search` / `web:fetch`）；故障域仍按不可信外部 I/O 隔离，SSRF、超时与 HTTP 错误捕获降级绝不击穿 ReAct 主循环（参见 [BUG-08](../bugs/bug-08-web-fetch-read-timeout.md)）；`web_tools.py` 内的字段级 `sanitize_system_reminders` 作为纵深二次防御，与 `ReActRunner` 的全局统一净化协同生效。
