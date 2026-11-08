# project.md 实现对照

对照 [原文](../docs/project.md)，按段说明当前实现与代码位置。状态以当前源码为准；存在模块或接口，不代表原文整段已经完成。

## 1. 项目概述

**部分完成。** 当前是 Python + FastAPI Web 服务与 TypeScript 单页前端的个人智能体中枢，支持持久会话、个性化上下文、多角色任务、分层记忆、有界探索和权限治理。QQ 是可选入口，按项目要求替代 Telegram。

- 应用组装：[app.py](../svior/app.py#L57)；身份与上下文：[context.py](../svior/context.py#L35)。
- 后台任务：[orchestrator.py](../svior/orchestration/orchestrator.py#L46)；QQ：[napcat.py](../svior/channels/napcat.py#L51)。
- Pi SDK、外接 Coding Agent、浏览器与知识分身的完整协作：**暂未完成**。当前执行者是 Deep Agents 图（自研循环已在 Phase 12 删除）。

## 2. 技术栈

- 已使用：Python、FastAPI/uvicorn（Phase 13 起）、Deep Agents（0.7.34）/ LangChain / LangGraph（Phase 12 起）、SQLite、TypeScript + esbuild（webui/）、httpx、websockets、pytest、PyInstaller。依赖见 [pyproject.toml](../pyproject.toml)。
- 原文中的 TypeScript 框架栈（React）、Pi SDK、Herdr、mem0、Turso、promptfoo：**暂未完成**，当前以 Deep Agents/LangGraph 运行时与自写 TypeScript 单页替代其中部分职责。
- 标题、时间与技术标签属于项目描述，不对应独立实现。

## 3. Agent Runtime：模块化架构与高韧性运行时

**部分完成。**

- 会话、任务、工具、记忆、交付分模块，通过构造函数注入和事件总线协作；事件落库、Web 前端经 FastAPI 异步读取后台状态。见 [app.py](../svior/app.py#L57)、[bus.py](../svior/bus.py)、[web/server.py](../svior/web/server.py)。
- Agent 循环由 Deep Agents 真实执行（摘要压缩、运行内文件卸载、遥测关闭），预算/治理/审批以运行时中间件保留；模型连续失败后熔断，冷却后允许单个半开探测。见 [engine.py](../svior/runtime/engine.py)、[middleware.py](../svior/runtime/middleware.py)、[CircuitBreaker](../svior/runtime/llm.py#L40)。
- 配额错误触发备用模型回退；真实账号余额查询、账号级额度调度：**暂未完成**。见 [llm.py](../svior/runtime/llm.py)。
- 有 [uv.lock](../uv.lock) 锁定依赖、[框架诊断](../svior/__main__.py#L36) 和 [真实 exe 隔离启动 + 框架链路烟测](../scripts/smoke_exe.py)。这不等于安装、升级与修复验证。
- 通用扩展注册、生命周期钩子 API、运行时补丁、扩展安装哈希校验、安装修复和升级回滚：**暂未完成**。
- 测试：[test_framework_runtime.py](../tests/test_framework_runtime.py)、[test_foundation.py](../tests/test_foundation.py)。

## 4. Multi-Agent Orchestration：长时异步编排与可信交付

**核心链路已实现，外部 Coding Agent 接入暂未完成。**

- planner → executor → reviewer 分角色、分阶段调度，可各自配置模型；工作流以 LangGraph 真实图表达（含独立产物校验与有界返工节点），后台任务与聊天分离。task/run、阶段记录、进度事件持久化，支持有限返工、取消及人工接管；崩溃恢复基于 LangGraph 检查点 + 持久阶段记录，不再重放副作用。见 [graph.py](../svior/orchestration/graph.py)、[orchestrator.py](../svior/orchestration/orchestrator.py)、[角色配置](../svior/runtime/engine.py#L57)。
- Git worktree 隔离可选、默认关闭；产物工作区保留。当前没有自动识别依赖关系并拆成并行子任务的完整任务图。见 [worktree.py](../svior/orchestration/worktree.py)。
- 文件检查路径、存在性、新鲜度和 SHA-256；reviewer 必须给出明确验收结论。见 [artifacts.py](../svior/orchestration/artifacts.py#L26)、[reviewer.py](../svior/orchestration/reviewer.py)。
- 应用执行真实渠道投递并保存回执，定期对账补发。进度与通知允许至少一次重放，不保证外部渠道恰好一次。见 [交付逻辑](../svior/app.py#L218)、[渠道持久化](../svior/channels/_common.py)。
- 测试：[test_orchestration.py](../tests/test_orchestration.py)、[test_app.py](../tests/test_app.py)。

## 5. Context Engineering：深度个性化 Agent Memory

**核心链路已实现，通用生命周期钩子暂未完成。**

- 四层记忆为偏好、任务摘要、会话文本、语义事实；最近完整对话对另行持久化。请求时注入常驻偏好、历史及按权限召回的内容。见 [context.py](../svior/context.py#L109)、[memory.py](../svior/memory.py)。
- 召回结合 FTS、词法匹配与 embedding 向量相似度，并做去重和时间衰减；这是全文/词法与单路向量融合，不是两套独立语义模型。见 [recall](../svior/memory.py#L168)、[embedding.py](../svior/embedding.py)。
- 成功聊天后，以保守规则提取用户明确表达的偏好与事实，保存出处，支持更正/撤销；摘要为抽取式，不是模型自动深度学习。见 [record](../svior/context.py#L159)、[_consolidate](../svior/context.py#L182)。
- 文件上下文绑定身份作用域、哈希和有效期；文件变化或到期后不再召回，可主动撤销。见 [bind_file](../svior/memory.py#L262)、[有效性检查](../svior/memory.py#L133)。
- 测试：[test_context.py](../tests/test_context.py)、[test_memory_governance.py](../tests/test_memory_governance.py)。

## 6. Agentic Computer Use：多模态执行与持续身份

**大部分暂未完成。**

- 当前具备模型 HTTP API、文件读写/检索及人工审批 shell；支持本地与 QQ 文本入口。见 [llm.py](../svior/runtime/llm.py)、[工具列表](../svior/runtime/tools.py#L25)、[审批管理](../svior/runtime/approvals.py)。
- 持续身份目前是本地 UUID、人格与显式 QQ 私聊绑定，不是独立外部服务账号。见 [context.py](../svior/context.py#L35)。
- MCP、浏览器控制、原生多模态 Computer Use、可组合 Skills 系统、自动发布：**暂未完成**。
- 独立邮箱、服务账号注册认证、邮件跟进、签名 Webhook 和申请处理自动化：**暂未完成**。QQ 消息去重不能作为这些能力的替代证据。

## 7. AgentOps：有界自治探索与可追溯评测

**探索与基础观测已实现，完整评测平台暂未完成。**

- 开启本地探索章程后，模型生成问题、假设、实验与验收标准；人工批准后进入任务流水线，产物待验收。受每日任务数、Token 预留、总时限、工具范围约束。见 [exploration.py](../svior/exploration.py#L85)、[批准入口](../svior/exploration.py#L318)。
- 事件通过 task/run/session 关联模型、工具和投递；模型/工具事件避免记录完整提示词及工具内容，运行时进行凭据脱敏，可导出 JSONL。并非全库敏感信息自动识别。见 [engine.py](../svior/runtime/engine.py)、[storage.py](../svior/storage.py)、[export_events](../svior/app.py#L374)。
- pytest 规则断言和任务级模型 reviewer 已有；系统化 LLM Judge 评测、线上候选采集、版本化用例、隔离回放平台：**暂未完成**。
- 原文所述记忆策略实验、带 Draft PR/Preview 的内容原型交付：**暂未完成**，不能由探索模块和模拟测试推定已产出。
- 测试：[test_exploration.py](../tests/test_exploration.py)、[test_app.py](../tests/test_app.py)。Token 计数包含估算，不保证与提供方账单完全一致。

## 8. Agent Governance：多租户式隔离与细粒度治理

**规则隔离已实现，社区知识服务闭环暂未完成。**

- 规则优先级为会话 > 用户 > 群 > 默认，控制工具、审批、模型、轮数、Token、速率、记忆层与知识来源范围；回复按规则限制长度。见 [governance.py](../svior/governance.py#L49)、[PolicyRule](../svior/config.py#L103)、[图内执行](../svior/runtime/middleware.py)。
- QQ 默认只读、禁止创建任务；群按白名单及 @/命令响应。显式绑定的主人私聊可共享本地上下文，群不共享；绑定不提升工具权限。见 [napcat.py](../svior/channels/napcat.py)、[resolve_scope](../svior/context.py#L291)、[消息处理](../svior/app.py#L171)。
- 当前使用工具过滤和工作区路径约束，不是独立 SDK 沙箱或 OS 多租户隔离；shell 仍是获批的本机命令。
- 主 Agent/社区分身图文交接、材料来源/目标/完整性协议、内容审核、公开看板与知识服务闭环：**暂未完成**。真实多用户社区服务实测也暂未完成。
- 测试：[test_memory_governance.py](../tests/test_memory_governance.py)、[test_channels.py](../tests/test_channels.py)、[test_app.py](../tests/test_app.py)。

## 验证边界

已有源码测试、真实桌面离屏交互（历史记录）及冻结 exe 启动记录，见 [集成验证](../docs/phases/phase-11-hub-integration.md)；Phase 12 起冻结烟测包含框架版本核对与离线框架链路执行，见 [Phase 12 实施记录](../docs/phases/phase-12-framework-refactor.md)；Phase 13 起为 FastAPI Web 服务 + HTTP 冻结烟测，见 [Phase 13 实施记录](../docs/phases/phase-13-web-service.md)。真实模型、embedding 和 QQ 账户尚未实连；模拟测试不代表真实服务验收，也不代表原文全部完成。
