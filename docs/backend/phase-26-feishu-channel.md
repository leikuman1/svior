# Phase 26 — 飞书自建应用长连接通道、交互式审批卡片与设置页清晰化

## 1. 背景与目标

对于部署在国内 Linux 服务器上的个人 AI 中枢，Telegram Bot 需要额外代理链路，且传统 Webhook 机器人需要公网域名、HTTPS 证书与回调公网暴露。  
Phase 26 选择接入 **飞书企业自建应用官方 WebSocket 长连接（`lark-oapi`）**，在不暴露任何公网端口、不依赖代理的前提下实现：

1. **零公网配置双向对话**：私聊 / 群聊 `@机器人` 或 `/svior` 均可实时收发消息，回复自动包装为飞书 Card 2.0 Markdown 卡片并按字数分段；
2. **交互式卡片审批（Card 2.0 Callback）**：当主会话或后台任务触发高危工具审批（如 `bash`）时，自动向飞书管理员推送带 `批准执行` / `拒绝` 按钮的交互卡片，点击后在 3 秒内回写审批状态并就地刷新卡片（同时保留 `/approve <id>` / `/deny <id>` 文本兜底）；
3. **同事式连发防抖（Debounce）与安静推送**：短时间连续发送的多条飞书消息在 `debounce_seconds`（默认 `1.8s`）窗口内合并为一次推理，避免连发多条碎消息重复触发 LLM；控制指令（`/approve`、`/deny`、`/task`）自动绕过防抖即时生效；后台任务完成后仅在终态安静推送结果卡片；
4. **严格作用域与权限隔离**：
   - 飞书管理员私聊（`feishu:u:<open_id>` 且命中 `admin_users`）共享主人 `local` 记忆作用域与默认权限规则；
   - 普通用户私聊默认只读且记忆独立，需显式身份绑定（`feishu` + `ou_...`）才共享主人记忆（且绑定不提升工具权限）；
   - 群聊（`feishu:g:<chat_id>`）必须命中 `allowed_groups` 且 `@机器人` 才响应，且始终只读、记忆隔离；
5. **前端设置页与身份页增强**：
   - 新增「飞书机器人」配置区块（App ID、App Secret、连发防抖、管理员 `open_id`、群聊白名单、实时连接状态与 `last_seen_open_id` 一键填入管理员按钮）；
   - 将 **Embedding（向量检索）API** 从折叠的进阶区域提升为独立一级区块，清晰展示模型名、独立 Endpoint 与 API Key（留空继承主模型）；
   - 「身份绑定」页支持选择 `feishu (ou_...)` 与 `qq` 通道，并在状态概览中新增 KV-Cache 命中率与飞书连接状态；「全局任务」支持按 `飞书` 来源筛选。

---

## 2. 核心变更清单

| 模块 | 文件 | 变更内容 |
| --- | --- | --- |
| 依赖 | `pyproject.toml`, `uv.lock` | 引入官方 SDK `lark-oapi` |
| 配置与脱敏 | `svior/config.py`, `svior/web/server.py`, `svior/runtime/engine.py`, `svior/app.py` | 新增 `FeishuConfig`（支持环境变量 `SVIOR_FEISHU_APP_SECRET`），`/api/config` 输出 `app_secret_configured` 永不返回明文密钥，全链路事件/响应脱敏 |
| 飞书通道 | `svior/channels/feishu.py`, `svior/channels/__init__.py` | `FeishuChannel`：独立守护线程 + 隔离事件循环运行 `lark_oapi.ws.Client`（规避与 Uvicorn 主循环冲突），缓存 `tenant_access_token`，支持 `text`/`post` 解析、Card 2.0 Markdown 发送、审批卡片发送与 `card.action.trigger` 回调校验 |
| 路由与治理 | `svior/app.py`, `svior/governance.py`, `svior/context.py` | 连发消息防抖合并、`/approve` 绕过防抖、`approval_requested` 主动推送飞书卡片、后台任务完成安静推送、`feishu:u:`/`feishu:g:` 治理规则与 `ou_...` 身份绑定 |
| WebUI | `webui/src/features/secondary/SettingsView.tsx`, `IdentityView.tsx`, `GlobalTasksView.tsx`, `App.tsx`, `types/api.ts` | 飞书设置面板 + 一键填入管理员 `open_id`、Embedding API 独立展示、飞书身份绑定与任务来源筛选，构建输出至 `svior/web/static/` |
| 测试 | `tests/test_phase26_feishu.py` | 覆盖入站解析/白名单/去重、卡片审批鉴权与就地更新、`tenant_access_token` 缓存、作用域隔离、连发防抖合并、主动审批推送与密钥脱敏 |

---

## 3. 飞书开放平台配置指南（企业自建应用 · 长连接模式）

> 无需公网域名、无需端口映射、无需代理，10 分钟即可完成配置。

1. **创建企业自建应用**：打开 [飞书开放平台](https://open.feishu.cn/app) → 创建企业自建应用 → 在「凭证与基础信息」复制 **App ID** 与 **App Secret**。
2. **开启机器人能力**：左侧「添加应用能力」→ 添加「机器人」。
3. **配置权限管理（开通以下权限）**：
   - `im:message`（获取与发送单聊、群组消息）
   - `im:message.p2p_msg:readonly`（读取用户发给机器人的单聊消息）
   - `im:message.group_at_msg:readonly`（接收群聊中 `@机器人` 消息）
   - `im:message:send_as_bot`（以应用身份发消息）
4. **配置事件与回调（全部选「使用长连接接收」）**：
   - 「事件与回调」→「事件配置」→ 订阅方式选择 **使用长连接接收事件** → 添加事件 `接收消息 (im.message.receive_v1)`。
   - 「事件与回调」→「回调配置」→ 订阅方式选择 **使用长连接接收回调** → 添加回调 `卡片回传交互 (card.action.trigger)`。
   - *提示：飞书后台保存长连接配置前，需先在 Svior 中填入 App ID/Secret 并重启服务让长连接在线一次，后台检测在线后即可保存成功。*
5. **发布应用版本**：在「版本管理与发布」创建版本并发布（个人租户一般可立即生效，将自己设为可用范围）。
6. **在 Svior 中绑定管理员**：
   - 打开 Svior WebUI →「设置」→「飞书机器人」：勾选启用、填入 App ID 与 App Secret，保存并重启服务（如 `systemctl --user restart svior.service`）。
   - 在飞书里给机器人发一条任意私聊消息（首次未在白名单不会回复，但 Svior 会自动记录你的 `ou_...` Open ID）。
   - 刷新 Svior 设置页，点击 **「一键填入管理员」** 并保存（实时生效，无需二次重启），即可正常私聊对话并接收交互式审批卡片。

---

## 4. 验证记录

- 前端检查与构建：`cd webui && npm run check && npm run build` 零类型错误，产物更新至 `svior/web/static/`。
- 本地后端测试：`uv run pytest -q tests/test_phase26_feishu.py` 与全量回归全部通过；`uv run python scripts/run_eval.py --mode mock` 6/6 全通过。
- 云端部署验证：通过 `git push origin main` + `ssh svior-agent '~/deploy.sh'` 同步至 Debian 12 服务器，自动通过清华源安装 `lark-oapi` 并重启 `svior.service`，服务端测试与 `/api/config` 脱敏验收通过。
