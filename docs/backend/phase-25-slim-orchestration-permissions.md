# Phase 25：编排松绑、产品大瘦身、三档权限与 Lucide 图标升级

## 背景与目标

基于 Phase 24 上线实测与“删补偿层、厚承载层”的产品复盘，Phase 25 集中完成四个减法与体验升级：

1. **松绑编排层**：后台持久任务拆为 `direct`（默认轻量直跑，1 轮 `executor -> finish`）与 `verified`（声明验收标准或交付产物时走完整 `planner -> executor -> verify -> reviewer`），并为主对话 Agent 提供 `spawn_task` / `check_task` / `cancel_task` 委派工具。
2. **彻底移除「自主探索」**：删除后端 `svior/exploration.py`、`/api/exploration/*` 接口、前端 `ExplorationView.tsx` 与旧测试；保留 `SviorConfig.load()` 对旧 `svior.json` 中遗留字段的无报错兼容忽略。
3. **三档极简权限（默认 `auto`）**：将复杂的 9 列权限规则矩阵收敛为 `ask`（逐条确认）、`auto`（默认推荐：日常读写/记忆/派发免批，高危 `bash` 审批）、`full_auto`（全自动免批，底线安全不变）。
4. **设置页大瘦身 + `lucide-react`**：去掉冗余的 `planner`/`executor`/`reviewer` 三套独立模型配置，引入 `lucide-react` 替换全部手写 SVG 图标（彻底修复设置齿轮图标与太阳图标雷同的问题）。

## 验证命令

```powershell
cd webui && npm run check && npm run build
uv run pytest -q
uv run python scripts/run_eval.py --mode mock
```
