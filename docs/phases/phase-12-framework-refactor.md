# Phase 12 — Deep Agents / LangGraph 框架重构

状态：已实现并验证（源码测试、离线框架烟测、冻结构建见实施记录）。日期：2026-11-08。
基线提交：`00edb57`；分支：`refactor/phase-12-deepagents`。基线测试：254 passed、1 skipped。

## 目标

复用 Deep Agents、LangChain 与 LangGraph，删除重复维护的 Agent 循环和协议处理。svior 聚焦个人身份、权限、记忆作用域、探索章程、产物验收与真实交付。

## 范围与边界

1. Deep Agents 接管模型→工具→模型执行与上下文管理。使用真实框架执行路径，不在旧循环外只包一层名称。
2. LangChain 模型接口接入现有 OpenAI 兼容端点和角色模型；提供方特有配额识别、熔断、限额和脱敏以薄适配保留。
3. 工具以框架工具/中间件接入。文件工作区边界、只读角色、shell 强制人工审批、超时和取消必须保留；禁止框架默认工具绕开策略。
4. LangGraph 表达规划→执行→产物校验→验收→有限返工/接管流程。保留已有 Task/Run、渠道回执及旧任务数据兼容；框架检查点与业务记录各自职责写清。
5. 保持 `RuntimeEngine.run` 输入/结果和必要事件、`SviorApp` 桌面/QQ facade，重写依赖旧内部 mock 的测试。保留权限语义，不为兼容测试继续维护第二套 Agent 循环。
6. Deep Agents 内建文件后端、子代理与持久记忆的启用必须经过权限与作用域适配，不能自动开放额外工具或私人知识。与 svior 重复的能力只保留一处状态来源。

## 实施顺序

- 先提交 Phase 11 基线，再写本文档，然后修改依赖与实现。
- 核对并锁定可用框架版本，检查实际安装版本的接口。
- 迁移模型/工具执行和上下文接线；迁移编排控制到 LangGraph，保留必要业务适配。
- 删除被替代代码，更新实现对照与 README；记录实际范围及仍未完成事项。
- 验证完整任务、权限拒绝、审批、取消、跨重启上下文、预算、未知执行结果接管与投递；运行原生桌面、冻结发行构建与隔离启动。

## 验收

- 真实 Deep Agents/LangGraph 执行能完成工具调用及规划/验收流程，模拟服务测试不发真实付费请求。
- 群/私聊/本地记忆隔离、路径限制、shell 审批与取消、只读规划/验收、Token 预算继续有效。
- 当前公共任务/桌面/QQ行为兼容；未完成任务不会因迁移而被盲目重放副作用。
- `uv.lock` 记录依赖；测试、桌面烟测、Windows 构建和冻结启动有实际结果。未验证项不能写为已完成。

## 回退

基线提交保留完整自研版本。迁移不覆盖用户数据或已发行旧 exe；框架检查点使用独立命名空间。需要回退时使用基线独立检出，不能以重置工作区的方式丢弃用户改动。此次用户明确要求的提交仅为当前基线，后续重构提交按实际授权处理。

## 实施记录

- 已先提交基线 `00edb57`，再写本文档，之后安装框架与开始代码迁移。
- 已锁定 Deep Agents 0.7.34、LangChain OpenAI 1.7.4、LangGraph 1.2.20、LangGraph SQLite Checkpointer 3.1.3；传递依赖 LangChain 1.4.9。`uv lock --check` / `uv pip check` 在对应依赖更新后验证，安装由 `uv sync --all-extras --locked` 重现。
- `--diagnose` 已导入实际框架入口并报告版本，隔离临时数据库诊断通过。
- 隐藏参数 `--framework-smoke` 通过真实 `SviorApp` 与模拟 HTTP 服务完成规划、写入文件、验收和投递；用于源码及冻结程序验证实际框架链路，不调用外部服务。
- 领域服务 112 项测试与接入新运行时的 `tests/test_app.py` 15 项测试通过。LangGraph 编排迁移及冻结构建仍在进行。

### 迁移结果（2026-11-08）

**运行时（[svior/runtime/](../../svior/runtime/)）**

- [engine.py](../../svior/runtime/engine.py)：`run()` 对外签名与结果契约不变；内部改为 `create_deep_agent` 真实图执行（`StateBackend` 运行内文件卸载、`FilesystemMiddleware` 只读文件工具、`SummarizationMiddleware` 摘要压缩，摘要经脱敏计量调用）。`tracing_context(enabled=False)` 禁止遥测外泄。
- [middleware.py](../../svior/runtime/middleware.py)（新增）：`RuntimeMiddleware` 承接预算/治理/审批钩子——模型调用计量（轮数上限、上下文检查、预扣 Token、熔断降级、finish_reason 严格校验、工具调用 ID 校验）、工具过滤到治理允许集、bash/审批工具强制人工审批、并发兄弟调用串行化。
- [llm.py](../../svior/runtime/llm.py)：OpenAI SDK 拥有协议；`SviorChatOpenAI` 标记 `ls_provider="svior"`；provider 错误分类（配额/可重试）不泄漏 SDK 文本；注册 harness profile 关闭通用子代理。`http_socket_options=()` 显式接管传输，消除系统代理警告。
- 删除自研模型循环、协议解析与 `_fit_context`；`RuntimeEngine.llm` 保留为执行者客户端别名。

**编排（[svior/orchestration/](../../svior/orchestration/)）**

- [graph.py](../../svior/orchestration/graph.py)（新增）：真实 LangGraph `StateGraph`——planner→executor→verify→reviewer→finish，失败按有界返工回到 planner。
- [orchestrator.py](../../svior/orchestration/orchestrator.py)：每任务一个 checkpoint 线程（`AsyncSqliteSaver`，独立 `graph-checkpoints.db`，thread id `svior.v1:<task_id>`）；持久阶段记录保证完成阶段重放不再调用角色、中断中阶段升级人工接管；启动恢复分类未决任务。删除 lease.py/outbox/代际 CAS；`lease_ttl`/`heartbeat` 仅兼容保留。Task/Run、事件、回执契约与旧任务数据兼容不变。
- 测试拆分：领域行为在 [test_orchestration.py](../../tests/test_orchestration.py)；框架行为（checkpoint 线程、重放安全、legacy 迁移）在 [test_framework_orchestration.py](../../tests/test_framework_orchestration.py)。

**验证**

- 源码全量测试：270 passed、1 skipped（新增 framework 系列测试覆盖 Deep Agents 内建工具拒绝、计量压缩、摘要轮数上限、取消、checkpoint 重放、legacy 迁移、诊断与烟测）。
- `--framework-smoke`：离线完成规划→写文件→验收→投递，`{"ok": true, "model_calls": 4, "artifact_verified": true, "stages": 3}`，stderr 无警告。
- 冻结构建：[svior.spec](../../svior.spec) 显式收集框架发行元数据（deepagents/langchain*/langgraph*/langsmith），`tiktoken_ext.openai_public` 与 `langgraph.checkpoint.sqlite.aio` 隐藏导入，排除未用的本地 ML 栈；并显式钉住 CPython 自带的 OpenSSL DLL（PATH 中混入 Git mingw64 的同名 DLL 会让冻结 `_ssl` 加载失败）。[scripts/smoke_exe.py](../../scripts/smoke_exe.py) 增加 `--framework-smoke` 冻结验证并核对 uv.lock 版本。
- 冻结烟测（`dist/hub/svior.exe`，onefile）：`--diagnose` 报告框架版本与 uv.lock 一致；`--framework-smoke` 离线完成规划→写文件→验收→投递（`ok=true`、`model_calls=4`、`artifact_verified=true`、3 阶段）；GUI 启动 8 秒正常，数据库创建成功。

### 未完成 / 边界

- Deep Agents 内建子代理已禁用；其内建文件工具（read_file 等）在图中被调用时由治理拒绝并回喂模型，未开放绕过策略的入口。
- 框架检查点数据库只服务编排恢复，不是用户数据；随任务遗留，不自动清理（与工作区保留策略一致）。
- 真实模型/embedding/QQ 账户连通性仍未实连验证，与此前边界一致。
