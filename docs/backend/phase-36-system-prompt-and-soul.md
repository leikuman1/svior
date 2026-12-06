# Phase 36 — 顶层 System Prompt 重设计与 `SOUL.md` 灵魂人格引擎

## 背景与目标

在完成 Phase 34 & 35 架构重构与依赖瘦身后，Phase 36 聚焦对话体验与指令遵循质量：
1. **顶层 System Prompt 重设计**：替换原先扁平英文拼接的长句子，借鉴大厂分层协议风格，以紧凑 XML 结构（`<identity>` / `<soul>` / `<instructions>` / `<tools>` / `<user_context>`）明确指令层级、不可信数据边界、证据优先与工具纪律；同时将 `system-reminder` 说明精简为 `<instructions>` 内的一句高密度规则，避免占用过多顶层 token，并保证静态前缀逐字节稳定（保护 KV-Cache）；
2. **独立 `SOUL.md` 情感陪伴与轻二次元人格**：在数据目录引入 `<data_dir>/SOUL.md`，支持自定义助手名称（默认 `Svior`）与 4 套内置轻量人格预设，实现“日常聊天有温度与轻二次元灵动感、写代码排障自动切换严谨工程模式”的场景自适应。

---

## 核心实现

### 1. `SOUL.md` 存储、预设与安全净化（`svior/soul.py`）
- **持久化路径**：`<data_dir>/SOUL.md`（原子写 `SOUL.md.tmp -> replace`），启动加载后驻留内存（`cached_text()` 零磁盘 I/O，保障 KV-Cache 稳定）。
- **向后兼容迁移**：首次启动若 `SOUL.md` 不存在，若旧配置中存在用户自定义的 `identity.persona` 则自动迁移写入 `SOUL.md`，否则自动初始化为默认 `companion` 预设。
- **防注入与边界控制**：限制上限 `8,000` 字符，保存与读取均经 `sanitize_system_reminders` 清洗，防止伪造运行时提醒标签。
- **4 套内置轻量预设**：`轻二次元搭档（默认）`、`温柔治愈系`、`冷静犀利搭档`、`极简专业助手`。
- **热重载 API**：新增 `GET /api/soul` 与 `PUT /api/soul`（`Cache-Control: no-store`），修改后下一轮对话立即生效、无需重启。
- **Phase 37 UI 方案 A 字段预留**：`IdentityConfig` 新增 `avatar_url` 与 `greeting` 可选字段（默认空），默认名称升级为 `Svior`。

### 2. 紧凑分层顶层 System Prompt（`svior/runtime/prompts.py`）
- `<identity>`：注入自定义名称（空值自动回退 `Svior`）。
- `<soul>`：按原样注入 `SOUL.md`（若用户主动清空则自动省略，不占空块）。
- `<instructions>`：4 条高信噪比核心规则（指令优先级与单句 `system-reminder` 处理说明 / 不可信数据隔离 / 证据优先不编造 / 云端路径与 Shell 审批边界）。
- `<tools>`：按实际绑定工具条件拼接（仅在绑定对应工具时输出记忆纪律、后台任务纪律、本机边缘节点清单或按需外部工具目录，零废话 token）。
- `<user_context>`：直接以清晰列表注入 `ContextHub` 常驻偏好，去掉原先 `json.dumps` 造成的 `\n` 转义与 token 膨胀。

### 3. 设置页「身份与灵魂」（`webui/src/features/settings/IdentityPanel.tsx`）
- 导航项更新为「身份与灵魂」（路由保持 `#/settings/identity` 兼容）。
- 提供助手名称自定义输入框、`SOUL.md` 4 预设一键载入按钮、Markdown 编辑器与实时字数统计（`n / 8000`），与统一保存栏联动，一次点击同时提交名称与 `SOUL.md` 变更。

---

## 验收结果

- **后端全量回归**：`tests/test_phase36_prompt_and_soul.py` 新增 `SOUL.md` 初始化/旧人格迁移/防注入清洗、顶层 Prompt 分层结构、以及 `/api/soul` 与运行时前缀热重载测试；`uv run pytest -q` 全绿（含 Phase 29 安全防注入测试与 `test_framework_runtime.py`）。
- **前端构建**：`npm run check`（0 TS 错误）+ `npm run build` 产出至 `svior/web/static/`。
- **真实浏览器全链路验收**（独立临时服务 `127.0.0.1:18771`，`1440×900` 浅/深双色 + `390×844` 移动端）：
  - `0` JS Console 错误、`0` 失败请求、`0` 页面级横向溢出；
  - 右侧 `上下文` 检视器实测新版 `System Prompt` 约 `~732 tok`，包含 `<identity>` / `<soul>` / `<instructions>` 且无转义 `\n`；
  - 在 `#/settings/identity` 修改名称为 `Svior-Chan` 并切换「温柔治愈系」预设后点击保存（`POST /api/settings` 与 `PUT /api/soul` 均返回 `200`），刷新页面后持久化完全一致。
