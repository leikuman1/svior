"""Temporary Web UI acceptance fixture; local deterministic runtime, no real accounts.

Run with ``uv run python scripts/smoke_workspace.py --port 18768`` and stop with
Ctrl+C. Configuration, databases and workspaces are removed on exit. This checks
real application routing/persistence and UI behavior, not model connectivity.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


async def main(port: int):
    # Never inherit real providers, tracing or messaging settings into this fixture.
    for name in list(os.environ):
        if name.upper().endswith(("API_KEY", "API_TOKEN")) or name.upper().startswith(("LANGCHAIN_", "LANGSMITH_", "OTEL_")):
            os.environ.pop(name, None)
    os.environ.update(LANGCHAIN_TRACING_V2="false", LANGSMITH_TRACING="false")
    from svior.app import SviorApp
    from svior.types import ApprovalRequest, Event, EventKind, new_id
    from svior.web.server import serve

    with tempfile.TemporaryDirectory(prefix="svior-workspace-fixture-") as temp:
        home = Path(temp)
        config = home / "svior.json"
        config.write_text(json.dumps({"data_dir": str(home / "data"),
            "llm": {"api_key": "", "fallback_models": []}, "embedding": {"enabled": False},
            "napcat": {"enabled": False}, "exploration": {"enabled": False}}), "utf-8")
        app = SviorApp(str(config))
        original_start = app._start_services

        async def fixture_start():
            await original_start()

            async def run(text, session_id="local", task_id=None, run_id=None,
                          role="executor", record_context=False, context_scope=None, **kwargs):
                run_id = run_id or new_id("run")
                await app.bus.publish(Event(EventKind.run_state, {"state": "running"},
                                             session_id=session_id, run_id=run_id, task_id=task_id))
                if role == "planner":
                    return {"ok": True, "output": '{"steps":["验证界面关联"],"artifacts":[]}', "run_id": run_id}
                if role == "reviewer":
                    return {"ok": True, "output": '{"verdict":"accept","reason":"本地模拟验收"}', "run_id": run_id}
                if "审批" in text:
                    request = ApprovalRequest(session_id=session_id, task_id=task_id, run_id=run_id,
                                              summary="模拟 Shell 审批", detail="echo workspace-acceptance\n" + "完整请求详情\n" * 50)

                    async def notify():
                        await app.bus.publish(Event(EventKind.approval_requested, {"id": request.id},
                                                     session_id=session_id, task_id=task_id, run_id=run_id))

                    allowed = await app.engine.approvals.request(request, notify)
                    await app.bus.publish(Event(EventKind.approval_resolved, {"id": request.id, "allow": allowed},
                                                 session_id=session_id, task_id=task_id, run_id=run_id))
                    output = "审批已允许，模拟操作完成。" if allowed else "审批已拒绝，未执行操作。"
                elif "失败" in text:
                    return {"ok": False, "error": "模拟请求失败，可重新发送。", "output": "", "run_id": run_id}
                else:
                    await asyncio.sleep(2 if "慢" in text else .15)
                    output = f"收到：{text}\n\n## 本地验证回复\n\n支持 **Markdown**、列表与代码：\n\n- 消息保存在当前会话\n- 后台任务独立运行\n\n```python\nprint('svior workspace')\n```\n\n[安全链接](https://example.com)"
                if record_context:
                    await app.context.record(context_scope or session_id, text, output)
                await app.bus.publish(Event(EventKind.run_state, {"state": "done"},
                                             session_id=session_id, run_id=run_id, task_id=task_id))
                return {"ok": True, "output": output, "run_id": run_id, "artifacts": [], "usage": {}}

            app.engine.run = run

        app._start_services = fixture_start
        print(f"Workspace fixture http://127.0.0.1:{port} (temporary data; mocked runtime)", flush=True)
        await serve(app, port=port)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18768)
    args = parser.parse_args()
    asyncio.run(main(args.port))
