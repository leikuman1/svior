# Phase 33 — Tailscale 私网 HTTPS / WSS 免 Token 直连与桌面端保活修复

## 1. 背景与问题

实机运行暴露了 SSH 端口转发隧道模式的两类顽疾：
1. **健康探测 Keep-Alive 误杀循环**：`svior-desktop` 的 `reqwest::Client` 默认复用空闲连接池（90s），而服务端 `uvicorn` 默认 5s 关闭空闲长连接；通过 Windows OpenSSH `-L` 隧道每 10s 探测一次 `/health/ready` 极易撞上已被服务端半关闭的陈旧连接，连续 3 次（精确 33 秒）即强杀重连隧道并销毁重挂载 `<iframe key={active_url}>`，同时切换新随机端口导致前端 `localStorage` 状态清零（体感如同突然崩溃）。
2. **SSH 隧道配置脆弱且依赖本机密钥/端口占用**：容易受残余 `ssh.exe` 占用端口影响，且移动端/多端访问不友好。

本阶段引入 **Tailscale Serve 私网 HTTPS / WSS 直连**（零公网端口、自动 Let's Encrypt `*.ts.net` 证书、免手动 Token 配对），并根治健康探测误杀与重连卸载 `<iframe>` 问题。

---

## 2. 核心改造内容

### 2.1 `svior` 云端（`svior/config.py`, `svior/nodes.py`, `svior/web/server.py`）
- **`NodesConfig.trust_tailscale_serve = True` + `NodeRegistry.verify_websocket(ws)`**：
  - 保留原有 `Authorization: Bearer <token>` 鉴权路径；
  - 当通过本机 `tailscale serve --bg http://127.0.0.1:8000` 反向代理接入时，若来源 IP 严格为回环（`127.0.0.1` / `::1`）且携带 `tailscaled` 注入的 `Tailscale-User-Login` 身份头，自动放行 `/api/nodes/ws` 边缘节点挂载，**无需手动管理 Token**；非回环来源伪造该请求头一律拒绝。
- **Uvicorn 长连接与代理头调优**：`serve()` 显式开启 `timeout_keep_alive=30`、`proxy_headers=True`、`forwarded_allow_ips="127.0.0.1"`。

### 2.2 `svior-desktop` 客户端（Rust + React）
- **根治健康探测误杀（`lib.rs`, `tunnel.rs`）**：
  - 健康探测专用 `reqwest::Client` 设置 `.pool_max_idle_per_host(0)` 并在 `/health/ready` 请求附带 `Connection: close`，彻底杜绝复用半关闭连接；
  - 探测超时放宽至 `6s`、探测间隔 `15s`、连续失败阈值提高至 `5` 次，并将完整错误文本写入 `app.log`；
  - **直连模式不销毁工作台 `<iframe>`**：网络瞬断仅将顶栏徽标切为 `重连中`，保留 `active_url` 与 WebView2 页面状态，恢复后自动转绿。
- **HTTPS / WSS 一等公民体验与免 Token 挂载（`config.rs`, `node_engine.rs`, `WelcomeConnectView.tsx`, `BridgeDrawer.tsx`, `App.tsx`）**：
  - 新装默认模式切换为 `direct`（HTTPS / WSS 直连），欢迎页与设置抽屉置顶「HTTPS / WSS 直连（推荐 · Tailscale）」与 `https://<host>.<tailnet>.ts.net` 输入框（自动补全 `https://` 与去尾斜杠）；
  - `node_engine.rs` 在 `wss://` 直连下允许 `node_token` 为空，零 Token 直连 `/api/nodes/ws`（非 Tailscale 网关仍支持在高级设置一键同步或填写 Token）。

---

## 3. Tailscale 部署步骤（Debian 12 + Windows）

### Debian 12 云端（root 权限，2 分钟）
```bash
curl -fsSL https://tailscale.com/install.sh | sh
tailscale up
# 在 Tailscale 控制台 DNS 页面开启 MagicDNS 与 HTTPS Certificates 后执行：
tailscale serve --bg http://127.0.0.1:8000
tailscale serve status
```
执行后记录输出的私网域名 `https://<hostname>.<tailnet>.ts.net`（云服务器防火墙无需开放 8000 或 443 公网端口）。

### Windows 本机
1. 安装 Tailscale Windows 客户端（`winget install Tailscale.Tailscale` 或官网下载）并登录同一 Tailscale 账号；
2. 打开新版 `Svior Desktop`，连接方式选 **HTTPS / WSS 直连（推荐 · Tailscale）**，填入上面的 `https://<hostname>.<tailnet>.ts.net`，点击「一键连接云端工作台」即可同时打通 WebUI、`/api/events` WSS 流式推送与 `/api/nodes/ws` 本机文件夹挂载。

---

## 4. 验证记录

- **后端测试**：新增 [`tests/test_phase33_tailscale_direct.py`](../../tests/test_phase33_tailscale_direct.py) 覆盖回环 `Tailscale-User-Login` 免 Token 放行、非回环伪造拒绝、`trust_tailscale_serve=False` 关闭验证与 Bearer Token 兼容；相关测试 `20 passed`。
- **客户端测试与构建**：`svior-desktop` `tsc --noEmit && vite build` 零错误，`cargo test` 全部通过。
