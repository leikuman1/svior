"""Web service entry; headless mode runs the backend without serving pages."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys


def main() -> int:
    parser = argparse.ArgumentParser(prog="svior", description="svior — Personal Agent Hub")
    parser.add_argument("--config", help="配置 JSON 路径")
    parser.add_argument("--headless", action="store_true", help="只启动后台运行时，不提供 Web 页面")
    parser.add_argument("--port", type=int, default=8000, help="Web 服务端口（默认 8000）")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument("--diagnose", action="store_true", help="检查安装和持久化后退出，不调用模型或 QQ")
    parser.add_argument("--framework-smoke", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("svior").setLevel(logging.INFO)
    if args.config:
        from pathlib import Path
        if not Path(args.config).is_file():
            parser.error("explicit configuration file does not exist")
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
        return asyncio.run(_web(args.config, args.port, open_browser=not args.no_browser))
    except KeyboardInterrupt:
        return 0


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


async def _web(config_path, port: int, open_browser: bool = True) -> int:
    from .app import SviorApp
    from .web import serve
    app = SviorApp(config_path)
    if open_browser:
        # Best effort: the browser opens once the server is accepting; a
        # failure (e.g. no default browser on a server) never blocks service.
        import threading
        import time
        import webbrowser

        def _open():
            time.sleep(1.5)
            try:
                webbrowser.open(f"http://127.0.0.1:{port}")
            except Exception:
                pass

        threading.Thread(target=_open, daemon=True).start()
    print(f"svior Web 服务启动中：http://127.0.0.1:{port}（Ctrl+C 退出）")
    await serve(app, port=port)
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
