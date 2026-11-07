# Phase 01 — svior 工程地基

日期：2026-11-07。

## 范围

根据 docs/project.md 的 Personal Agent Harness 建设 svior。第一版面向 Windows exe，后端使用 Python；Telegram 替换成 NapCat 的 QQ / OneBot 11 通道。并行划分运行时、编排、记忆与治理、QQ 通道和原生桌面五个实现工作包。

现有 docs/front/phase-01.md 属于用户已有修改，保留。各后续阶段单独留痕。

## 实现

- Python 3.11、uv、SQLite WAL / FTS5。
- svior/types.py 定义 Task / Run / Event / Memory / Approval / Receipt 契约。
- svior/bus.py 提供有界订阅队列和历史环形缓冲。
- svior/storage.py 实现事件、任务、执行记录、消息去重、记忆、回执与租约 CAS 持久化。
- svior/config.py 支持 JSON / 环境变量配置、模型接口与 NapCat 配置。
- 桌面采用 PySide6 QWidget，后台 asyncio 在独立线程执行。

## 验证与边界

测试集中于 tests/test_foundation.py；最终实测结果见 phase-06-integration.md。模型默认提供 OpenAI 兼容协议，可在设置修改地址与模型。当前没有接入 Pi SDK / Herdr / mem0 / Turso，采用 Python 模块实现首版本地能力，不能据此声称达到参考材料的所有生产级能力。
