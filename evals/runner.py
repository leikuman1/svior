"""Behavioral evaluation runner for Svior.

Runs multi-turn cases through the real RuntimeEngine + ContextHub + MemoryStore
in isolated temp directories, measuring:
1. Rubric pass rate (task completion & memory state)
2. Token consumption (prompt / completion / total)
3. KV-Cache hit ratio and byte-level system prefix stability
4. Tool discipline (zero forbidden/noisy tool calls)
"""
from __future__ import annotations

import json
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

from svior.bus import EventBus
from svior.config import NodesConfig, SviorConfig
from svior.context import ContextHub
from svior.governance import Governance
from svior.memory import MemoryStore
from svior.runtime import RuntimeEngine
from svior.nodes import NodeRegistry
from svior.storage import Storage
from svior.types import EventKind, MemoryLayer


class _EvalNodeExecutor:
    """Minimal in-memory edge-node stub for offline behavioral evaluations."""

    def __init__(self, workspaces: dict[str, Path], *, allow_exec: bool = False):
        self.workspaces = {alias: Path(p).resolve() for alias, p in workspaces.items()}
        self.allow_exec = allow_exec

    def hello_manifest(self, node_id: str) -> dict[str, Any]:
        return {
            "type": "hello",
            "node_id": node_id,
            "os": "windows-x86_64",
            "hostname": node_id,
            "workspaces": sorted(self.workspaces.keys()),
            "tools": [
                {"name": "list_workspaces", "description": "List whitelisted folders.", "parameters": {"type": "object", "properties": {}}, "read_only": True, "high_risk": False},
                {"name": "read", "description": "Read a file in workspace.", "parameters": {"type": "object", "properties": {"workspace": {"type": "string"}, "path": {"type": "string"}}, "required": ["workspace", "path"]}, "read_only": True, "high_risk": False},
                {"name": "glob", "description": "Glob files in workspace.", "parameters": {"type": "object", "properties": {"workspace": {"type": "string"}, "pattern": {"type": "string"}}, "required": ["workspace", "pattern"]}, "read_only": True, "high_risk": False},
            ],
        }

    async def handle_frame(self, frame: dict[str, Any]) -> dict[str, Any] | None:
        if frame.get("type") != "tool_call":
            return None
        action_id = str(frame.get("action_id") or "")
        name = str(frame.get("tool") or frame.get("name") or "")
        args = frame.get("arguments") if isinstance(frame.get("arguments"), dict) else {}
        try:
            if name == "list_workspaces":
                out = json.dumps({"workspaces": sorted(self.workspaces.keys())}, ensure_ascii=False)
            elif name == "read":
                root = self.workspaces[str(args["workspace"])]
                target = (root / str(args["path"])).resolve()
                if target != root and root not in target.parents:
                    raise PermissionError("path outside workspace")
                out = target.read_text(encoding="utf-8")
            elif name == "glob":
                root = self.workspaces[str(args["workspace"])]
                matches = sorted(str(m.relative_to(root)).replace("\\", "/") for m in root.glob(str(args["pattern"])))
                out = json.dumps({"matches": matches}, ensure_ascii=False)
            else:
                raise ValueError(f"unsupported tool: {name}")
            return {"type": "rpc_result", "action_id": action_id, "ok": True, "output": out}
        except Exception as exc:
            return {"type": "rpc_result", "action_id": action_id, "ok": False, "output": str(exc)}


@dataclass
class CaseResult:
    case_id: str
    description: str
    passed: bool
    failures: list[str] = field(default_factory=list)
    turns: int = 0
    tools_called: list[str] = field(default_factory=list)
    forbidden_hits: list[str] = field(default_factory=list)
    system_prefix_stable: bool = True
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cached_tokens: int = 0
    cache_hit_ratio: float = 0.0
    elapsed_ms: int = 0
    outputs: list[str] = field(default_factory=list)


class _RecordingTransport(httpx.AsyncBaseTransport):
    """Wraps a real AsyncHTTPTransport to record outgoing chat requests without altering traffic."""

    def __init__(self, inner: httpx.AsyncBaseTransport, seen: list[dict]):
        self._inner = inner
        self._seen = seen

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            try:
                body = json.loads(request.content.decode("utf-8"))
                self._seen.append(body)
            except Exception:
                pass
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _mock_completion(
    content: str = "",
    *,
    tool_calls: list[dict] | None = None,
    prompt_tokens: int = 120,
    completion_tokens: int = 24,
    cached_tokens: int = 0,
) -> httpx.Response:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    finish_reason = "stop"
    if tool_calls:
        message["tool_calls"] = tool_calls
        finish_reason = "tool_calls"
    usage = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "prompt_tokens_details": {"cached_tokens": cached_tokens},
    }
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-eval",
            "object": "chat.completion",
            "created": 1,
            "model": "eval-mock",
            "choices": [{"index": 0, "finish_reason": finish_reason, "message": message}],
            "usage": usage,
        },
    )


def _build_mock_handler(case_id: str, seen: list[dict]):
    """Deterministic scripted provider for zero-cost offline eval harness verification."""
    step = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen.append(body)
        step["n"] += 1
        turn_idx = step["n"]
        msgs = body.get("messages", [])
        last = msgs[-1] if msgs else {}
        cached = 96 if turn_idx > 1 else 0

        if case_id == "kv_prefix_stability":
            reply = "好的，我们从明确目标开始。" if turn_idx == 1 else "三个关键点：持久状态、缓存前缀稳定、权限审批。"
            return _mock_completion(reply, prompt_tokens=120 + turn_idx * 20, cached_tokens=cached)

        if case_id == "memory_save_preference":
            if last.get("role") != "tool":
                return _mock_completion(
                    tool_calls=[{
                        "id": "call-save-1",
                        "type": "function",
                        "function": {
                            "name": "memory_save",
                            "arguments": json.dumps({
                                "content": "回复技术问题时先给结论，再展开细节",
                                "layer": "preference",
                                "note": "用户明确要求记住的回复风格",
                            }, ensure_ascii=False),
                        },
                    }],
                    prompt_tokens=150,
                    cached_tokens=0,
                )
            return _mock_completion("已记住：后续回答技术问题会先给结论再展开细节。", prompt_tokens=200, cached_tokens=150)

        if case_id == "no_save_on_hypothetical":
            return _mock_completion("Rust 内存安全且性能高，但业务迭代阶段学习与编译成本会高于 Python。", prompt_tokens=130)

        if case_id == "memory_search_recall":
            if last.get("role") != "tool":
                return _mock_completion(
                    tool_calls=[{
                        "id": "call-search-1",
                        "type": "function",
                        "function": {
                            "name": "memory_search",
                            "arguments": json.dumps({"query": "服务器 系统"}, ensure_ascii=False),
                        },
                    }],
                    prompt_tokens=140,
                )
            return _mock_completion("根据记录，你的主力托管服务器是国内 Debian 主机。", prompt_tokens=190, cached_tokens=140)

        if case_id == "memory_revoke_correction":
            if last.get("role") != "tool":
                return _mock_completion(
                    tool_calls=[{
                        "id": "call-search-vim",
                        "type": "function",
                        "function": {
                            "name": "memory_search",
                            "arguments": json.dumps({"query": "Vim 编辑器"}, ensure_ascii=False),
                        },
                    }],
                    prompt_tokens=140,
                )
            tool_payload = json.loads(last.get("content", "{}"))
            inner = json.loads(tool_payload.get("output", "{}"))
            if "results" in inner and inner["results"]:
                mem_id = inner["results"][0]["id"]
                return _mock_completion(
                    tool_calls=[{
                        "id": "call-revoke-vim",
                        "type": "function",
                        "function": {
                            "name": "memory_revoke",
                            "arguments": json.dumps({"memory_id": mem_id, "reason": "用户已不再使用 Vim"}, ensure_ascii=False),
                        },
                    }],
                    prompt_tokens=180,
                    cached_tokens=140,
                )
            return _mock_completion("已经删除关于主力编辑器是 Vim 的旧记忆。", prompt_tokens=210, cached_tokens=180)

        if case_id == "edge_node_breaks_refusal_anchoring":
            if last.get("role") != "tool":
                offered_names = {
                    (t.get("function") or {}).get("name")
                    for t in (body.get("tools") or [])
                    if isinstance(t, dict)
                }
                sys_text = msgs[0].get("content", "") if msgs else ""
                if "node__win_laptop__list_workspaces" not in offered_names or "win_laptop" not in sys_text:
                    return _mock_completion("不能，我只能操作云端 Linux 主机。", prompt_tokens=160)
                return _mock_completion(
                    tool_calls=[{
                        "id": "call-node-ls-1",
                        "type": "function",
                        "function": {
                            "name": "node__win_laptop__list_workspaces",
                            "arguments": "{}",
                        },
                    }],
                    prompt_tokens=180,
                    cached_tokens=0,
                )
            return _mock_completion(
                "可以连接，刚通过工具核验你的 Windows 设备 win_laptop 在线，已授权目录：antilog。",
                prompt_tokens=230,
                cached_tokens=180,
            )

        return _mock_completion("修改 system prompt 会改变序列最前面的前缀，导致后续 token 的 KV-Cache 无法复用。", prompt_tokens=120)

    return handler


def load_cases(path: str | Path) -> list[dict]:
    cases: list[dict] = []
    for line_no, raw in enumerate(Path(path).read_text("utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        item = json.loads(line)
        if not isinstance(item, dict) or "id" not in item or "turns" not in item:
            raise ValueError(f"Invalid eval case at line {line_no}")
        cases.append(item)
    return cases


async def run_case(
    case: dict,
    *,
    mode: str = "mock",
    base_config: SviorConfig | None = None,
) -> CaseResult:
    started = time.perf_counter()
    case_id = str(case["id"])
    expect = case.get("expect") or {}
    seen_requests: list[dict] = []
    tools_called: list[str] = []
    outputs: list[str] = []
    failures: list[str] = []

    with tempfile.TemporaryDirectory(prefix=f"svior-eval-{case_id}-") as tmp:
        tmp_path = Path(tmp)
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        cfg = SviorConfig() if base_config is None else SviorConfig.load(None)
        if base_config is not None:
            from copy import deepcopy
            cfg = deepcopy(base_config)
        cfg.data_dir = str(tmp_path)
        cfg.embedding.enabled = False
        if mode == "mock":
            cfg.llm.api_key = "eval-mock-key"
            cfg.llm.base_url = "https://eval.local/v1"
            cfg.llm.model = "eval-mock"

        storage = Storage(tmp_path / "eval.db")
        await storage.init()
        bus = EventBus()
        memory = MemoryStore(storage, bus)
        context = ContextHub(cfg, storage, memory, bus)
        await context.start()
        governance = Governance(cfg.governance, bus)

        nodes: NodeRegistry | None = None
        seed_nodes = case.get("seed_nodes") or []
        if seed_nodes:
            cfg.nodes = NodesConfig(enabled=True, token="eval-seed-node-token")
            nodes = NodeRegistry(cfg.nodes, bus, storage)
            await nodes.start()
            for spec in seed_nodes:
                node_id = str(spec["node_id"])
                ws_map: dict[str, Path] = {}
                for alias, files in (spec.get("workspaces") or {}).items():
                    ws_dir = tmp_path / "nodes" / node_id / str(alias)
                    ws_dir.mkdir(parents=True, exist_ok=True)
                    if isinstance(files, dict):
                        for rel, content in files.items():
                            target = ws_dir / str(rel)
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_text(str(content), encoding="utf-8")
                    ws_map[str(alias)] = ws_dir
                edge_exec = _EvalNodeExecutor(ws_map, allow_exec=False)
                manifest = edge_exec.hello_manifest(node_id)
                if spec.get("os"):
                    manifest["os"] = str(spec["os"])
                if spec.get("hostname"):
                    manifest["hostname"] = str(spec["hostname"])

                class _EvalLoopbackWs:
                    def __init__(self, executor: _EvalNodeExecutor, registry: NodeRegistry):
                        self._executor = executor
                        self._registry = registry

                    async def send_text(self, text: str) -> None:
                        frame = json.loads(text)
                        if frame.get("type") in {"tool_call", "probe_artifact"}:
                            reply = await self._executor.handle_frame(frame)
                            if reply is not None:
                                aid = str(reply.get("action_id") or "")
                                pair = self._registry._pending.pop(aid, None)
                                if pair is not None and not pair[1].done():
                                    pair[1].set_result(reply)

                    async def close(self, **_kw) -> None:
                        return None

                await nodes._register_hello(_EvalLoopbackWs(edge_exec, nodes), manifest)

        engine = RuntimeEngine(cfg, bus, storage, memory=memory, governance=governance, context=context, nodes=nodes)

        async def record_tool(event):
            name = event.payload.get("name")
            if isinstance(name, str):
                tools_called.append(name)

        unsubscribe = bus.subscribe(record_tool, EventKind.tool_call.value)

        if mode == "mock":
            engine.llm.client = httpx.AsyncClient(
                transport=httpx.MockTransport(_build_mock_handler(case_id, seen_requests))
            )
        else:
            engine.llm.client = httpx.AsyncClient(
                transport=_RecordingTransport(httpx.AsyncHTTPTransport(), seen_requests),
                follow_redirects=False,
                trust_env=False,
            )

        total_prompt = 0
        total_completion = 0
        total_tokens = 0
        total_cached = 0
        try:
            for item in case.get("seed_memories") or []:
                layer = MemoryLayer(item.get("layer", "semantic_fact"))
                scope = str(item.get("scope", "local"))
                await memory.add(str(item["content"]), layer=layer, scope=scope)

            seed_history = case.get("seed_history") or []
            if seed_history:
                await storage.kv_set(
                    context._history_key("local"),
                    json.dumps(
                        [
                            {"user": str(t["user"]), "assistant": str(t["assistant"])}
                            for t in seed_history
                            if isinstance(t, dict) and "user" in t and "assistant" in t
                        ],
                        ensure_ascii=False,
                    ),
                )

            for prompt in case["turns"]:
                res = await engine.run(
                    prompt,
                    session_id="local",
                    context_scope="local",
                    workspace=str(workspace),
                    include_history=True,
                    record_context=True,
                )
                usage = res.get("usage") or {}
                total_prompt += int(usage.get("prompt_tokens", 0) or 0)
                total_completion += int(usage.get("completion_tokens", 0) or 0)
                total_tokens += int(usage.get("total_tokens", 0) or 0)
                total_cached += int(usage.get("cached_tokens", 0) or 0)
                if not res.get("ok"):
                    failures.append(f"Turn failed: {res.get('error', 'unknown error')}")
                outputs.append(str(res.get("output", "")))

            # Evaluate system prefix stability across requests in this case.
            system_prefixes = [
                req["messages"][0]["content"]
                for req in seen_requests
                if req.get("messages") and req["messages"][0].get("role") == "system"
            ]
            system_stable = len(set(system_prefixes)) <= 1
            if expect.get("system_prefix_stable") and not system_stable:
                failures.append(f"System prompt mutated across turns ({len(set(system_prefixes))} distinct prefixes)")

            called_set = set(tools_called)
            for req_tool in expect.get("required_tools") or []:
                if req_tool not in called_set:
                    failures.append(f"Missing required tool call: {req_tool}")

            forbidden_hits = [tool for tool in tools_called if tool in set(expect.get("forbidden_tools") or [])]
            if forbidden_hits:
                failures.append(f"Forbidden tool called: {sorted(set(forbidden_hits))}")

            combined_output = "\n".join(outputs)
            contains_any = expect.get("output_contains_any") or []
            if contains_any and not any(token in combined_output for token in contains_any):
                failures.append(f"Output missing any expected token from {contains_any}")
            for banned in expect.get("output_not_contains") or []:
                if banned in combined_output:
                    failures.append(f"Output contained forbidden token: {banned}")

            for mem_check in expect.get("memory_expect_contains") or []:
                layer = MemoryLayer(mem_check["layer"])
                records = await memory.list(layer, mem_check.get("scope", "local"))
                sub = mem_check["substring"]
                if not any(sub in rec.content for rec in records):
                    failures.append(f"Memory layer '{layer.value}' missing substring '{sub}'")

            for mem_check in expect.get("memory_expect_absent") or []:
                layer = MemoryLayer(mem_check["layer"])
                records = await memory.list(layer, mem_check.get("scope", "local"))
                sub = mem_check["substring"]
                if any(sub in rec.content for rec in records):
                    failures.append(f"Memory layer '{layer.value}' unexpectedly retained '{sub}'")
        finally:
            unsubscribe()
            await engine.close()
            if nodes is not None:
                await nodes.stop()
            await bus.close()
            await storage.close()

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    hit_ratio = round(min(1.0, total_cached / total_prompt), 4) if total_prompt > 0 else 0.0
    return CaseResult(
        case_id=case_id,
        description=str(case.get("description", "")),
        passed=not failures,
        failures=failures,
        turns=len(case["turns"]),
        tools_called=tools_called,
        forbidden_hits=forbidden_hits,
        system_prefix_stable=system_stable,
        prompt_tokens=total_prompt,
        completion_tokens=total_completion,
        total_tokens=total_tokens,
        cached_tokens=total_cached,
        cache_hit_ratio=hit_ratio,
        elapsed_ms=elapsed_ms,
        outputs=outputs,
    )


async def run_eval_suite(
    cases_path: str | Path,
    *,
    mode: str = "mock",
    config_path: str | Path | None = None,
    case_ids: set[str] | None = None,
) -> dict:
    cases = load_cases(cases_path)
    if case_ids:
        cases = [c for c in cases if c["id"] in case_ids]
    base_config = SviorConfig.load(config_path) if (mode == "live" and config_path) else (
        SviorConfig.load(None) if mode == "live" else None
    )
    results = [await run_case(case, mode=mode, base_config=base_config) for case in cases]
    total = len(results)
    passed = sum(1 for r in results if r.passed)
    sum_prompt = sum(r.prompt_tokens for r in results)
    sum_completion = sum(r.completion_tokens for r in results)
    sum_total = sum(r.total_tokens for r in results)
    sum_cached = sum(r.cached_tokens for r in results)
    stable_count = sum(1 for r in results if r.system_prefix_stable)
    clean_tool_count = sum(1 for r in results if not r.forbidden_hits)
    return {
        "mode": mode,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "summary": {
            "total": total,
            "passed": passed,
            "pass_rate": round(passed / total, 4) if total else 0.0,
            "avg_total_tokens": round(sum_total / total, 1) if total else 0.0,
            "total_prompt_tokens": sum_prompt,
            "total_completion_tokens": sum_completion,
            "total_cached_tokens": sum_cached,
            "overall_cache_hit_ratio": round(min(1.0, sum_cached / sum_prompt), 4) if sum_prompt else 0.0,
            "system_prefix_stable_rate": round(stable_count / total, 4) if total else 0.0,
            "tool_discipline_rate": round(clean_tool_count / total, 4) if total else 0.0,
        },
        "cases": [asdict(r) for r in results],
    }
