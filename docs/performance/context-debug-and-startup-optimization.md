# Svior 性能优化报告：上下文窗口切换与首屏冷启动（Phase 34 & Phase 37）

## 一、上下文窗口加载优化（Phase 34）

### 1. 现象与根因
切换会话或切右侧 **Context Window** Tab 时明显卡顿并反复闪现 Loading，主要存在三个问题：
- **重复打包传输**：后端一次返回最近 8 轮快照，每轮均重复序列化完全相同的 `system_prompt` 和全量 `tools` Schema（共传 8 份）。
- **重启后冷读穿透**：服务重启后首次查询只从 SQLite KV 读取一次，未回填到服务端进程内存。
- **前端无缓存与高频拉取**：切换会话/Tab 即清空组件局部 `useState` 重新请求；单轮连续工具调用时高频触发多次请求。

### 2. 解决方案
- **后端共享池去重 + 冷读回填**（[svior/context_debug.py](../../svior/context_debug.py)）：
  - 计算 `system_hash` 与 `tools_hash`，将不变的 `system_prompt` 与 `tools` 抽至顶层共享字典 `shared_systems` / `shared_tools` 只传 1 份，历史轮次以 `shared: true` 引用。
  - 冷读 SQLite KV 后自动回填进程内存，后续查询直接走内存（`~5 ms`）。
- **前端 SWR 内存缓存 + 请求合并**（[webui/src/state/contextDebugStore.ts](../../webui/src/state/contextDebugStore.ts)）：
  - 维护跨组件内存缓存 `entries`（LRU 上限 24 会话），拉取后将共享池引用挂回各历史轮次。
  - 切换会话/Tab 命中缓存即**0ms 瞬时渲染**，无缓存时才显示 Loading；结合 `inflight` 并发去重与 **140ms 防抖**合并高频刷新。
- **叠加 Phase 37 GZip 压缩**：`/api/sessions/legacy/context-debug` 线缆体积进一步从 `110.3 KB` 降至 **`41.7 KB`（-62.3%）**。

---

## 二、首屏启动加载优化（Phase 37）

### 1. 启动迟缓的 4 个主要原因与对应解决

| # | 主要原因 | 解决方案 | 关键代码 |
| :-: | :--- | :--- | :--- |
| **1** | **FastAPI 未开启 HTTP 压缩**：`~400 KB` JS、`37.5 KB` CSS、`114.6 KB` `/api/snapshot` 与 `110.3 KB` `context-debug` 均明文跨公网（Tailscale）传输 | 注册 `GZipMiddleware(minimum_size=1024)`，对所有 ≥ 1 KB 的 HTTP 响应自动压缩（自动跳过 WebSocket） | [svior/web/server.py](../../svior/web/server.py) |
| **2** | **静态资源缺少长期缓存头**：Vite `/assets/*` 已有内容哈希文件名，但缺少 `Cache-Control`，客户端每次重开都要重新下载/校验 | 新增缓存中间件：`/assets/*` 返回 `Cache-Control: public, max-age=31536000, immutable`；`/` 与 `/index.html` 返回 `no-cache` 确保发版即时生效 | [svior/web/server.py](../../svior/web/server.py) |
| **3** | **`/api/snapshot` 负载过重**：每次启动默认拉取 **250 条事件 + 100 条旧桌面消息 + 100 条任务**（实际前端消息已走独立分页接口），导致单接口明文 `114.6 KB`、服务端耗时 `24.8 ms` | 收紧 `/api/snapshot` 为 **60 条事件 / 20 条旧消息 / 50 条任务**，兼容旧契约的同时大幅减负 | [svior/app.py](../../svior/app.py) |
| **4** | **前端 3 步串行启动瀑布流**：打开 `#/` 后必须先等 `/api/sessions` 返回 → 再跳转 `#/session/<上次会话>` → 最后才发 `messages`/`requests`/`tasks`/`context-debug`，白白多等 1 个完整公网 RTT | 访问 `#/` 时第 1 帧直接读取 `localStorage("svior.selected-session")` 跳转，让会话消息与 `/api/sessions`、`/api/snapshot`、`/api/config` **并行拉取**；若旧会话已不存在（404）自动平滑回退到最新会话 | [webui/src/App.tsx](../../webui/src/App.tsx) |

---

### 2. 优化前后实测对比（Debian 12 线上环境）

#### 单接口 / 静态资源线缆体积对比

| 资源 / 接口 | 优化前（线缆字节） | 优化后（线缆字节） | 降幅 | 说明 |
| :--- | ---: | ---: | :---: | :--- |
| `/api/snapshot` | `114,572 B`（服务端 `24.8 ms`） | **`9,245 B`**（未压缩 `36,163 B`，服务端 `12.4 ms`） | **-91.9%** | 瘦身 + GZip，服务端耗时减半 |
| `/assets/index-*.js` | `399,800 B` | **`122,613 B`**（二次启动 **`0 B`**） | **-69.3%**（热启 **-100%**） | GZip + `immutable` 1 年强缓存 |
| `/assets/index-*.css` | `37,532 B` | **`6,882 B`**（二次启动 **`0 B`**） | **-81.7%**（热启 **-100%**） | GZip + `immutable` 1 年强缓存 |
| `/api/sessions/legacy/context-debug` | `110,338 B` | **`41,652 B`** | **-62.3%** | 共享池去重后再叠加 GZip |
| `/api/sessions/legacy/messages` | `15,320 B` | **`5,203 B`** | **-66.0%** | GZip 压缩 |
| `/api/config` | `2,749 B` | **`1,204 B`** | **-56.2%** | GZip 压缩，保持 `no-store` |
| `/api/sessions?limit=40` | `919 B` | `970 B` | — | 小于 1 KB 阈值，跳过压缩 |

#### 整体效果汇总

| 维度 | 优化前 | 优化后 | 改善 |
| :--- | :--- | :--- | :--- |
| **首次冷启动总传输流量** | `~686 KB` | **`~189 KB`** | **-72.4%** |
| **二次启动总传输流量**（命中 `/assets/*` 磁盘缓存） | `~686 KB`（或每次 304 校验） | **`~60 KB`** | **-91.3%** |
| **首屏接口串行阶段数** | 3 步串行 | **1 步并行** | **减少 1 次完整公网 RTT** |
| **会话 / Context Window 切换体验** | 清空重拉、闪烁卡顿 | **命中 SWR 缓存 0ms 瞬切** | **消除闪烁与高频请求** |
