# Phase 17 — Debian 单机部署与运行维护

状态：部署代码与本地验证已交付，Debian/systemd 实机验收未完成。日期：2026-11-14。

面向：Svior 实现与验收。第 1—13 节保留已批准的实施契约，第 14 节记录实际交付与验证；不能将目标行为视为已经通过服务器验收。

## 1. 目标

将 Svior 从主要面向 Windows 的本地应用，扩展为可在 Debian 服务器持续运行的个人 Agent 服务。

以 **Debian + Python 虚拟环境 + systemd + SQLite + SSH 隧道** 完成第一版部署，复用现有 FastAPI、TypeScript Web 控制台、权限治理和 Phase 16 持久任务调度。

本阶段完成后，使用者应能：

1. 从指定代码版本构建并安装服务，得到可重复执行的部署步骤。
2. 让服务以专用普通用户运行，开机启动、异常退出后自动重启。
3. 从自己的电脑经 SSH 隧道打开 Web 控制台，管理任务与审批。
4. 查询服务健康状态和运行日志，定位启动失败与任务执行问题。
5. 完成停机备份、恢复、升级和回滚，并验证数据与任务恢复行为。

部署模型仍为**单机、单实例、多个 asyncio Worker**。systemd 管理进程生命周期，不改变 Phase 16 的任务恢复语义。

## 2. 当前基线与缺口

实施前重新核实源码；以下是方案依据，不替代 Debian 实测。

| 现有实现 | 本阶段处理 |
| --- | --- |
| `svior/__main__.py` 提供 `--config`、`--port`、`--no-browser`、`--headless` | 服务使用 Web 模式加 `--no-browser`；`--headless` 不提供页面，不能作为 Web 服务启动方式 |
| `svior/web/server.py` 默认绑定 `127.0.0.1`，Web API 与 WebSocket 无登录鉴权 | 保留回环监听，通过 SSH 隧道访问；本阶段不提供公网入口 |
| `SviorApp` 默认使用当前目录下的 `data/`，显式配置可指定 `data_dir` | 服务固定绝对配置路径与数据路径，不依赖调用者当前目录 |
| `InstanceLock` 已有 POSIX `flock` 分支 | 在 Debian 验证重复启动拒绝、异常退出释放锁；不通过删除锁文件解除运行中的锁 |
| Shell 已有 POSIX 进程组与取消清理分支 | 验证 `/bin/sh` 语义、超时、取消、服务停止及子进程清理 |
| 业务数据位于 `svior.db`，LangGraph checkpoint 位于 `graph-checkpoints.db` | 将两库、配置及关联工作区作为同一个备份和恢复单元 |
| Web 入口处理 SIGINT / SIGTERM，应用已有组件关闭流程 | 验证停止时限、监听失败的退出码、异常路径清理及强制终止后的恢复 |
| `--diagnose` 会初始化 Storage，可能执行建表或迁移 | 只用于离线安装检查，不作为运行中健康探针 |
| 前端构建到 `svior/web/static/`，现有发行脚本主要面向 Windows exe | 补充 Linux 源码发行构建；验证静态资源实际进入运行版本 |

需要重点检查：Uvicorn 监听失败时是否留下已启动的组件；SIGTERM 到达时是否停止接收新请求并清理运行中的任务；Shell 进程启动了独立 session 后，systemd 停止服务是否仍能清理整个 cgroup。

## 3. 支持范围与交付形式

### 3.1 验证环境

- 首要验收目标：Debian 13、amd64、systemd，使用普通本地文件系统保存 SQLite 数据。
- Python 从项目支持的 `>=3.11` 中固定一个实际通过验收的版本；建议先采用 3.13，如有框架兼容问题再依据测试调整并记录原因。
- Node.js 与 npm 仅用于前端构建，固定实际验证过的版本；不使用会随时间漂移的“最新版”作为部署说明。
- 使用 `uv.lock` 和 `webui/package-lock.json` 锁定依赖。运行依赖与测试/打包依赖分开安装，服务器运行不需要 PyInstaller。
- Debian 12、arm64、其他发行版暂不声明支持；后续只有实际验证后才加入兼容矩阵。

记录操作系统、CPU 架构、Python、SQLite、systemd、uv、Node.js 和 npm 的实际版本。SQLite 版本需支持现有 `UPDATE ... RETURNING` 等 SQL 能力。

### 3.2 发行方式

第一版采用指定 Git 提交或标签对应的源码发行目录，每个版本使用独立虚拟环境与已构建的静态资源。

构建阶段完成依赖安装、前端类型检查和构建、项目测试；服务启动时直接运行该版本虚拟环境中的 Python，不在 `ExecStart` 内执行 `git pull`、依赖同步或前端构建。

发行记录应包含提交 ID、锁文件摘要、构建工具版本及验证结果。首版允许在目标 Debian 上构建，不要求先建设制品服务器；虚拟环境应在最终版本路径创建，避免移动后 shebang 失效。

## 4. 目录与运行身份

建议约定：

| 路径 | 内容与权限 |
| --- | --- |
| `/opt/svior/releases/<revision>/` | 该版本代码、`.venv/` 与前端产物；部署管理员管理，服务用户只读 |
| `/opt/svior/current` | 当前版本链接；仅管理员切换 |
| `/etc/svior/svior.json` | 应用设置；目录归专用服务用户管理，以支持现有临时文件加原子替换的保存方式 |
| `/etc/svior.env` | 可选凭据环境文件；位于 root 控制的父目录，管理员独立备份恢复，systemd 注入服务 |
| `/var/lib/svior/` | 业务库、checkpoint、工作区及应用状态；专用服务用户可写 |
| `/var/backups/svior/` | 管理员控制的备份目录；服务用户无需写入 |
| systemd journal | 启动、停止和异常日志；不另建一套日志采集平台 |

创建独立 `svior` 用户与组，无 sudo 权限，默认不提供交互登录。配置目录建议 `0700`，设置文件 `0600`，数据目录 `0700`；服务设置 `UMask=0077`。服务用户不得拥有发行目录、unit 文件或版本切换权限。

配置文件显式设置 `data_dir` 为 `/var/lib/svior`。环境凭据复用现有变量；现有设置加载/保存可能将解析后的 Key 写入 JSON，因此不能宣称凭据只存环境文件。日志不得打印完整配置或环境变量，备份按包含凭据和个人数据处理。

工作区仍是 Agent 的主要文件操作范围，Shell 仍需人工审批。专用用户与 systemd 限制减少权限范围，但同一 UID 下的 Shell 仍可能读取该服务可访问的文件；本阶段不宣称具备容器或强隔离沙箱。

## 5. systemd 生命周期

提供 `deploy/debian/svior.service` 模板，关键约定如下；示例仅为拟议配置，需通过 `systemd-analyze verify` 与真实启动验收后定稿。

```ini
[Unit]
Description=Svior Personal Agent Hub
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=120
StartLimitBurst=5

[Service]
Type=simple
User=svior
Group=svior
WorkingDirectory=/var/lib/svior
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=-/etc/svior.env
ExecStart=/opt/svior/current/.venv/bin/python -m svior --config /etc/svior/svior.json --no-browser --port 8000
Restart=on-failure
RestartSec=5
TimeoutStopSec=45
KillSignal=SIGTERM
KillMode=control-group
SendSIGKILL=yes
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=/etc/svior /var/lib/svior
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

要求：

- 应用负责有界关闭，初始目标在 30 秒内完成；systemd 保留 45 秒停止窗口，超时后清理剩余进程。具体时限通过测试确认。
- 正常 `systemctl stop` 不触发自动重启；非正常退出触发重启；持续配置错误受启动频率限制，不无限高速重试。
- 监听失败、数据目录不可写、数据库初始化失败、实例锁冲突等应以非零状态退出并留下可定位日志，清理已启动组件。
- 验证停止时 cgroup 内无残留工具进程；进程异常终止后的未完成阶段由原有恢复逻辑分类，不把自动重启等同于自动重做任务。
- `PrivateTmp`、只读系统目录和隐藏 home 会影响部分 Shell 命令。文档列明默认可用工具和写入路径；额外工具由管理员按实际用途安装。
- 模型请求与 QQ 连接需要出站网络，不配置阻断所有网络的限制。
- 单个 unit 启动一个应用进程，不配置 Uvicorn 多 Worker、reload 或多个 unit 共用同一数据目录。

## 6. 远程访问

服务继续只绑定 `127.0.0.1:8000`。本地电脑建立隧道，例如：

```bash
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18000:127.0.0.1:8000 <user>@<server>
```

然后打开 `http://127.0.0.1:18000`。隧道同时承载 HTTP 与 `/api/events` WebSocket；验证前端没有写死后端主机或端口。

本阶段不开放 8000 公网端口，不添加监听所有网卡的默认配置。SSH 认证与服务器账户权限由服务器管理员维护；SSH 隧道不改变应用当前无 Web 登录的事实，同机可访问回环端口的其他进程仍处于信任边界内。

不在本阶段增加登录页、TLS 证书、域名与反向代理。未来若提供公网访问，需另行设计 HTTP 与 WebSocket 一致的身份校验及访问控制。

## 7. 健康检查与日志

增加轻量检查接口，不调用模型、不连接 QQ、不扫描全量任务与记忆：

- `GET /health/live`：HTTP 事件循环能够响应时返回 200；进程不存在或循环阻塞由连接失败/超时体现。
- `GET /health/ready`：应用已完成启动恢复、未进入关闭状态且存储轻量查询成功时返回 200；未就绪或查询失败返回 503。使用有界超时，SQLite 检查不阻塞事件循环。

返回内容仅包含必要状态和版本信息，不暴露凭据、任务正文、工作区内容或完整配置。健康路由应优先于静态资源挂载。实现时确保能在真实启动/关闭流程中观测状态，避免只在测试中模拟 ready 标志。

systemd 使用 `Type=simple`，active 不代表 ready。部署后以有总时限的 ready 检查确认成功；不引入未经实现的 `Type=notify` 或 systemd Watchdog，也不声称健康检查会自动重启卡死的进程。

日志至少能识别版本、启动/关闭结果、组件异常及相关 Task ID。优先复用现有异常与事件机制，不将完整事件 journal、聊天或工具输出复制到系统日志。提供 `systemctl status svior`、`journalctl -u svior` 的查询说明和 journal 保留策略建议。

## 8. 备份与恢复

第一版采用**短暂停机的一致备份**，不实现在线跨库备份。

备份流程：

1. 管理员停止服务并确认 cgroup 已退出。备份工具应防止操作过程中被并发启动；独立维护入口取得同一 InstanceLock 后才能复制，锁冲突时直接失败。
2. 将 `/etc/svior/` 与完整 `/var/lib/svior/` 复制到新建的暂存备份目录；两份数据库、存在的 WAL/SHM 文件与工作区属于同一快照。备份期间不能调用会初始化或迁移数据库的诊断命令。
3. 不把锁文件内容作为业务状态恢复，不通过删除锁文件取得独占。记录源版本、备份时间与文件校验摘要，不把文件正文或配置值写入清单。
4. 在备份副本上验证两个 SQLite 数据库的完整性，确认归档成功后原子发布备份目录，再释放维护锁并按操作前状态决定是否启动服务。
5. 备份失败必须报告原因，保留原始数据；不要自动删除旧备份掩盖失败。文档说明容量检查、手工保留与异机副本方法。

恢复时先停止服务、取得维护独占并保留现有数据副本；将配置、两库和工作区整体恢复到暂存位置，检查完整性、路径及属主权限后替换。恢复后以匹配的应用版本启动并验证 ready、身份、历史任务、记忆和 checkpoint 恢复行为。

数据库内部可能保存绝对工作区路径。首版恢复保持原目录布局；不支持直接将 Windows `data/` 拷贝为 Debian 的可恢复运行状态。跨系统或目录迁移需要单独处理路径映射。

备份恢复不能撤销已经发生的外部操作；旧快照可能重新出现历史待执行状态。恢复验收应在隔离网络、禁用 QQ/探索并使用本地模拟模型的环境进行；用于真实恢复时先核对待执行任务和外部副作用，再恢复正常外部连接。

## 9. 更新与回滚

采用有维护窗口的版本更新：

1. 在独立版本目录完成构建与离线检查，失败不影响当前服务。
2. 停止服务，取得维护独占，生成可验证的配置、数据库与工作区备份。
3. 切换 `current` 到新版本，释放维护锁并启动服务。数据库迁移只在受控启动时执行，不在旧服务运行中提前执行。
4. 检查 ready、首页静态资源、API 与 WebSocket，再做最小任务验证；记录迁移和检查结果。
5. 失败时停止新版本；若已写入或迁移数据，应结合升级前备份与旧版本一起回滚，不能只切代码而假设数据库向后兼容。

回滚前保留新版本运行期间产生的数据，说明恢复旧快照会丢失这段时间的本地记录，且不能撤销外部副作用。首版采用管理员确认并执行的恢复流程，不自动覆盖数据库或运行 `git reset --hard`。

部署工具重复执行不得重置配置、清空工作区、重建数据库或自动扩大权限。安装、更新、备份与恢复串行执行；覆盖已有配置和恢复目标前必须检查目标。

## 10. QQ 接入边界

先完成 Web 与任务运行验收，再做 QQ 可选验证。

- 复用现有 NapCat 正向 WebSocket 配置、群白名单、管理员和审批规则。
- NapCat 的安装、账户登录和运行环境单独说明，本阶段不包含自动登录或无人值守登录保证。
- 同机 NapCat 优先使用回环连接；跨主机采用受控网络或隧道，不将 OneBot 接口直接暴露公网。
- 验证 QQ 断线不会使主服务退出，重连后可继续接收命令；审批等待中重启仍遵循当前进程内审批失效与任务接管规则。
- 无真实 QQ 账户时使用模拟 OneBot 服务验证协议与重连，并明确标记实连未验收。

## 11. 实施顺序与拟议文件

按以下顺序实施，每一步保留可独立核验的结果：

1. **Linux 基线**：在 Debian 安装锁定依赖、构建前端、运行现有测试，确认需要修复的跨平台问题。
2. **服务生命周期**：补健康检查与必要的启动/关闭修复，验证实例锁、监听冲突、SIGTERM 和工具进程清理。
3. **部署交付**：提供 unit、无凭据示例配置、可重复部署步骤及 Linux 构建/检查脚本。
4. **数据维护**：提供备份、恢复、升级与回滚操作，验证维护独占及失败不覆盖现有数据。
5. **真实 Debian 验收**：安装服务、故障注入、重启、恢复和浏览器交互验证；补充实际环境记录。

拟议新增文件：

- `deploy/debian/svior.service`：systemd unit 模板。
- `deploy/debian/svior.example.json`、`svior.env.example`：绝对数据路径与无真实凭据示例。
- `scripts/build-linux.sh`：锁定依赖、前端检查/构建及测试入口；根据实际工具版本定稿。
- `scripts/backup.py`：停服条件检查、维护锁、快照清单与副本完整性校验；恢复功能可作为显式子命令复用。
- `scripts/smoke_linux.py`：离线服务烟测与故障注入，使用临时数据和本地模拟服务。
- `docs/deployment/debian.md`：管理员安装、隧道访问、排障、更新及恢复手册。
- 健康状态、生命周期及维护操作相关测试。

优先修改 `svior/web/server.py`、必要的入口/配置/关闭代码；复用 `InstanceLock` 和 Phase 16 恢复机制，不重写调度器或引入新的队列系统。

## 12. 测试与验收标准

### 12.1 自动化验证

- Debian 上完整 pytest 通过；前端 `npm ci`、`npm run check`、`npm run build` 通过，发行目录包含可访问的静态资源。
- 健康检查覆盖启动、就绪、关闭和数据库查询失败；不产生模型请求或泄漏配置。
- 真正启动子进程验证监听冲突非零退出、SIGTERM 关闭、锁释放、Shell 超时/取消与子进程清理。
- 备份覆盖锁冲突、复制/完整性校验失败、两库与工作区恢复、已有目标保护，以及版本清单；不得只测试空数据库。
- 复用并保留 Phase 16 的事务、认领、取消竞争和 checkpoint 恢复测试。
- Windows 全量回归；仅修复了入口或打包路径时也应验证现有 Windows 构建与冻结烟测。Linux 结果不能代替 Windows 结果。

### 12.2 Debian/systemd 集成验收

| 场景 | 预期结果 |
| --- | --- |
| 首次安装，无模型 Key | 服务就绪，首页与管理 API 可用，模型操作明确报告配置缺失 |
| SSH 隧道访问 | 页面可用，WebSocket 正常，任务状态、审批和断线重连可操作 |
| 相同数据目录重复启动 | 后启动实例非零退出，原服务任务与数据不受影响 |
| SIGTERM / `systemctl stop` | 有界关闭、无残留工具进程，服务不被自动重新拉起 |
| 应用主进程被 SIGKILL | systemd 清理残留并重启；持久任务按证据恢复或接管 |
| 已领取但未执行的任务中断 | 依据 Phase 16 规则重新发现，不因内存状态丢失而消失 |
| 工具产生副作用后中断 | 记录进入接管，不盲目重复副作用 |
| 错误配置或端口占用 | 非零退出、日志可定位，重复失败触发启动频率限制 |
| 升级或回滚 | 服务使用对应版本，数据成套处理，不能出现只恢复业务库的混合状态 |
| 从非空备份恢复 | 身份、历史任务、记忆、两库与工作区关联有效，实际验证恢复分类 |
| 服务器重启 | 服务开机启动，原数据保留并完成恢复；与进程 SIGKILL 测试分别记录 |
| 可选 QQ 断线重连 | 主服务保持运行，恢复连接后协议处理与通知符合原有规则 |

健康检查使用 curl 等工具验证；Web 实际操作需在浏览器验证，覆盖打开页面、任务创建/取消、审批、设置保存和断线重连，不能仅凭 API 成功宣称界面通过。故障注入使用临时数据目录或专用验收实例，不作用于真实个人数据。

可增加一次 24 小时空闲与少量任务观察，记录进程重启次数、内存和磁盘变化；该观察仅提供运维基线，不作为高可用、吞吐或长期稳定性的结论。

## 13. 非目标与完成定义

本阶段不实现 Docker/Kubernetes、分布式调度、多实例故障转移、在线跨库备份、零停机升级、公共多用户服务、Windows 到 Linux 的运行状态迁移，或新的 Agent/记忆能力。

完成时交付：

- 实际修改文件、部署命令和目录/权限说明。
- 可验证的版本构建、systemd 启停、SSH 访问与健康检查步骤。
- 备份、非空数据恢复、升级及回滚记录。
- Debian 与 Windows 自动化结果，以及 Debian 进程异常和服务器重启验收结果。
- 实际通过的环境版本、尚未验证的外部连接和当前边界。

没有可用 Debian 环境时，可以交付方案、脚本与本地测试，但必须注明 **“Debian/systemd 实机验收未完成”**。不能以 Windows 测试、容器内无 systemd 的启动或静态 unit 检查代替服务器验收。

**最终目标：让一个已有的单实例 Agent 中枢能够被安装、运行、检查、备份和恢复；每项部署能力都有对应的验证记录。**

## 14. 实施记录（2026-11-14）

### 14.1 已交付

- `svior/web/server.py`：增加 live/ready 检查；由 FastAPI lifespan 启停应用、Uvicorn 统一处理信号；直接等待服务器协程，端口绑定失败沿正确清理路径非零退出。
- `svior/app.py`、`svior/storage.py`：独立 ready 状态在全部启动恢复结束后设置，关闭立即撤销；存储探针只查询已存在连接；增加不含正文和配置的生命周期/任务终态日志。
- `svior/__main__.py`：显式配置文件不存在时拒绝启动，检查端口范围，配置应用日志；默认桌面运行方式保持兼容。
- `deploy/debian/`：单实例 unit、无凭据设置与环境文件模板。环境文件调整为 root 控制目录下的 `/etc/svior.env`，不置于服务可写的配置目录；管理员单独备份恢复该文件。
- `scripts/build-linux.sh`：最终路径虚拟环境、锁定依赖、前端检查构建、全量测试、运行依赖精简、安装包静态资源检查，以及版本/工具/锁文件摘要 manifest。
- `scripts/backup.py`：停服检查、维护独占、双库与配置/工作区快照、摘要与 SQLite 副本校验、受保护恢复与尽力回滚。拒绝覆盖备份、链接和路径迁移，保留数据根与锁 inode。
- `scripts/smoke_linux.py`：临时数据与本地模型模拟，真实应用进程检查健康/静态/WebSocket、重复实例、端口冲突、持久任务恢复与产物；Linux 下额外执行信号中断及不重放副作用检查。
- `docs/deployment/debian.md`：安装、远程访问、日志、备份、恢复、升级和回滚操作手册。

### 14.2 实际验证与待验收

- Windows / Python 3.11.15 / SQLite 3.50.4：`uv run --locked pytest -q` 最终 **344 passed, 9 skipped**（55.00 秒）。跳过项为 5 个本机无符号链接创建权限测试、2 个 POSIX 属主测试、1 个 Linux 信号烟测及 1 个原有条件跳过项。
- 前端：`npm ci`、`npm run check`、`npm run build` 通过；Node.js 24.9.0、npm 11.6.0、uv 0.11.16。
- Windows 源码子进程烟测通过：健康检查、静态资源、WebSocket 事件、非空双库、queued/已领取任务恢复、去重、端口冲突非零退出及锁释放；Linux 信号分支明确跳过。
- Windows PyInstaller 构建 `dist/phase17/svior.exe` 与 `scripts/smoke_exe.py` 通过，覆盖冻结诊断、本地模拟模型完整任务、产物验证及 Web 启动。该烟测强制清理进程树，不代表 Linux 优雅关闭验收。
- WSL Debian 13 trixie amd64 / Python 3.13.5 / systemd 257.7-1：原生 Python 临时非空双库备份/验证/恢复通过，覆盖工作区、配置、旧状态保留、数字属主/权限、真实跨进程 flock 冲突、锁 inode、renameat2 禁止覆盖及符号链接拒绝；无需安装依赖，全部为临时数据。
- WSL `bash -n scripts/build-linux.sh` 通过；临时 unit 将尚未安装的解释器路径替换为现有 `/usr/bin/python3` 后通过 `systemd-analyze verify`，仅证明指令可解析，未启动 Svior 服务。

**Debian/systemd 实机验收未完成**：WSL 缺少 uv/pip、Node.js 和核心运行框架，完整 Linux 构建、应用信号烟测、真实 unit 启停、cgroup 清理及服务器重启均未执行。固定版本 Linux uv 下载执行被自动审批拒绝，未更换安装器绕过。BrowserOS neo 工具未连接，因此浏览器交互未验收；HTTP/WebSocket 检查不代替浏览器验收。真实模型、embedding 与 QQ 实连、24 小时观察均未执行。

### 14.3 边界

恢复对可捕获的操作异常尽力回滚，但不是跨两个目录/文件系统的断电原子事务。突然终止需依据恢复前完整副本和保留的 staging/old 现场人工恢复。SQLite 自行解释有效已提交 WAL 前缀；归档摘要证明复制一致，不能证明源 WAL 原先损坏时所有历史提交均可挽回。

服务运行用户与同 UID 的 Shell 之间没有秘密隔离。外部 `/etc/svior.env` 不属于目录快照，操作手册要求单独保存和恢复。真实 Debian 依赖安装、unit 生命周期、服务器重启以及长期观察未验证前，不宣称支持矩阵或生产稳定性已经成立。
