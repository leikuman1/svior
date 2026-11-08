"""Windows desktop entry; headless mode is available for diagnostics."""
from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys


def main() -> int:
    parser = argparse.ArgumentParser(prog="svior", description="svior — Personal Agent Harness")
    parser.add_argument("--config", help="配置 JSON 路径")
    parser.add_argument("--headless", action="store_true", help="只启动后台运行时")
    parser.add_argument("--diagnose", action="store_true", help="检查安装和持久化后退出，不调用模型或 QQ")
    parser.add_argument("--framework-smoke", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.framework_smoke:
        from .diagnostics import framework_smoke
        return asyncio.run(framework_smoke())
    if args.diagnose:
        return asyncio.run(_diagnose(args.config))
    if args.headless:
        try:
            return asyncio.run(_headless(args.config))
        except KeyboardInterrupt:
            return 0
    try:
        from .desktop import run_desktop
        return run_desktop(args.config)
    except ImportError as exc:
        print(f"桌面组件无法加载：{exc}\n开发环境请执行 uv sync --all-extras", file=sys.stderr)
        return 1


async def _diagnose(config_path):
    import platform
    import sqlite3
    from .config import SviorConfig
    from .storage import Storage
    from importlib.metadata import version
    from deepagents import create_deep_agent
    from langchain_openai import ChatOpenAI
    from langgraph.graph import StateGraph
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
    frameworks = {name: version(name) for name in (
        "deepagents", "langchain", "langchain-openai", "langgraph", "langgraph-checkpoint-sqlite")}
    config = SviorConfig.load(config_path)
    path = config.resolve_data_dir() / "svior.db"
    storage = Storage(path)
    await storage.init()
    await storage.close()
    print(json.dumps({"app": "svior", "python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
                      "storage": "ok", "database": str(path.resolve()), "frameworks": frameworks,
                      "api_key_configured": bool(config.llm.resolve_key()),
                      "napcat_enabled": config.napcat.enabled}, ensure_ascii=False, indent=2))
    return 0


async def _headless(config_path):
    from .app import SviorApp
    app = SviorApp(config_path)
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stopped.set)
        except (NotImplementedError, RuntimeError):
            pass
    await app.start()
    print("svior 后台已启动，Ctrl+C 退出。")
    try:
        await stopped.wait()
    finally:
        await app.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
