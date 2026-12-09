# Phase 41 — 飞书跨端本地桥接：EgoLite Gemini 对话与 AGY CLI 工作区控制

> 本文档为设计定稿与实施规格书，供多 Agent（`/swarm`）或单 Agent 按模块边界直接并行落地，同时作为 Phase 41 架构设计归档。

---

## 1. 背景与目标

为个人智能体中枢 `Svior` 新增两项面向移动端的本地工具桥接能力，打通 **手机飞书 ↔ Windows 本机工具链**，同时严格保护 `Svior` 主对话的上下文隔离与 KV-Cache 稳定性：

1. **跨端 Gemini 网页版对话（EgoLite）**：
   - 手机飞书通过 `/gem`、`/gem new` 与电脑端已登录的 `gemini.google.com` 交互，底层由 `ego-browser.exe` 维护持久专用 Space（`svior-gemini`），复用用户登录态；
   - 支持 `/shot [full]` 随时截取当前专用 Space 页面并以独立图片消息回传手机飞书；
   - 生成等待达 **60 秒** 未结束时触发看门狗：自动截一张现场图发到飞书并检测是否遭遇登录失效 / 人机验证 / 页面错误。
2. **工作区编码、命令控制与额度查询（AGY CLI）**：
   - 手机飞书通过 `/agy [@别名] [--turbo] <任务>` 在 `svior-desktop` 已配置的白名单工作区中调用本机 `agy.exe` 写代码、跑命令；
   - 通过 `/quota` 实时查询 AGY 账号剩余额度（重点呈现 **Gemini Models** 的 Weekly / 5-Hour 剩余百分比与 `UTC+8` 重置时间）；
   - 全程支持流式卡片进度更新、`/cancel` 或卡片「停止任务」按钮中断、引用回复机器人卡片自动续聊，以及高危/越界操作的飞书交互审批。

---

## 2. 已验证的本机环境与探针实测结论

以下结论均已在本机实测验证，实施时必须严格遵守，避免返工：

### 2.1 系统与 `agy` CLI 实测（Windows `26H2`，Build `26300.9457`）

- **Windows 沙箱已解锁**：在 Windows `26H2` 下，直接运行默认权限模式的 `agy` 已可自动完成工作区内 `write_file` 与沙箱内 `run_command`（探针冷启动初始化沙箱约 31s，热态约 7s，零 `denied_actions`）。
- **不要硬传 `--mode auto`**：实测账号下传入 `--mode auto` 会输出 `warning: --mode auto is not available for this account; continuing in the default mode.`。因此：
  - 默认模式：**不传 `--mode auto`**（直接走默认沙箱模式），或按需显式指定 `accept-edits`；
  - 放行全部工具（用户显式 `--turbo` 或飞书审批通过后续跑）：传 `--dangerously-skip-permissions`。
- **参数顺序硬约束**：`-p` 会直接把紧跟其后的参数当作 prompt！**必须把所有开关放在 `-p` 之前**：
  ```text
  agy --output-format stream-json --print-timeout <N>s [-r <conversation_id>] [--dangerously-skip-permissions] -p <prompt>
  ```
- **真实 NDJSON 事件结构**（每行一个 JSON）：
  - 初始化帧：
    `{"event":"init","conversation_id":"<uuid>","init":{"cwd":"...","tools":[...],"permission_mode":"..."}}`
  - 进度帧：
    `{"event":"step_update","step_update":{"conversation_id":"...","step_index":2,"state":"ACTIVE|DONE|ERROR","step_type":"user_input|tool|agent_response|system_message", ...}}`
    - `step_type == "tool"` 时含 `tool_name` 与 `tool_info`（`parameters.CommandLine`、`output`、`error.message`）；
    - `step_type == "agent_response"` 时含 `text_delta`；
  - 结束帧：
    `{"event":"result","result":{"conversation_id":"<uuid>","status":"SUCCESS|...","response":"...","duration_seconds":...,"num_turns":...,"usage":{...},"denied_actions":[{"action":"command","display_name":"Bash"}]}}`
  - **会话续接**：传入 `-r <conversation_id>` 可精准沿用同一对话历史（实测 `num_turns` 递增且记忆前轮上下文）。
- **`agy usage --json` 真实结构**：
  - 返回 `command.data.groups[]`，其中 `"name": "Gemini Models"` 包含 `buckets[]`：
    - `id: "gemini-weekly"` / `name: "Weekly Limit Remaining"` / `remaining_fraction`（0–1 浮点） / `reset_time`（ISO-8601 UTC，如 `2026-12-13T01:26:36Z`）
    - `id: "gemini-5h"` / `name: "Five Hour Limit Remaining"` / `remaining_fraction` / `reset_time`

### 2.2 `ego-browser` 实测（`0.6.4.33`，Chromium `158` / Node `v26.13` / skill `v2.2.1`）

- **PowerShell / Windows 进程调用规范**：
  - 禁止通过 `-e` 传递多行脚本或含中文/双引号的代码；
  - 必须将脚本写入 **UTF-8 无 BOM** `.mjs` 文件，使用正斜杠 `file:///...` 路径执行：
    `ego-browser nodejs -e "await import('file:///C:/.../script.mjs')"`
  - `page.screenshot({ path })` 中的 `path` 也必须使用正斜杠绝对路径。
- **专用 Space 生命周期复用**：
  - `listTaskSpaces()` 按 `name === "svior-gemini"` 查找：
    - 不存在：`await taskSpace("svior-gemini")`
    - `ownership === "user"`：`await claimTaskSpace(entry.id)`
    - `ownership === "agentDelegatedToUser"`：`await takeOverTaskSpace(entry.id)`
    - 否则：`await taskSpace(entry.id)`
  - 获取或收编页面：`(await task.pages())[0] ?? await task.adopt((await task.tabs())[0].page)`（若无 tab 则 `await task.newPage()`）。
  - 正常结束本轮交互时调用 `await task.finish({ keep: [page.label] })`，下轮 `claimTaskSpace` 后即可原封不动接续当前 `https://gemini.google.com/app/<chat_id>` 会话。
  - 需要用户登录 / 过人机验证时，截图并调用 `await task.handOff()`，**不要调用 `finish()`**，也不得绕过人机校验。
- **Gemini 网页 DOM 实测避坑**：
  - **输入框定位**：未水合前 ~3 秒是 `<textarea placeholder="问问 Gemini">`，水合后真实输入框为 **`rich-textarea .ql-editor[contenteditable="true"]`**。页面中存在隐藏节点 `.ql-clipboard[contenteditable="true"]`，**严禁使用裸 `[contenteditable="true"]`**。
  - **完成判定**：页面全局存在常驻的 `mat-progress-spinner` 与 `[aria-busy="true"]`（实测回答完成后依然为 `true`），**不可作为生成中依据**。可靠完成条件必须同时满足：
    1. `document.querySelectorAll('model-response').length > prevRespCount`；
    2. 停止按钮（`button[aria-label*="Stop"], button[aria-label*="停止"]`）消失；
    3. 最新一条 `model-response` 内出现操作栏复制按钮（`button[aria-label*="复制"], button[aria-label*="Copy"], copy-button`），且正文连续 2 次轮询（1s 间隔）不再变化。
  - **正文提取**：取最新 `model-response` 内的 `.markdown` 或 `message-content` 的 `innerText`（直接取 `model-response.innerText` 会附带 `"Gemini 说\n\n"` 前缀）。

### 2.3 飞书权限前置条件

- 已确认飞书开放平台应用开通：`im:message:update`（流式更新卡片 `PATCH /im/v1/messages/:id`）与 `im:resource`（上传截图 `POST /im/v1/images`）。

---

## 3. 总体架构与职责边界

```mermaid
flowchart LR
    Phone["手机飞书（单聊）"] <-->|WebSocket 长连接 / Card 2.0 / 图片| Cloud["云端 svior (Python)"]
    Cloud -->|跳过防抖 & 主会话隔离| Bridge["LocalBridgeService\nsvior/local_bridge.py"]
    Bridge -->|SQLite KV 轻量路由表| KV[("bridge:msg_routes\nbridge:user_state")]
    Bridge <-->|"/api/nodes/ws\n(tool_call / rpc_progress / rpc_image / cancel_action)"| Desktop["Windows svior-desktop (Rust)"]
    Desktop -->|独立工作区白名单| AGY["agy.exe\n(--output-format stream-json / usage)"]
    Desktop -->|专用 Space: svior-gemini| EGO["ego-browser.exe\n(gemini.google.com)"]
```

### 核心架构不变量

1. **完全隔离主对话上下文**：`/gem`、`/agy`、`/shot`、`/quota`、`/cancel` 与引用回复续聊 **不写入** `context_entries`、**不进入** `RuntimeEngine`、**不占用** `chat_slots` / `session_locks`。
2. **保护 KV-Cache 前缀**：`svior-desktop` 通过 `hello.capabilities` 声明桥接能力，**不注册为普通 LLM `ToolDescriptor`**，确保 `Svior` 主模型的静态 `system + tools` 前缀保持字节级稳定。
3. **单一配置来源**：工作区白名单与节点连接复用 `svior-desktop` 既有配置（`ClientConfig.workspaces`），飞书侧禁止传入任意绝对路径。
4. **单向多媒体边界**：一期仅支持服务端向飞书推送图片/文本卡片，暂不做飞书手机端发图或传文件给本地工具。

---

## 4. `/api/nodes/ws` 增量协议设计（向后兼容）

在现有 `hello` / `welcome` / `ping` / `pong` / `tool_call` / `probe_artifact` / `rpc_result` 之上做最小增量扩展：

### 4.1 `hello` 帧扩展

```json
{
  "type": "hello",
  "node_id": "win_pc",
  "os": "windows-x86_64",
  "hostname": "...",
  "workspaces": ["svior", "svior-desktop"],
  "capabilities": ["agy_run", "agy_quota", "ego_gem", "ego_shot"],
  "tools": [ ... ]
}
```

### 4.2 新增流式与控制帧

| 方向 | `type` | 关键字段 | 说明 |
| --- | --- | --- | --- |
| Node → Cloud | `rpc_progress` | `action_id`, `stage`, `text`, `workspace`, `workspace_path`, `conversation_id`, `tool_name` | 阶段/增量文本回推（边缘端适度节流，云端再按飞书频控节流刷卡） |
| Node → Cloud | `rpc_image` | `action_id`, `mime` (`"image/png"`), `data_b64`, `caption`, `reason`, `url` | 运行中触发的即时截图（如 `/gem` 60s 看门狗或 `needs_login`），最大 8MB |
| Cloud → Node | `cancel_action` | `action_id` | 立即终止正在运行的子进程并释放对应资源锁 |

### 4.3 四个桥接工具契约

1. **`agy_quota`**（只读，无锁，建议超时 25s）
   - 入参：`{}`
   - 返回 `rpc_result.data`：`agy usage --json` 解析后的完整 JSON 对象。
2. **`agy_run`**（按工作区别名加锁，默认超时 600s，上限 900s）
   - 入参：`{"workspace": "svior", "prompt": "...", "conversation_id": "可选", "mode": "default|accept-edits|turbo", "timeout_secs": 600}`
   - 返回 `rpc_result.data`：
     ```json
     {
       "conversation_id": "uuid",
       "workspace": "svior",
       "workspace_path": "d:\\project\\svior",
       "status": "SUCCESS",
       "response": "已脱敏最终回复",
       "duration_seconds": 12.3,
       "num_turns": 1,
       "usage": {},
       "denied_actions": [],
       "denied_commands": [],
       "stderr_warning": "",
       "cancelled": false
     }
     ```
3. **`ego_shot`**（只读，**不加 `ego_busy` 写锁**，超时 35s）
   - 入参：`{"full_page": false, "space_name": "svior-gemini"}`
   - 返回 `rpc_result.data`：`{"mime": "image/png", "data_b64": "...", "url": "...", "title": "...", "size": 70745}`
4. **`ego_gem`**（全局 `ego_busy` 写锁，默认超时 300s，看门狗 60s）
   - 入参：`{"prompt": "...", "new_chat": false, "timeout_secs": 300, "watchdog_secs": 60, "space_name": "svior-gemini"}`
   - 过程帧：
     - `rpc_progress`：`started` / `sent` / `generating`（附最新预览文本）
     - `rpc_image`：`watchdog_60s`（满 60s 未结束时触发）或 `needs_login`（需登录/人机验证时触发）
   - 返回 `rpc_result.data`：`{"response": "...", "url": "...", "elapsed_secs": 18.4, "needs_login": false, "reason": "", "cancelled": false}`

---

## 5. Windows 边缘端设计（`d:\project\svior-desktop`）

### 5.1 文件拆分与接线

- 新增 `src-tauri/src/local_bridges.rs`
- `src-tauri/src/lib.rs` 导出 `pub mod local_bridges;`
- `src-tauri/src/node_engine.rs`：
  - `NodeExecutor` 持有 `bridge: Arc<BridgeState>`；
  - `hello_manifest()` 写入 `"capabilities": ["agy_run", "agy_quota", "ego_gem", "ego_shot"]`；
  - 新增 `handle_frame_streaming(&self, frame: &Value, progress_tx: mpsc::UnboundedSender<Value>) -> Option<Value>`：
    - `"cancel_action"` → 触发 `self.bridge.cancel(action_id)`；
    - `"tool_call"` 命中上述 4 个桥接工具 → 交由 `local_bridges` 异步执行并流式往 `progress_tx` 推送帧；
    - 其余 `tool_call` / `probe_artifact` 保持原有实现不变；
    - 保留 `handle_frame(&self, frame: &Value)` 兼容既有单元测试；
  - `run_single_ws_session()` 增加异步发送通道转发 `progress_tx` 产出的 `rpc_progress` / `rpc_image` 帧，确保流式输出与心跳互不阻塞。

### 5.2 关键实现细节

1. **环境变量继承与隔离**：
   - `agy.exe` 与 `ego-browser.exe` 依赖用户的 `PATH`、`USERPROFILE`、`APPDATA`、`LOCALAPPDATA`、`TEMP` 与本地登录凭据，**绝不能调用 `cmd.env_clear()`**；
   - 继承父进程环境后仅显式 `.env_remove(...)` `SVIOR_API_KEY`、`SVIOR_FEISHU_APP_SECRET`、`SVIOR_NODE_TOKEN`、`SVIOR_EMBED_API_KEY`；
   - 全部子进程设置 `CREATE_NO_WINDOW`（`0x08000000`）与 `kill_on_drop(true)`。
2. **并发锁与 RAII 释放**：
   - `agy_busy: Mutex<HashMap<String, ActiveTaskMeta>>`：按工作区别名加锁；冲突时立即返回 `{"ok": false, "error": "busy", "data": {"busy": true, "workspace": ..., "active_action_id": ..., "summary": ...}}`。
   - `ego_busy: Mutex<Option<ActiveTaskMeta>>`：仅 `ego_gem` 获取；`ego_shot` 不加锁，且当发现空间 `ownership === "agent"`（说明 `/gem` 正在运行）时，**只读取/截图，绝不调用 `task.finish()`**。
   - 使用 RAII `Drop` Guard 确保无论正常结束、超时、panic 还是 `cancel_action` 强杀子进程，锁与临时 `.mjs`/`.png` 文件都会立刻清理。
3. **边缘端脱敏 `redact_credentials(text: &str) -> String`**：
   - 使用确定性扫描逻辑（不引入新 crate）掩码常见凭据格式：`sk-...`、`Bearer ...`、`AIza...`、`ghp_...`、`xox[baprs]-...` 及 `KEY/TOKEN/SECRET/PASSWORD=...` 赋值的右侧值。

---

## 6. 云端飞书与路由设计（`d:\project\svior`）

### 6.1 协议与渠道底层扩展

- **`svior/nodes.py`**：
  - `_register_hello()` 持久化 `manifest["capabilities"]`；
  - 新增 `online_node_for_capability(capability: str) -> str | None`、`node_workspaces(node_id: str) -> list[str]`；
  - 新增 `call_streaming_tool(...)`（支持 `5.0..900.0`s 超时与异步 `on_progress` 回调，WS 读循环通过 `asyncio.create_task` 调度回调，不阻塞心跳）与 `cancel_action(node_id, action_id)`。
- **`svior/secrets.py`**：
  - 新增 `redact_common_credentials(text: str, extra_secrets: Iterable[str] = (), placeholder: str = "[REDACTED]") -> str`，串联配置已知密钥与通用凭据正则掩码。
- **`svior/channels/feishu.py`**：
  - `handle_im_payload()` 在 `channel_msg.raw` 中透传 `"parent_id"` 与 `"root_id"`；
  - 新增 `build_status_card(text, *, title="", template="wathet", cancel_token="")`（运行中附「停止任务」回调按钮 `{"action": "cancel_bridge", "token": cancel_token}`）；
  - 新增 `send_card()`、`patch_card()`（`PATCH /open-apis/im/v1/messages/{message_id}`）、`upload_image()`（`POST /open-apis/im/v1/images`，multipart `image_type="message"`）、`send_image()`；
  - `handle_card_action_payload()` 新增 `cancel_bridge` 分支（校验 `open_id` 权限并触发 `on_cancel(token)`）。

### 6.2 飞书指令集、路由与隔离（新增 `svior/local_bridge.py`）

- **指令解析 `parse_bridge_command(text)`**（兼容 `/` 与 `\` 前缀，大小写不敏感）：
  - `/gem <内容>`：在专用 Space 续聊 Gemini
  - `/gem new <内容>`：新建 Gemini 对话
  - `/agy use <别名>`：切换默认工作区别名
  - `/agy [new] [@别名] [--turbo] <任务>`：在工作区执行 AGY（默认复用该工作区最近一次 `conversation_id`；带 `new` 开新会话；标志顺序不限）
  - `/shot [full]`：截取 `svior-gemini` 当前页（可选全页）并发送独立图片消息
  - `/quota`：查询账号额度（高亮展示 **Gemini Models** Weekly & 5-Hour 剩余比例 + `UTC+8` 重置时间）
  - `/cancel [gem|agy|@别名]`：取消目标运行中任务（未指定参数且仅有 1 个活动任务时直接取消该任务）
- **引用回复自动续聊（无前缀）**：
  - 在 SQLite `kv` 表保存 `bridge:msg_routes`（仅保留最近 500 条）：`feishu_msg_id -> {"kind": "gem"|"agy", "workspace": "...", "conversation_id": "...", "ts": ...}`；
  - 当收到普通文本但带有 `raw.parent_id` 且命中 `bridge:msg_routes` 时，**自动按原卡片对应的 `/gem` 或 `/agy @workspace` 通道续聊**，无需重复输入命令前缀。
- **单聊与白名单校验**：
  - 仅响应单聊（`not message.is_group`）且 `sender_id in (admin_users | allowed_users)`；群聊或其他用户触发桥接命令时直接礼貌拒绝或忽略。
- **流式卡片与拆卡**：
  - 收到 `/gem` 或 `/agy` 时立即发出初始状态卡片（`/agy` 首行**必须明确展示**当前 `**工作区**：\`@别名\`` 与本机路径）；
  - `patch_card` 节流间隔 `>= 1.6s`，结束或失败时立即刷新最终卡片（去掉停止按钮）；正文超过 3600 字符自动拆分后续卡片，且每张机器人发出卡片的 `message_id` 均写入 `bridge:msg_routes`。
- **AGY 档位 1 安全策略**：
  1. 若命令包含 `--turbo` 或任务描述命中高危破坏性操作模式（如 `rm -rf`、`git push --force`、`git reset --hard`、`Remove-Item ... -Force`、`del /s`、`format `、`reg delete`、`drop table` 等），先通过 `app.engine.approvals.request(...)` + `app.feishu.send_approval_card(...)` 弹窗确认；
  2. 执行结束后若 `result.denied_actions` 非空，在卡片中列出被拦截命令（脱敏后）并推送飞书审批卡片，用户点击 **「批准执行」** 后自动以同一 `-r <conversation_id>` + `--dangerously-skip-permissions` 无缝续跑并在原卡片继续刷新进度。
- **接线点（`svior/app.py`、`svior/chat_router.py`）**：
  - `SviorApp._start_services()` 初始化 `self.local_bridge = LocalBridgeService(self)` 并把 `on_cancel=self.local_bridge.handle_cancel_callback` 传入 `FeishuChannel`；
  - `ChatRouter.on_message()` 检测到 `app.local_bridge.is_bridge_message(message)` 时**跳过防抖合并**；
  - `ChatRouter.handle_message()` 在 `/approve` `/deny` 之后、进入 `chat_slots` / `session_locks` / `ConversationService` 之前优先检查 `await app.local_bridge.try_handle(message)`，命中则直接 `return`。

---

## 7. 面向 `/swarm` 的并行拆分建议

为避免多 Agent 同时改同一文件发生写冲突，推荐按如下 4 个互不重叠的写边界拆分：

| Worker | 负责目录/文件 | 交付与本地自检 |
| --- | --- | --- |
| **Worker 1（Rust 边缘端）** | `svior-desktop/src-tauri/src/local_bridges.rs`<br>`svior-desktop/src-tauri/src/node_engine.rs`<br>`svior-desktop/src-tauri/src/lib.rs` | 实现 4 个桥接工具、锁与取消、脱敏、流式 WS 发送与 Rust 单测；运行 `cargo test --manifest-path d:\project\svior-desktop\src-tauri\Cargo.toml` 全绿 |
| **Worker 2（Python 底层协议与飞书通道）** | `svior/svior/nodes.py`<br>`svior/svior/secrets.py`<br>`svior/svior/channels/feishu.py` | 扩展 `capabilities`、`call_streaming_tool`、`cancel_action`、`redact_common_credentials`、`parent_id`、`patch_card`、`upload_image`/`send_image`、`cancel_bridge` 回调 |
| **Worker 3（Python 桥接路由与编排）** | `svior/svior/local_bridge.py`<br>`svior/svior/app.py`<br>`svior/svior/chat_router.py` | 实现指令解析、引用回复路由、SQLite KV 持久化、节流刷卡、档位 1 审批续跑、`/quota` UTC+8 格式化与 `ChatRouter` 分流（需对齐 Worker 2 接口签名） |
| **Worker 4（回归测试与文档验收）** | `svior/tests/test_phase41_local_bridges.py`<br>`svior/README.md` | 编写覆盖全链路 WebSocket + Mock 飞书 API 回归用例，运行 `uv run pytest -q` 验证零回归并更新 `README.md` 索引 |

> **协作提示**：Worker 3 依赖 Worker 2 暴露的新增方法签名（`NodeRegistry.call_streaming_tool` / `cancel_action`、`FeishuChannel.send_card` / `patch_card` / `send_image`、`redact_common_credentials`），建议 Worker 2 先就位或按第 6 节接口约定并行推进后联调。

---

## 8. 验收标准与验证命令

1. **Rust 边缘端单元测试**（`d:\project\svior-desktop`）：
   - `cargo test --manifest-path src-tauri/Cargo.toml`
   - 覆盖：`agy` stream-json 解析（`init` / `step_update` / `result` / `denied_actions` / `CommandLine`）、`redact_credentials`、`agy_busy` 冲突拒绝、`cancel` 通知、`hello_manifest.capabilities`、原有路径逃逸与幂等账本测试不退化。
2. **Python 后端与端到端联调回归**（`d:\project\svior`）：
   - `uv run pytest -q`
   - 新增 `tests/test_phase41_local_bridges.py` 覆盖：指令解析、单聊/白名单拦截、引用回复续聊、`context_entries` 零污染、实时 `/api/nodes/ws` 端到端 `/quota` / `/shot` / `/gem`（含 60s `rpc_image` 插队上传）/ `/agy`（首行工作区提示、`denied_actions` 飞书审批自动续跑、`/cancel` 中断）、日志脱敏。
   - 测试全程隔离在 `tmp_path`，不触碰仓库内 `data/svior.db` 与 `svior.json`。
