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
