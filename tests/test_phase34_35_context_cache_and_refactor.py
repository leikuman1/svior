"""Phase 34 & 35 regression tests: ContextDebugStore wire deduplication & cold
RAM hydration, modular prompt builder, split Storage/Settings/Router services,
and Tailscale Serve node settings hot-reload."""
from __future__ import annotations

import json

import pytest
from httpx import ASGITransport, AsyncClient

from svior.app import SviorApp
from svior.config import SviorConfig
from svior.context_debug import ContextDebugStore, build_context_debug_snapshot
from svior.runtime.prompts import build_system_prompt
from svior.runtime.registry import ToolDescriptor
from svior.storage import (
    CLAIMABLE_TASK_STATES,
    RECOVERY_OWNER,
    ClaimLost,
    Storage,
    fts_query,
    pack_floats,
    unpack_floats,
)
from svior.web import create_server


@pytest.mark.asyncio
async def test_context_debug_wire_deduplication_and_cold_ram_hydration(tmp_path):
    storage = Storage(tmp_path / "ctx_debug.db")
    await storage.init()
    try:
        store = ContextDebugStore(storage, max_per_scope=8)
        big_system = "Static system prompt prefix " + ("X" * 3000)
        tool_schemas = [
            {
                "type": "function",
                "function": {
                    "name": f"tool_{i}",
                    "description": f"Description {i} " + ("Y" * 200),
                    "parameters": {"type": "object", "properties": {}},
                },
            }
            for i in range(6)
        ]

        prev = None
        for step in range(1, 5):
            snap = build_context_debug_snapshot(
                wire_messages=[
                    {"role": "system", "content": big_system},
                    {"role": "user", "content": f"step {step}"},
                ],
                tool_schemas=tool_schemas,
                turn_usage={"prompt_tokens": 500 * step, "cached_tokens": 400 * (step - 1), "cache_hit_ratio": 0.8},
                model="deepseek-chat",
                role="executor",
                run_id="run-1",
                request_id=f"req-{step}",
                budget_chars=512_000,
                token_limit=500_000,
                env_fingerprint="fp-test",
                bound_descriptors={},
                redact=lambda s: s,
                previous=prev,
                context_window=128_000,
                compact_trigger_tokens=100_000,
            )
            await store.record("local", snap)
            prev = snap

        payload = await store.get("local")
        assert payload["latest"] is not None
        assert payload["latest"]["system_prompt"]["preview"] == big_system
        assert len(payload["latest"]["tools"]) == 6
        assert len(payload["shared_systems"]) == 1
        assert len(payload["shared_tools"]) == 1
        assert len(payload["recent"]) == 4
        # Newest entry (index 0) keeps full data; older entries share via hash pools.
        assert payload["recent"][0]["system_prompt"]["preview"] == big_system
        assert len(payload["recent"][0]["tools"]) == 6
        for entry in payload["recent"][1:]:
            assert entry["system_prompt"]["shared"] is True
            assert entry["system_prompt"]["preview"] == ""
            assert entry["tools"] == []
            assert entry["tools_shared"] is True
            assert entry["system_hash"] in payload["shared_systems"]
            assert entry["tools_hash"] in payload["shared_tools"]

        # Cold restart: a brand-new ContextDebugStore hydrates RAM on first get().
        restarted = ContextDebugStore(storage, max_per_scope=8)
        assert "local" not in restarted._recent
        cold = await restarted.get("local")
        assert "local" in restarted._recent
        assert cold["latest"]["request_id"] == "req-4"
        assert len(cold["recent"]) == 1
    finally:
        await storage.close()


def test_modular_build_system_prompt_is_deterministic_and_complete():
    class _FakeNodes:
        def manifest_summary(self, node_id: str):
            return {"os": "windows-x86_64", "workspaces": ["antilog", "notes"]}

    desc = ToolDescriptor(
        wire_name="node__win_pc__read",
        canonical_name="node:win_pc.read",
        namespace="node",
        description="Read file",
        parameters={"type": "object", "properties": {}},
        availability="device_bound",
        node_id="win_pc",
        read_only=True,
    )
    first = build_system_prompt(
        role="executor",
        allowed_tools={"read", "memory_search", "memory_save", "node__win_pc__read"},
        permitted=[desc],
        nodes=_FakeNodes(),
        catalog_prompt="\nExternal Tools Catalog:\n- mcp:demo.ping",
        static_context="Resident user preferences:\n- 简洁回复",
    )
    second = build_system_prompt(
        role="executor",
        allowed_tools={"read", "memory_search", "memory_save", "node__win_pc__read"},
        permitted=[desc],
        nodes=_FakeNodes(),
        catalog_prompt="\nExternal Tools Catalog:\n- mcp:demo.ping",
        static_context="Resident user preferences:\n- 简洁回复",
    )
    assert first == second
    assert "memory_search" in first
    assert "win_pc (os=windows-x86_64, workspaces=[antilog, notes]" in first
    assert "External Tools Catalog:" in first
    assert "ContextHub reference data" in first
    assert "简洁回复" in first


@pytest.mark.asyncio
async def test_storage_package_exports_and_tailscale_settings_hot_reload(tmp_path):
    assert RECOVERY_OWNER == "recovery"
    assert CLAIMABLE_TASK_STATES
    assert issubclass(ClaimLost, RuntimeError)
    assert fts_query("hello world") == '"hello" AND "world"'
    assert unpack_floats(pack_floats([1.5, -2.25])) == pytest.approx([1.5, -2.25])

    cfg_path = tmp_path / "svior.json"
    # Pre-Phase-35 config containing legacy napcat/planner/reviewer keys loads cleanly.
    cfg_path.write_text(
        json.dumps({
            "data_dir": str(tmp_path / "data"),
            "napcat": {"enabled": True, "ws_url": "ws://127.0.0.1:3001"},
            "planner": {"model": "old-planner"},
            "reviewer": {"model": "old-reviewer"},
        }),
        encoding="utf-8",
    )
    app = SviorApp(str(cfg_path))
    await app.start()
    try:
        async with AsyncClient(transport=ASGITransport(app=create_server(app)), base_url="http://test") as http:
            cfg_res = await http.get("/api/config")
            assert cfg_res.status_code == 200
            body = cfg_res.json()
            assert "napcat" not in body
            assert "planner" not in body
            assert "reviewer" not in body
            assert body["nodes"]["trust_tailscale_serve"] is True

            # Hot-toggle trust_tailscale_serve via SettingsService.
            save_res = await http.post(
                "/api/settings",
                json={"_revision": body["_revision"], "nodes": {"trust_tailscale_serve": False}},
            )
            assert save_res.status_code == 200
            assert save_res.json()["reloaded"] == ["nodes"]
            assert app.nodes.config.trust_tailscale_serve is False

            # Removed sections must be rejected cleanly by SettingsService.
            bad_res = await http.post("/api/settings", json={"napcat": {"enabled": True}})
            assert bad_res.status_code == 400
    finally:
        await app.stop()
