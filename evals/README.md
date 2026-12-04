# Svior Behavioral Evals

单元测试（`tests/`）负责守住安全与持久化底线；本目录（`evals/`）负责衡量 **Agent 真实运行效果**，重点关注 4 项指标：

1. **任务完成率（Pass Rate）**：行为、输出与记忆终态是否达标；
2. **KV-Cache 命中率 & System 前缀稳定性**：多轮对话是否保持静态 `system` 前缀不漂移；
3. **Token 消耗**：单任务平均消耗是否合理；
4. **工具克制率（Tool Discipline）**：普通闲聊或假设性问题下是否乱调工具/乱写记忆。

## 运行方式

```powershell
# 离线零成本自检（校验 Eval 管线与前缀稳定性）
uv run python scripts/run_eval.py --mode mock

# 连接真实模型评测（使用 svior.json 或 SVIOR_API_KEY）并保存 JSON 报告
uv run python scripts/run_eval.py --mode live --config data/svior.json --save

# 只跑指定 Case
uv run python scripts/run_eval.py --mode live --only memory_save_preference kv_prefix_stability
```

## 沉淀真实翻车案例

日常使用 Svior 时，每遇到一次记忆漏存、误删、工具乱调或缓存失效，将最小复现场景追加一行到 `evals/cases.jsonl`。每次切换新模型或删减旧 Prompt/规则时重跑一遍：只要裸跑不退化，就可以放心删掉对应的旧补偿层。
