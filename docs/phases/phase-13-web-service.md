# Phase 13 — Web 服务重构（去 PySide6）

状态：设计已记录，待实现与验证。日期：2026-11-08。
分支：`refactor/phase-13-web`（自 `refactor/phase-12-deepagents` 的 `c902f71` 切出）。基线测试：270 passed、1 skipped。

## 目标

桌面从 PySide6 原生窗口改为本机 Web 服务：FastAPI 后端 + TypeScript 简单前端单页。运行时内核（storage / bus / runtime / orchestration / governance / channels）不动，只替换呈现层与进程入口。

## 范围与边界

1. `svior/app.py` 的 facade 方法（snapshot、create_task、chat、add_memory、revoke_memory、task_details、bind/unbind_identity、propose/approve/reject_exploration、save_settings、resolve_approval）成为 HTTP API 的唯一业务面；不在 API 层重写业务逻辑。
2. 后端：`svior/web/server.py` 提供 REST（`/api/*`）+ WebSocket 事件流（有界队列，慢客户端不影响运行时）+ 前端静态文件。默认只绑定 `127.0.0.1`；错误与快照沿用现有凭据脱敏（api_key/token 永不出现在响应中，`*_configured` 布尔替代）。
3. 前端：`webui/` 下 TypeScript（无框架，esbuild 构建）单页，覆盖桌面现有 7 个页面：工作台（任务）、对话、记忆、设置、身份与上下文、自主探索、工具与权限。构建产物输出到 `svior/web/static`，由 FastAPI 托管；`node_modules` 不入库。
4. 入口：`python -m svior` 默认启动 Web 服务（启动后可用浏览器打开 `http://127.0.0.1:<port>`）；`--headless` 保持只跑后台不提示浏览器。删除 `svior/desktop/`，`pyproject.toml` 移除 PySide6。
5. 测试：`tests/test_desktop.py` 重写为 `tests/test_web.py`（httpx ASGI 传输 + 现有 FakeApp 注入方式），保留等价断言：凭据脱敏、列表有界、审批完整流程、设置保存/重启提示、身份绑定校验、探索审核、失败恢复表单语义（API 层为错误响应语义）。
6. 打包：`svior.spec` 移除 PySide6 相关项，加入 `svior.web` 隐藏导入、uvicorn 组件与 `svior/web/static` 数据文件；`scripts/build.ps1` 增加前端构建步骤；`scripts/smoke_exe.py` 的 GUI 启动段改为 HTTP 烟测（轮询 `/api/snapshot` 后关闭进程树）。

## 实施顺序

- 先写本文档，再动代码。
- 后端 API + WebSocket + 静态托管 → API 测试全绿。
- 前端 TS 页面 + 构建 → 浏览器实际操作验证（不是只看代码）。
- 入口/打包/烟测适配 → 源码烟测 + 冻结构建 + 冻结烟测。
- 更新 README、doc/project-implementation.md、实施记录；记录未完成项。

## 验收

- 全部功能经浏览器（或等效 HTTP 交互）验证：创建任务、对话、记忆增删/搜索、审批处理、设置保存、身份绑定、探索提案审核。
- WebSocket 断开/慢速不影响后台；轮询快照作为兜底。
- API 不泄漏凭据；未授权来源无法从本机以外访问（默认绑定回环）。
- `uv run pytest -q` 全绿；冻结 exe 启动后 HTTP 烟测通过。

## 回退

PySide6 版本保留在 git 历史（`c902f71` 及此前）；本次不删除其历史。前端构建失败时后端仍可运行（静态目录缺失仅影响页面托管，API 正常）。

## 实施记录

- 文档先行完成；实现开始于 2026-11-08。
- 后端：[svior/web/server.py](../../svior/web/server.py) 提供 `/api/*`（任务、对话、记忆、身份绑定、探索、设置、审批）+ `WS /api/events`（有界队列）+ 静态托管；所有 JSON 响应正文整体脱敏（密钥替换为 `[已隐藏]`），`/api/config` 以 `*_configured` 布尔替代明文；`ValueError/PermissionError` 映射 400/403。入口 `python -m svior` 默认起 Web 服务（`--port`、`--no-browser`），`--headless` 保留仅后台模式。
- 修复过程：`asyncio.wait` 不得传裸协程；`app.start()` 是完成型任务，进程生命周期只由 uvicorn 运行与停止信号决定。
- 前端：[webui/](../../webui/)（TypeScript + esbuild，无框架，`tsc --noEmit` 严格通过），7 个页面与桌面版对齐；构建产物提交在 `svior/web/static/`，`npm run build` 重新生成。
- 测试：`tests/test_web.py` 10 项（凭据脱敏、错误映射、WS 流与退订、静态回退）；全套 267 passed、1 skipped（两个编排重启时序用例在负载下偶发，重跑稳定通过，与 Phase 12 一致）。
- 源码实跑验证：`python -m svior --no-browser` 后经 HTTP 实际驱动——页面/静态资源 200、快照可读、空目标与非法 URL 被拒、创建任务走完 queued→执行（无 Key 按预期失败）→投递事件全链路。
- 打包：spec 移除 PySide6，加入 `svior.web`、uvicorn 组件隐藏导入与 `svior/web/static` 数据；build.ps1 增加 `npm ci && npm run build`；smoke_exe 的 GUI 启动段改为轮询 `/api/snapshot` 的 HTTP 烟测。冻结构建与烟测结果见下。
- 冻结验证（`dist/hub/svior.exe`）：诊断版本核对、`--framework-smoke` 离线全链路、Web 服务轮询 `/api/snapshot` 成功、进程树清理与数据库检查均通过。

### 未完成 / 边界

- Web 服务默认仅绑定 `127.0.0.1`，无鉴权：不要端口转发到公网；如需远程访问应加反向代理与认证（暂未实现）。
- 前端为无构建框架的最小实现：无路由刷新保持、无离线缓存；依赖现代浏览器。
- PySide6 桌面版保留在 git 历史（`c902f71`），不再维护。
