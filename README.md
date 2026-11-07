# svior

面向 Windows 的个人智能体工作空间。Python 后端、PySide6 原生桌面、SQLite 本地持久化，通过 NapCat / OneBot 11 连接 QQ。

## 启动

```powershell
uv sync --all-extras
uv run svior
```

第一次启动无需 API Key，可以设置连接、管理记忆和查看任务记录。实际对话与规划执行需要配置可用的模型接口。

在“设置”填写 OpenAI 兼容接口地址（不含 `/chat/completions`）、模型和 API Key，保存后重启。当前默认接口为智谱 GLM，可自行修改。也可使用 `SVIOR_API_KEY`、`ZHIPU_API_KEY` 或 `OPENAI_API_KEY` 环境变量。

源码运行的数据默认写入当前目录 `data/`；exe 默认使用 `%LOCALAPPDATA%\svior`。其中 `svior.json` 保存本地设置，`svior.db` 保存任务、执行轨迹、聊天、记忆、投递回执。API Key / NapCat Token 如在设置输入，将保存在该本地 JSON 文件，请妥善管理。日志避免输出凭据。

## 第一版功能

- 工作台：创建长期目标、查看规划 / 执行 / 独立验收状态、取消或人工接管。
- 对话：本地消息异步执行，不占用 GUI 线程。
- 工具：工作区文件读取、搜索、写入、编辑以及人工批准的 shell 命令。
- 任务：有界队列、持久状态机、租约认领、取消传播、有限返工、产物新鲜度与 SHA-256 校验。
- 记忆：偏好、任务摘要、会话全文、语义事实四层；FTS、词法回退与可选向量检索；按身份作用域隔离。
- 治理：工具允许 / 拒绝 / 审批、群 / 用户 / 会话规则、速率限制。
- QQ：NapCat 正向 WebSocket、重连、持久消息去重、实际发送回执。
- 观测：事件记录、Token 用量、审批列表、JSONL 导出。

## 接入 NapCat

1. 自行安装并登录 NapCatQQ，在 OneBot 11 网络配置中启用 **正向 WebSocket 服务端**。
2. 例如配置监听 `127.0.0.1:3001`，设置 Token。
3. 在 svior 的设置页启用 QQ，填写 `ws://127.0.0.1:3001` 和相同 Token。
4. 填写允许响应的 QQ 群号；空列表不会响应群消息。私聊可单独开关。
5. 保存并重启。连接状态在界面中显示。

群内仅响应 `@机器人` 或 `/svior ...`。私聊可直接发文字。`/task 目标` 创建后台任务，但 QQ 默认只有工作区只读工具权限，不能创建任务；需要在配置中添加明确授权规则。示例：

```json
{
  "governance": {
    "rules": [
      {"match": "default"},
      {
        "match": "user:你的QQ号",
        "allowed_tools": ["read", "glob", "grep", "write", "edit", "bash"],
        "approval_tools": ["bash"],
        "allow_task_spawn": true
      }
    ]
  }
}
```

`group:群号` 或 `session:qq:g:群号` 可配置群规则；优先级为会话 > 用户 > 群。授予群权限会让该群成员共同使用相应工作区，请按实际用途配置。记忆按群或私聊身份隔离，不自动继承本地私人记忆。

shell 操作总是需要人工批准。建议在本地审批；QQ 的 `/approve 审批ID`、`/deny 审批ID` 只允许配置中的管理员私聊处理属于该会话的请求。shell 不是操作系统级沙箱，审批前需要阅读命令内容。

## 验证与构建

```powershell
uv run pytest -q
uv run svior --diagnose
powershell -ExecutionPolicy Bypass -File scripts/build.ps1
```

构建结果为 `dist/svior.exe`。这是未签名的本地应用；PyInstaller 单文件模式会在首次启动解压 Qt 依赖。

```powershell
uv run svior --headless --config path/to/svior.json
```

## 阶段记录

- [Phase 01 工程地基](docs/phases/phase-01-foundation.md)
- [Phase 02 模型与工具运行时](docs/backend/phase-02-runtime.md)
- [Phase 03 持久任务编排](docs/backend/phase-03-orchestration.md)
- [Phase 04 记忆与权限治理](docs/backend/phase-04-memory-governance.md)
- [Phase 05 NapCat QQ 通道](docs/backend/phase-05-napcat.md)
- [桌面实现记录](docs/front/phase-02-svior.md)
- [Phase 06 集成、验证与发行](docs/phases/phase-06-integration.md)

## 当前范围

这是可继续演进的首版本地实现。参考材料中的 Pi SDK、Herdr、mem0、Turso、外部邮箱身份、MCP 与原生 Computer Use、线上评测采集等完整能力尚未全部接入。默认记忆语义回退使用词法特征；没有配置 embedder 时不会声称运行了语义模型。自动验收结合独立模型判断与文件证据，仍需为具体项目配置可执行验收。真实模型与真实 QQ 的连通性取决于用户账户、服务与 NapCat 配置，测试使用模拟服务时会明确注明。
