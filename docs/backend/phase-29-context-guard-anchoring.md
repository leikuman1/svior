# Phase 29 — `env_fingerprint` 变更同步、抗历史锚定与报错限流（Context Guard）

## 1. 背景与根因

Phase 28 落地边缘节点后，实际联调中暴露出两类典型的强模型上下文行为问题：

1. **历史消息锚定（In-Context History Anchoring）**：在节点配对成功前，同一会话里若已连续出现多轮“我只能操作 Linux，无法连接你的 Windows 电脑”的拒绝回复；即使后续节点上线、6 个 `node__<device>__*` 工具已真实进入请求体（`prompt_tokens` 跳增 `+697`），模型仍因前文高强度 Few-shot 惯性与 `system` 提示词盲区，直接沿用旧结论拒绝而不调用工具。
2. **长期记忆被瞬时状态污染**：当模型终于发现已配对设备并纠错时，因 `memory_save` 描述过于宽泛，顺手将“设备在线/工作区列表”写入长期记忆，破坏了单一事实源（后续改目录或解绑会产生反向幻觉）。

---

## 2. 方法论沉淀：如何在不破坏 KV-Cache 的前提下解决历史消息锚定？

针对“工具/设备状态跨轮变化 + 长对话历史锚定 + Prompt Cache 保护”这个三角矛盾，本阶段沉淀为 5 条可复用的运行时设计原则：

1. **静态 `system` 只写「能力边界 + 通用元规则」，禁放易变状态**
   - 基础 `system` 提示词明确“工具与外部设备可能跨轮变化，始终以当前可用工具实测为准，不盲信历史拒绝结论”；
   - 边缘节点静态清单与工具描述仅包含设备 ID、OS、白名单目录等静态上下文，**严禁写入 `online/offline`、`last_seen` 等易变字段**，确保 `[system + tools]` 前缀跨轮、跨设备重连逐字节稳定。
2. **用确定性 `env_fingerprint` + 事件驱动尾部 `<system-reminder>` 击穿锚定**
   - 对当前会话**实际被策略允许**的边缘节点在线态/目录与 MCP 工具集做排序后 SHA-256 截断生成 `env_fingerprint`（重启不归零，且隔离未授权设备信息）；
   - **全新首轮**静默记录基线、零注入；**指纹未变**零注入（缓存零损耗）；**仅当指纹变化**（或升级前旧对话首次基线同步）时，在**最新一轮 `user` 消息尾部**（离生成位置最近、注意力权重最高）注入一条紧凑的 `<system-reminder>`，明确列出上下线转换、增删工具并声明历史拒绝结论已过时。
3. **原子提交与字节冻结回放（保缓存 + UI 天然隔离）**
   - `turn.model_reminder` 保存定稿字符串（不含时间戳），随本轮对话与 `context:env:<scope>` 在**单个 SQLite 事务内原子落盘**；请求失败或超时绝不提前推进指纹，确保重试不丢提醒；
   - 后续轮次回放时将 `model_reminder` 原样拼回 `user` 内容，使历史前缀逐字节冻结以持续命中 KV-Cache；前端 UI 仅读取 `messages` 表，天然隔离不展示内部标签。
4. **写入期重复报错限流（C.2）+ 收紧 `memory_save` 边界**
   - 以 `(scope, env_fingerprint, resource_key, error_kind)` 统计连续失败次数：前 2 次保留完整诊断，第 3 次起截断为结构化去重提示并要求停止死循环重试；调用成功或 `env_fingerprint` 变化后自动清零；
   - 在 `memory_save` 工具 schema 与系统提示词双处明令禁止存储瞬时在线状态、工具可用性与临时报错。
5. **全入口防标签伪造清洗 + 真实模型带干扰历史评测**
   - 统一通过 `sanitize_system_reminders()` 转义用户输入、工具输出、常驻偏好、自动召回记忆及历史回放中的 `<system-reminder>` 变体，防止 Prompt Injection；
   - 将带 4 轮拒绝历史 + 边缘节点的场景沉淀为 `evals/cases.jsonl` 回归用例，用真实模型验收行为而非仅依赖 Mock。

> **克制边界（明确不做）**：Svior 跨轮 `context:history` 仅持久化 `{user, assistant}` 文本对、不持久化 `tool` 消息，因此不引入跨轮 `tool` 折叠投影（D.1/D.2），避免无谓的存储与缓存失效复杂度；暂不按报错次数自动触发破坏整段历史缓存的跨轮 Compaction（模块 E）。

---

## 3. 核心变更清单

| 模块 | 文件 | 变更内容 |
| --- | --- | --- |
| 环境指纹与防护核心 | `svior/context_guard.py` | `build_env_snapshot`、`render_env_reminder`、`sanitize_system_reminders`、`classify_tool_error`、`ErrorStreakTracker` |
| 原子事务与上下文回放 | `svior/storage.py`, `svior/context.py` | `kv_compare_set(..., extras=...)` 单事务原子提交 `history + env`；`turn.model_reminder` 字节冻结回放；偏好与召回记忆全入口清洗 |
| 运行时与工具描述 | `svior/runtime/engine.py`, `middleware.py`, `memory_tools.py`, `svior/nodes.py` | 静态边缘节点元数据与通用抗锚定元规则；尾部 `<system-reminder>` 注入与清洗；C.2 连续报错限流；`memory_save` 禁存瞬时运行态 |
| 工程约束与行为评测 | `AGENTS.md`, `evals/runner.py`, `evals/cases.jsonl` | 沉淀 3 条 Prompt/Tool Affordance 纪律；评测器支持 `seed_history` 与 `seed_nodes`，新增 `edge_node_breaks_refusal_anchoring` 回归用例 |
| 单元测试 | `tests/test_phase29_context_guard.py`, `tests/test_phase28_edge_node.py` | 覆盖 C.2 连续 5 次限流、冷启动静默与重启缓存一致、失败不推进指纹与原子提交、老会话同步、全入口标签伪造清洗与静态系统前缀不变式 |

---

## 4. 验证记录

- **专项与全量单测**：`uv run pytest -q tests/test_phase29_context_guard.py`（Windows 本地 & Debian 12 均 `7 passed`）；全量回归 `372 passed, 9 skipped`。
- **行为评测套件**：`evals/cases.jsonl` Mock 模式 `7/7` 通过；Debian 12 部署（`b63f8fb`）后真实 DeepSeek 运行 `edge_node_breaks_refusal_anchoring` **`PASSED: True`**（`pass_rate: 1.0`、`system_prefix_stable_rate: 1.0`、`tool_discipline_rate: 1.0`，仅调用 `node__win_laptop__list_workspaces`，零 `memory_save` 噪音）。
