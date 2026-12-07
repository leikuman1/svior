# BUG-08：`web_fetch` 读超时（`ReadTimeout`）击穿 ReAct 循环导致整轮对话失败

- **日期**：2026-12-07
- **发现阶段**：Phase 40（原生 OpenAI SDK ReAct Loop 上线后）
- **影响范围**：所有启用了 DeepSeek `web_search` / `web_fetch` 联网工具的对话会话
- **关联记录**：`session-3324301b614e` / `request-34992548ab4f` / `run-786c06eeb015`

---

## 1. 遇到什么问题

用户在桌面端向 Svior 提问实时气象问题：

> 「最近有很严重的厄尔尼诺现象吗」

等待约 24 秒后，界面直接返回运行错误并终止了整轮对话：

```text
Runtime failed (ReadTimeout).
```

异常之处在于：
1. 生产配置中 `llm.request_timeout` 是 **120 秒**，但整轮对话仅过了 **~23.8 秒** 就直接以 `ReadTimeout` 失败；
2. 即使此前 AI 已经通过两次 `web_search` 拿到了最新权威气象监测摘要，最终回复却被完全丢弃，用户只看到一条报错。

---

## 2. 如何一步步 Trace 定位根因

### 第 1 步：检查服务端 systemd 日志
先通过 `ssh svior-agent` 查看 `journalctl --user -u svior.service`，确认 09:34 服务正常重启并处于 `ready` 状态，且 09:45–09:46 期间没有进程崩溃或 OOM，说明错误是在应用层事件流中被捕获并落库的。

### 第 2 步：只读查询生产 SQLite 数据库（`svior.db`）
以只读模式（`file:/home/svior-ops/data/svior.db?mode=ro`）查询 `chat_requests` 与 `messages` 表，精准命中失败请求：

- `request_id`：`request-34992548ab4f`
- `run_id`：`run-786c06eeb015`
- `state`：`failed`
- `error`：`Runtime failed (ReadTimeout).`
- `created_at → updated_at`：`1796607956.471 → 1796607980.292`（总耗时 **23.82 秒**）

### 第 3 步：按时间戳重建 `events` 事件流水
查询 `events` 表中 `run_id = 'run-786c06eeb015'` 的完整事件链（1145–1159）：

| Event ID | 时间 | 相对耗时 | Event Kind | 关键细节 |
| :--- | :--- | :--- | :--- | :--- |
| 1145 | `09:45:56.471` | `+0.000s` | `message_in` | 用户输入「最近有很严重的厄尔尼诺现象吗」 |
| 1147 → 1148 | `09:45:56.478 → 57.931` | `+1.461s` | `llm_call → llm_result` | `deepseek-flash` 耗时 1.45s，决定发起 2 次 `web_search` |
| 1149 → 1152 | `09:45:57.932 → 58.722` | `+2.251s` | `tool_call → tool_result` | 2 次 `web_search` 均成功（分别耗时 `389ms` / `396ms`） |
| 1153 → 1154 | `09:45:58.723 → 00.201` | `+3.731s` | `llm_call → llm_result` | `deepseek-flash` 耗时 1.48s，决定调用 `web_fetch` 读网页全文 |
| 1155 | `09:46:00.202` | `+3.732s` | `tool_call` | 调用 `web_fetch`（`call_00_hQyuIeOQeiIlFcSBAdC79700`） |
| 1156 | `09:46:20.288` | `+23.818s` | `error` | **距 `web_fetch` 发出正好 20.086 秒！没有 `tool_result`**，直接输出 `Runtime failed (ReadTimeout).` |
| 1157 → 1158 | `09:46:20.289 → 20.291` | `+23.820s` | `run_state / message_out` | 状态置为 `error`，将报错发回客户端 |

同时读取 `kv` 表中的 `debug:context:local:web:session-3324301b614e` 快照，验证前两步搜索已经成功检索到 NOAA CPC 与国家气候中心关于 2026 年 12 月厄尔尼诺峰值监测的摘要结果。

### 第 4 步：对照代码锁定异常穿透链
`20.086s` 这个精准时间差直接指向了 `svior/runtime/web_tools.py`：

1. **超时来源**：`WebToolRunner.__init__` 默认设置 `timeout: float = 20.0`，通过 `httpx.AsyncClient(timeout=self.timeout)` 请求 `POST https://api.deepseek.com/v1/tools/fetch`。目标网页抓取过慢超过 20 秒时，`httpx` 抛出 `httpx.ReadTimeout`。
2. **Provider 层未兜底**：`WebToolProvider` 直接继承 `_BuiltinToolProvider`，没有像 `McpToolProvider.execute`（`svior/runtime/mcp_client.py`）那样捕获外部网络/HTTP 异常并返回 `(False, error_msg)`。
3. **ReAct 工具层漏捕（核心根因）**：`ReActRunner.execute_tool_call`（`svior/runtime/loop.py:660`）原先仅捕获：
   ```python
   except (OSError, ValueError, TypeError, PermissionError, TimeoutError, OverflowError) as exc:
   ```
   然而 **`httpx.ReadTimeout` 的继承链是**：
   ```text
   httpx.ReadTimeout → httpx.TimeoutException → httpx.TransportError → httpx.RequestError → httpx.HTTPError → Exception
   ```
   它**既不是 Python 内置 `TimeoutError`，也不是 `OSError` 的子类**！
4. **附带发现的同类隐患**：`WebToolRunner._post` 在 HTTP 状态码非 200 或响应异常时抛出 `RuntimeError`，同样不在 `execute_tool_call` 捕获范围内，也会直接打崩整轮对话。
5. **异常击穿主循环**：未捕获的 `httpx.ReadTimeout` 穿透 `execute_tool_call()`（连 `tool_result` 事件都没来得及发）和 `ReActRunner.run()`，直达 `RuntimeEngine.run()` 最外层 `except Exception as exc:`（`svior/runtime/engine.py:588`），被格式化为 `Runtime failed (ReadTimeout).` 并终止整个会话。

---

## 3. 修复方案（三层纵深防御）

核心原则：**单次外部工具的网络超时或上游 HTTP 失败属于可恢复的工具级错误（`tool_result(ok=false)`），绝不能击穿 ReAct 主循环。**

1. **Provider 层优雅降级（`svior/runtime/registry.py` — `WebToolProvider.execute`）**
   - 捕获 `httpx.TimeoutException`：返回 `(False, "<tool> timed out after <N>s (<ExcType>). Use the snippets you already have or fetch a different URL.")`，明确引导模型用已拿到的搜索摘要回答或改抓其他链接；
   - 捕获 `httpx.HTTPError`：返回 `(False, "<tool> network error (<ExcType>). Try another source or answer from existing snippets.")`；
   - 捕获 `RuntimeError`（如上游 HTTP 502/503）：返回 `(False, str(exc))`；
   - 保持 `ValueError`（如 SSRF / 非法 URL 校验）和 `asyncio.CancelledError` 语义不变。

2. **ReAct 工具执行层统一兜底（`svior/runtime/loop.py` — `ReActRunner.execute_tool_call`）**
   - 将 `httpx.HTTPError`（涵盖所有 `httpx` 超时与传输异常）加入 `execute_tool_call` 的异常捕获列表；
   - 对 `httpx.TimeoutException` 输出明确的 `Tool timed out (<ExcType>).`，确保即使未来新增任何使用 `httpx` 的工具也不会再次击穿循环。

3. **连续错误分类器兼容（`svior/context_guard.py` — `classify_tool_error`）**
   - 增加 `"timeout" in exc_name.lower()` 判定，确保 `httpx.ReadTimeout` / `ConnectTimeout` 等非内置 `TimeoutError` 子类也能正确归类为 `TIMEOUT`，在连续失败时触发 `ErrorStreakTracker` 限流去重，防止模型死循环重试。

---

## 4. 验证与修复效果

### 自动化回归测试（`tests/test_phase38_web_tools.py`）
新增 3 个针对性回归用例：
1. `test_web_tool_provider_converts_httpx_timeout_and_http_errors_to_tool_failures`：验证 `web_fetch` 遇到 `httpx.ReadTimeout`、`httpx.ConnectError`、HTTP `502` 时均返回 `(False, ...)` 且不抛异常；
2. `test_react_loop_survives_web_fetch_read_timeout_and_answers_from_search`：完整复现线上厄尔尼诺对话路径（`web_search` 成功 → `web_fetch` 抛出 `httpx.ReadTimeout` → 发出 `tool_result(ok=False)` 且零 `error` 事件 → 模型基于先前的搜索摘要完成回答，`res["ok"] is True`）；
3. `test_react_runner_catches_raw_httpx_read_timeout_and_classifies_timeout`：验证即使裸 `httpx.ReadTimeout` 直接从自定义工具抛出，`ReActRunner.execute_tool_call` 仍能兜底为 `ok=False` 且 `classify_tool_error` 归类为 `TIMEOUT`。

### 实测效果对比

| 维度 | 修复前 | 修复后 |
| :--- | :--- | :--- |
| **`web_fetch` 20s 读超时** | 抛出未捕获 `httpx.ReadTimeout`，跳过 `tool_result`，整轮对话中止并返回 `Runtime failed (ReadTimeout).` | `WebToolProvider` 捕获并返回 `tool_result(ok=false)` 及降级提示，模型利用已拿到的 `web_search` 摘要或换源继续回答 |
| **DeepSeek Web Tool 5xx / 断连** | `RuntimeError` / `httpx.HTTPError` 直接打崩整轮对话 | 统一转为可恢复的工具失败结果，不中断 ReAct 主循环 |
| **连续超时重试保护** | `httpx.ReadTimeout` 未被按 `TIMEOUT` 追踪 | `classify_tool_error` 准确归类为 `TIMEOUT`，触发 `ErrorStreakTracker` 限流去重 |

- **全量后端回归测试**：`uv run pytest -q` → **324 passed, 9 skipped**（`tests/test_phase38_web_tools.py` 7/7 全部通过）。
- **生产部署与隔离真机复测**（commit `570d36c`，`svior.service` `active`，`/health/ready` 与 `/` 均 HTTP 200）：
  - 在生产 VPS 的隔离临时目录（不触碰生产 `svior.db`）对同款问题「最近有很严重的厄尔尼诺现象吗」进行真实 DeepSeek API + Web Tools 端到端测试：
  - **实测链路**：`[('web_search', True, 408ms), ('web_search', True, 318ms), ('web_fetch', True, 201ms), ('web_fetch', True, 4686ms), ('web_fetch', False, 3693ms), ('web_search', True, 454ms)]`
  - **结果**：第 3 次 `web_fetch` 遇到真实上游失败（`ok=False`），**零 `error` 事件、未中断 ReAct 循环**，模型自动补做一次 `web_search` 并在 **23.09s** 内顺利输出完整回答（`OK=True`）。
