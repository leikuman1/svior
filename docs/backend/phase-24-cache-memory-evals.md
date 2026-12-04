# Phase 24：静态 System 前缀（KV-Cache 保护）、模型自主记忆工具与 Eval 基线

## 背景与目标

Phase 24 聚焦“删补偿层、厚承载层、守缓存、建评测”的第一步落地：

1. **修复 KV-Cache 前缀失效**：消除每轮将动态检索结果直接拼接进 `system` 提示词导致的整段对话前缀缓存击穿。
2. **去除正则硬抽，改为强模型自主管理记忆**：保留底层四层 SQLite FTS5 + 向量隔离存储，但把“何时查、何时记、何时删”的判断权交还给模型。
3. **补齐缓存命中率观测**：在 `LLMClient` / `RuntimeMiddleware` / `SviorApp` 采集 OpenAI、DeepSeek、Anthropic/LangChain 多格式的 `cached_tokens` 与 `cache_hit_ratio`，并在流式请求中按配置启用 `stream_options.include_usage`（不兼容网关自动回退）。
4. **建立真实行为评测（`evals/`）**：沉淀多轮前缀稳定性、记忆读写、假设问句防污染、工具克制率等可重复 Eval 用例。

## 主要变更

- `svior/context.py`
  - 冻结 `ContextHub.build()` 返回的 `system` 前缀：仅包含静态身份与按 `(created_at, id)` 稳定排序的常驻偏好，并标注 `metadata.cache_stable_system = True`。
  - 移除 `_PREFERENCE` / `_FACT` 正则自动抽取与规则式会话摘要拼接；`record()` 仅负责 CAS 保护的会话历史写入。
  - 新增可选 `ContextConfig.auto_recall`（默认关闭）；开启时将召回内容独立返回在 `recall` 字段，由 `RuntimeEngine` 追加至最新 `HumanMessage` 末尾，绝不污染 `system`。
- `svior/runtime/memory_tools.py` & `svior/runtime/engine.py`
  - 新增 `memory_search`、`memory_save`、`memory_revoke` 三个作用域受控记忆工具，严格校验 `scope`、`personal_scope`、`knowledge_scopes` 与 `rule.memory_layers`，防止跨作用域读删。
  - 非 `executor` 角色（`planner` / `reviewer`）仅允许只读的 `memory_search`，不可写入或撤销记忆。
- `svior/runtime/llm.py`、`svior/runtime/middleware.py`、`svior/app.py`、`svior/config.py`
  - 新增 `extract_cache_tokens()` 与 `_normalize_provider_usage()`，统一解析 `prompt_tokens_details.cached_tokens`、`prompt_cache_hit_tokens`（DeepSeek）与 LangChain `input_token_details.cache_read`。
  - 新增 `LLMConfig.stream_usage`（默认 `True`），流式网关若拒绝 `stream_options`（HTTP 400）则自动降级重试一次。
  - 在运行 `usage` 字典与 `SviorApp.snapshot()["status"]` 中暴露 `cached_tokens` 与 `cache_hit_ratio`。
- `evals/` & `scripts/run_eval.py`
  - 新增 6 条核心评测用例（`evals/cases.jsonl`）与独立隔离沙箱评测器（`evals/runner.py`），支持 `--mode mock` 离线自检与 `--mode live` 实模评测。
- `tests/`
  - 清理 `tests/test_context.py` 中过时的正则抽取测试，更新受影响用例并新增 `tests/test_phase24_cache_memory_evals.py`。

## 验证命令

```powershell
uv run python scripts/run_eval.py --mode mock
uv run pytest -q
```
