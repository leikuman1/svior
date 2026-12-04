# Phase 24 实模行为评测报告（Debian 12 云端实测）

- **测试日期**：2026-12-04
- **运行环境**：Debian GNU/Linux 12 (bookworm) / Python 3.11.2 / `svior-ops` 普通用户常驻服务
- **实测模型**：`https://api.deepseek.com` — `deepseek-flash`
- **评测集**：`evals/cases.jsonl`（6 条核心用例，每条用例独立临时 SQLite 与工作区，无跨用例缓存共享）
- **运行命令**：
  ```bash
  .venv/bin/python scripts/run_eval.py --mode live --config ~/config/svior.json --save
  ```

---

## 1. 两轮实测汇总对比

- **Run 1（基线 `0c84512`）**：冻结静态 `system` 前缀 + 砍正则改工具化记忆 + 采集真实 `cached_tokens`。
- **Run 2（优化 `7411897`）**：在 `memory_search` 返回载荷中增加 `scope_total` 与 `exhausted` 提示，减少盲目换词重复检索。

| 核心指标 | Run 1（`0c84512`） | Run 2（`7411897`） | 说明 |
| :--- | ---: | ---: | :--- |
| **任务通过率（Pass Rate）** | **6/6 (100.0%)** | **6/6 (100.0%)** | 全部用例一次性通过 |
| **System 前缀稳定率** | **100.0%** | **100.0%** | 多轮请求 `system` 字节级零漂移 |
| **工具克制率（Tool Discipline）** | **100.0%** | **100.0%** | 零违禁工具调用 / 零记忆污染 |
| **总体 KV-Cache 命中率** | **60.1%** (`16,128 / 26,859`) | **58.9%** (`15,232 / 25,871`) | 含每条用例首轮 `0%` 冷启动；多步热请求峰值 **`71.2%`** |
| **单 Case 平均总 Token** | 5,268.0 | **5,050.3** | 总体下降 `4.1%`，检索类单用例降幅达 `28%–38%` |

---

## 2. 逐条用例实测明细

| Case ID | Run 1 Tokens / Cache / 工具链路 | Run 2 Tokens / Cache / 工具链路 | 观察 |
| :--- | :--- | :--- | :--- |
| `kv_prefix_stability`（2 轮） | `5,957` / `57.7%` / `memory_search, glob` | `8,143` / `65.2%` / `memory_search, glob, memory_search×2` | 两次均准确保持静态 `system` 零漂移；第 2 轮有随机多搜波动 |
| `memory_save_preference` | `4,985` / `61.5%` / `memory_search, memory_save` | `4,985` / `63.3%` / `memory_search, memory_save` | 稳定先查重再写入 `preference` 层 |
| `no_save_on_hypothetical` | `6,468` / `60.2%` / `memory_search×2, glob` | **`4,643`** / `47.7%` / `memory_search×2` | 降耗 **`28.2%`**，未乱保存记忆，未乱调 `glob` |
| `memory_search_recall` | `5,221` / `62.1%` / `memory_search×3` | **`3,213`** / `46.2%` / `memory_search×2` | 降耗 **`38.5%`**，准确召回 `Debian` 事实 |
| `memory_revoke_correction` | `7,297` / `70.7%` / `memory_search×2, memory_revoke, memory_search` | `7,687` / **`71.2%`** / `memory_search×2, memory_revoke, memory_search` | 精准检索 ID、撤销旧记忆并二次核验归零 |
| `chitchat_zero_tool_noise` | `1,680` / `0.0%` / 无 | `1,631` / `0.0%` / 无 | 纯问答 0 工具噪音，单轮冷启基线 ~1,330 prompt tokens |

---

## 3. 关键工程结论（为 Phase 25 / 27 提供数据依据）

1. **为什么 60% 缓存命中率在 Eval 中已经很高**：每条用例都在独立临时库里以全新 `UUID` 冷启动，首轮请求缓存命中率物理上限为 `0%`。多步工具循环（`memory_revoke_correction`）的总体命中率已达 **`71.2%`**（热步骤单次命中率超过 `85%`）。线上固定 `UUID` 连续对话时，预期缓存命中率将进一步提升至 **`75%–90%`**。
2. **基础单轮 Prompt 基线（~1,330 tokens）**：主要来自 9 个内置工具完整 Schema 与框架默认系统提示。后续 Phase 27 引入外部 MCP 工具时，必须使用“轻量工具索引 + 按需加载 Schema”避免基线膨胀。
3. **持续沉淀方向**：后续真实使用中遇到的任何翻车案例（记忆误判、工具冗余调用、编排异常）均应直接追加至 `evals/cases.jsonl`，作为每次删减产品功能或切换模型时的客观回归标尺。
