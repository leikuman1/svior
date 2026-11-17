# Debian 单机部署与维护

适用范围：单机、单实例、SQLite 本地文件系统，systemd 托管；Web 仅监听回环地址，通过 SSH 隧道访问。实施依据见 [Phase 17](../backend/phase-17-debian-deployment.md)。

验收目标为 Debian 13 amd64 / Python 3.13。当前真实 Debian 服务运行验收尚未完成，不能将本文当作已经验收的兼容性声明。最终测试记录见 Phase 17 末尾。

## 1. 安装前准备

管理员需要预先准备 Python 3.13、uv、git、Node.js、npm、curl 与 systemd。`scripts/build-linux.sh` 不安装操作系统包或工具、不配置 sudo，也不会自动下载 Python。工具版本由管理员固定并维护；每次构建会将实际版本写入 `build-manifest.json`，不要用自动跟随最新版的脚本安装它们。

建议先准备至少一份异机备份空间；磁盘需求取决于虚拟环境、工作区、两份 SQLite 数据库和备份保留数量。SQLite 必须位于本机文件系统，不使用 NFS/SMB 共享数据目录。

以下命令中的 `<revision>` 是管理员选定的提交 ID 或标签。构建以普通部署账户执行，安装 unit 与目录权限等步骤使用 sudo。所有命令需要逐步检查结果，不能跳过失败继续启动。

## 2. 创建用户与目录

首次安装执行一次。已存在的用户和目录应先检查，不重复重设属主或清空数据。

```bash
sudo useradd --system --user-group --home-dir /var/lib/svior --no-create-home --shell /usr/sbin/nologin svior
sudo install -d -o root -g root -m 0755 /opt/svior /opt/svior/releases
sudo install -d -o svior -g svior -m 0700 /etc/svior /var/lib/svior
sudo install -d -o root -g root -m 0700 /var/backups/svior
```

代码和虚拟环境最终由 root 管理，服务用户只读。配置目录由 svior 管理，因为设置保存使用临时文件加原子替换；仅让文件可写而目录不可写会导致保存失败。

可选环境文件放在 **`/etc/svior.env`**，归 root:root、权限 0600。它位于服务不可写的父目录内，避免被通过目录写权限替换。服务可见的 Key 仍可能随设置保存进入 JSON；它并不构成同一服务 UID 下的秘密隔离。

## 3. 构建指定版本

在最终路径创建版本目录，再以部署账户写入代码并构建。例如管理员先创建 `/opt/svior/releases/<revision>`，临时授予部署账户该目录权限，在其中检出所选版本。不要将 Windows `.venv` 复制到 Linux，也不要构建后移动虚拟环境。

在该发行目录执行：

```bash
git rev-parse HEAD
git status --short
bash scripts/build-linux.sh python3.13
```

构建会安装锁定依赖、执行前端类型检查和构建、运行 pytest，然后同步为不含开发 extras 的运行环境并检查已安装包中的静态资源。失败时不产生成功 manifest，也不切换当前服务。

检查 `build-manifest.json` 中的版本、revision、dirty 标记、锁文件摘要及检查结果。生产版本应来自已记录的代码状态；当前未提交的本地修改必须先单独审阅和记录。

构建完成后以管理员身份将该版本树归 root 管理，确保服务用户能够读取代码和执行虚拟环境程序，但不能写入它们。`current` 切换只在服务停止的维护窗口进行。首次安装时确认目标尚不存在，再创建：

```bash
sudo ln -s /opt/svior/releases/<revision> /opt/svior/current
```

运行时不执行 `uv run`、`uv sync` 或 `git pull`。unit 直接运行最终目录下的虚拟环境 Python。

## 4. 配置并安装服务

首次安装时确认以下目标不存在，再复制模板；更新版本时保留现有配置。

```bash
sudo install -o svior -g svior -m 0600 deploy/debian/svior.example.json /etc/svior/svior.json
sudo install -o root -g root -m 0600 deploy/debian/svior.env.example /etc/svior.env
sudo install -o root -g root -m 0644 deploy/debian/svior.service /etc/systemd/system/svior.service
```

使用管理员编辑器填写环境 Key（可留空完成首次启动），或稍后在 Web 设置中填写；不要把真实配置加入 Git。示例明确关闭 embedding、QQ 和探索，启用时再配置相应账户及权限。

```bash
sudo systemd-analyze verify /etc/systemd/system/svior.service
sudo systemctl daemon-reload
sudo systemctl enable --now svior.service
sudo systemctl status svior.service --no-pager
curl --fail --max-time 3 http://127.0.0.1:8000/health/ready
```

ready 返回 200 才表示应用完成启动恢复且存储可查询。`active` 仅表示进程已启动；`/health/live` 只证明 HTTP 事件循环能够响应。配置错误、端口冲突和实例锁冲突应非零退出；连续启动失败达到限制后，修正原因再执行 `systemctl reset-failed svior` 和 `systemctl start svior`。

缺少 Key 不影响管理界面就绪，实际模型调用会报告配置问题。服务仍需模型端点和可选 QQ 的出站网络权限。

## 5. 从个人电脑访问

```bash
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18000:127.0.0.1:8000 <user>@<server>
```

浏览器打开 `http://127.0.0.1:18000`。HTTP 和 WebSocket 共用隧道，服务器不用开放 8000 入站端口。

当前应用无 Web 登录，不允许将它直接绑定公网或作为公共反向代理站点。服务器本机能访问回环端口的其他用户/进程也位于信任边界内，适用于个人控制的主机。

unit 默认启用只读系统目录、隐藏 home、私有临时目录和无新权限。Agent 可写 `/var/lib/svior`、设置目录和私有 `/tmp`，不能直接修改安装目录或用户 home。Shell 使用系统 `/bin/sh` 语义；额外命令需管理员安装。所有 Shell 操作仍需应用审批，systemd 限制不等于容器沙箱。

## 6. 检查、日志与离线烟测

```bash
curl --fail --max-time 3 http://127.0.0.1:8000/health/live
curl --fail --max-time 3 http://127.0.0.1:8000/health/ready
sudo journalctl -u svior.service -n 100 --no-pager
sudo journalctl -u svior.service -f
sudo systemctl show svior.service -p NRestarts -p MainPID -p ActiveState -p SubState
```

`--diagnose` 会初始化数据库，不能对运行中的正式目录当健康探针使用。用临时数据执行源码/虚拟环境烟测：

```bash
/opt/svior/current/.venv/bin/python /opt/svior/current/scripts/smoke_linux.py --python /opt/svior/current/.venv/bin/python
```

烟测使用临时数据库和本地模型模拟服务，不使用真实模型/QQ 账户；覆盖静态资源、WebSocket、任务产物、重复实例及端口冲突。Linux 上额外检查 SIGTERM 与异常退出后的恢复，不能代替真实 unit 下的进程清理和服务器重启验收。

journal 的全局磁盘/时间保留策略由服务器管理员按主机用途设置；业务事件与聊天仍在 SQLite 内，不能把 journal 清理等同于应用历史清理。检查工作区与数据库增长，不自动删除用户产物。

## 7. 停机备份

维护命令不会自动启停 systemd；管理员显式控制服务状态。一次只进行一个安装、更新、备份或恢复操作。

```bash
sudo systemctl stop svior.service
sudo systemctl show svior.service -p ActiveState -p SubState -p ControlGroup
sudo /opt/svior/current/.venv/bin/python /opt/svior/current/scripts/backup.py backup \
  --data-dir /var/lib/svior --config-dir /etc/svior \
  --output /var/backups/svior/<unique-backup-name>
sudo /opt/svior/current/.venv/bin/python /opt/svior/current/scripts/backup.py verify \
  --snapshot /var/backups/svior/<unique-backup-name>
```

所有路径使用绝对路径，输出目标必须全新、父目录已存在，且不能位于源数据或配置目录内。默认检查 `svior.service` 已停止并取得数据目录 InstanceLock；`--offline` 仅用于无 systemd 的独立测试，仍强制锁。不要删除 `svior.lock` 解除独占。

快照覆盖配置目录、完整数据目录、业务库、checkpoint、现存 WAL/SHM 与工作区；记录路径、文件摘要和版本。两库完整性验证在副本上执行，由 SQLite 处理有效的已提交 WAL 前缀，不初始化源库。摘要证明复制一致和归档未改，不能证明源 WAL 原先损坏时所有历史提交都能挽回。失败不会清空源数据，也不删除旧备份。

**`/etc/svior.env` 不在配置目录快照内。** 停服后将它另行复制为该次快照的受限管理员附件，记录摘要并用 0600 权限保存；它不是 `verify` 验证范围。没有使用环境文件也要记录“无环境附件”。备份与恢复时必须成套管理这份附件，避免旧 JSON 配置与新环境 Key 混用。备份可能包含凭据、聊天和产物，限制读取并准备异机副本。

确认备份成功后，若操作前服务运行，显式 `systemctl start svior.service` 并检查 ready。备份失败先处理原因，不丢弃原始数据。清理旧备份由管理员依据保留策略执行，不提供自动删历史的默认任务。

## 8. 恢复与回滚

先在隔离环境验证恢复。备份不会撤销外部副作用，恢复旧状态可能重新出现待执行任务；首次恢复启动应限制出站连接、禁用 QQ/探索，核对任务与副作用后再恢复正常连接。

正式恢复前停止服务并保留现有环境文件。使用与备份匹配的代码版本；工具校验路径与操作系统，但不会证明任意版本间的数据库兼容性。

```bash
sudo systemctl stop svior.service
sudo /opt/svior/current/.venv/bin/python /opt/svior/current/scripts/backup.py restore \
  --snapshot /var/backups/svior/<backup-name> \
  --data-dir /var/lib/svior --config-dir /etc/svior \
  --save-current /var/backups/svior/<unique-before-restore-name> \
  --confirm-restore
```

`--save-current` 必须是全新路径，用于保留恢复前状态；该保存即使当前数据库损坏也可进行，manifest 将标记未通过 SQLite 验证。恢复保持原 data/config 目录及锁 inode，在 staging 校验后替换内容，失败尝试回滚并报告，不删除当前副本。

单独从对应备份的受限附件恢复 `/etc/svior.env`，保留 root:root 0600；没有使用环境文件的备份不能静默继承当前不同凭据。确认 `/etc/svior` 与 `/var/lib/svior` 属主仍为服务用户，且没有增加其他用户权限。

恢复支持受控异常后的尽力回滚，但跨目录替换不是断电或 SIGKILL 下的原子事务。操作途中突然终止时，使用 `--save-current` 和保留的 staging/old 现场人工恢复；不要在维护期间中断工具。

源路径保持 `/var/lib/svior` 与 `/etc/svior`，原根目录必须存在。维护用户需有两根父目录的 staging 创建权限，通常由 root 执行。不支持直接恢复到新目录、迁移 Windows 数据或在多台主机同时运行同一份任务；业务记录内的绝对工作区路径需要保持有效。

## 9. 升级流程

1. 在全新的最终版本目录构建，检查 manifest；旧服务继续运行。
2. 停服，生成完整数据库/配置备份并单独保存环境附件。
3. 记录旧链接目标，检查新路径，使用新的临时符号链接再原子替换 `/opt/svior/current`。
4. 启动新版本，检查 ready、页面静态资源、WebSocket 和最小任务；记录实际结果。
5. 失败则停服，保留失败现场；新版本已迁移或写入数据时，使用升级前完整备份、环境附件与旧代码一起回滚。

不能只切回代码而假设数据库向后兼容；不能只恢复 `svior.db` 而保留更新后的 checkpoint。回滚会丢失备份后的本地记录，无法撤销已经发送的消息或已执行命令。

## 10. QQ 与验收边界

NapCat 安装和登录独立处理，Svior 只复用正向 WebSocket 连接；优先回环或受控隧道，不直接公开 OneBot 接口。群白名单、用户授权和管理员审批规则照原有文档配置。

Phase 17 完整验收还需要真实 unit 下验证 cgroup 清理、异常重启、开机启动、服务器重启，以及浏览器中的任务、审批、设置与断线恢复。无账户时仅可报告模拟服务通过，不能声称真实模型、embedding 或 QQ 实连通过。
