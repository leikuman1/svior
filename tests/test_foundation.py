"""Phase-01 foundation tests: config, bus, storage."""
from __future__ import annotations

import asyncio

import pytest

from svior.bus import EventBus
from svior.config import GovernanceConfig, PolicyRule, SviorConfig
from svior.storage import Storage, fts_query, pack_floats, unpack_floats
from svior.types import (
    CHANNEL_FEISHU,
    Event,
    EventKind,
    MemoryLayer,
    MemoryRecord,
    Run,
    RunState,
    Task,
    TaskState,
    ToolCallRequest,
    sha256_text,
)


class TestConfig:
    def test_defaults(self):
        cfg = SviorConfig()
        assert cfg.llm.model
        assert cfg.feishu.debounce_seconds >= 0
        assert cfg.nodes.trust_tailscale_serve is True
        assert cfg.governance.rules

    def test_rule_specificity(self):
        rules = GovernanceConfig(rules=[
            PolicyRule(match="default", max_turns=10),
            PolicyRule(match="group:g:123", max_turns=5),
            PolicyRule(match="user:42", max_turns=1),
        ])
        cfg = SviorConfig(governance=rules)
        assert cfg.governance.rule_for("g:123", "1").max_turns == 5
        assert cfg.governance.rule_for("g:123", "42").max_turns == 1
        assert cfg.governance.rule_for("g:other", "1").max_turns == 10

    def test_load_merge(self, tmp_path):
        p = tmp_path / "svior.json"
        # Unknown legacy keys (e.g. napcat, planner, reviewer) are silently ignored.
        p.write_text('{"llm": {"model": "glm-4-test"}, "feishu": {"enabled": true}, "napcat": {"enabled": true}}', "utf-8")
        cfg = SviorConfig.load(p)
        assert cfg.llm.model == "glm-4-test"
        assert cfg.feishu.enabled is True
        # untouched defaults survive
        assert cfg.llm.request_timeout == 120.0

    def test_save_roundtrip(self, tmp_path):
        cfg = SviorConfig()
        cfg.feishu.allowed_groups = ["oc_123"]
        p = tmp_path / "out.json"
        cfg.save(p)
        cfg2 = SviorConfig.load(p)
        assert cfg2.feishu.allowed_groups == ["oc_123"]
        assert isinstance(cfg2.governance.rules[0], PolicyRule)
        assert cfg2.governance.rule_for("desktop", "local-user").max_turns == 24


class TestBus:
    async def test_pubsub(self):
        bus = EventBus()
        got = []
        unsub = bus.subscribe(lambda e: got.append(e) or asyncio.sleep(0), "log", "error")
        await bus.publish(Event(kind=EventKind.log, payload={"m": 1}))
        await bus.publish(Event(kind=EventKind.task_created, payload={}))  # filtered
        await asyncio.sleep(0.05)
        unsub()
        assert len(got) == 1
        await bus.close()

    async def test_queue_subscribe_and_overflow(self):
        bus = EventBus(queue_maxlen=2, history_size=10)
        q, unsub = bus.subscribe_queue("*")
        for i in range(5):
            await bus.publish(Event(kind=EventKind.log, payload={"i": i}))
        items = [q.get_nowait() for _ in range(q.qsize())]
        assert len(items) == 2  # oldest dropped, newest kept
        assert items[-1].payload["i"] == 4
        unsub()
        await bus.close()

    async def test_journal_survives_subscriber_overflow_and_drain(self):
        journal, received = [], []
        async def persist(event):
            journal.append(event.payload["i"])
        async def handle(event):
            received.append(event.payload["i"])
        bus = EventBus(queue_maxlen=2, journal=persist)
        bus.subscribe(handle)
        for i in range(10):
            await bus.publish(Event(EventKind.log, {"i": i}))
        await asyncio.wait_for(bus.drain(), 1)
        assert journal == list(range(10))
        assert received == [8, 9]
        await bus.close()

    async def test_history(self):
        bus = EventBus(history_size=3)
        for i in range(5):
            await bus.publish(Event(kind=EventKind.log, payload={"i": i}))
        h = bus.history()
        assert [e.payload["i"] for e in h] == [2, 3, 4]
        await bus.close()


class TestStorage:
    async def test_events(self, tmp_path):
        s = Storage(tmp_path / "a.db")
        await s.init()
        e = Event(kind=EventKind.task_created, payload={"x": 1}, task_id="t1")
        rid = await s.append_event(e)
        assert rid >= 1
        events = await s.recent_events(10, kind=EventKind.task_created)
        assert events[0].payload == {"x": 1}
        await s.close()

    async def test_task_run_roundtrip(self, tmp_path):
        s = Storage(tmp_path / "b.db")
        await s.init()
        t = Task(title="demo", goal="do it", acceptance=["tests pass"])
        t.transition(TaskState.queued)
        await s.upsert_task(t)
        got = await s.get_task(t.id)
        assert got.state == TaskState.queued
        assert got.acceptance == ["tests pass"]

        r = Run(task_id=t.id, state=RunState.running, started_at=1.0, worker="w1")
        await s.upsert_run(r)
        r.state = RunState.done
        r.result = {"ok": True}
        await s.upsert_run(r)
        runs = await s.list_runs(t.id)
        assert runs[0].state == RunState.done
        await s.close()

    async def test_message_dedup(self, tmp_path):
        s = Storage(tmp_path / "c.db")
        await s.init()
        assert await s.add_message(CHANNEL_FEISHU, "oc_1", "ou_1", "in", "hi", msg_key="m1")
        assert not await s.add_message(CHANNEL_FEISHU, "oc_1", "ou_1", "in", "hi", msg_key="m1")
        assert await s.add_message(CHANNEL_FEISHU, "oc_1", "ou_1", "in", "hi", msg_key="m2")
        msgs = await s.recent_messages(CHANNEL_FEISHU, "oc_1")
        assert len(msgs) == 2
        await s.close()

    async def test_memory_fts(self, tmp_path):
        s = Storage(tmp_path / "d.db")
        await s.init()
        rec = MemoryRecord(layer=MemoryLayer.semantic_fact, content="用户偏好深色主题")
        await s.upsert_memory(rec, embedding=[0.1, 0.2])
        rec2 = MemoryRecord(layer=MemoryLayer.preference, content="喜欢喝咖啡")
        await s.upsert_memory(rec2)
        hits = await s.search_fts("咖啡")
        assert len(hits) == 1 and hits[0].id == rec2.id
        emb = await s.all_embeddings()
        assert len(emb) == 1
        assert unpack_floats(pack_floats(emb[0][1])) == pytest.approx(emb[0][1])
        await s.delete_memory(rec2.id)
        assert await s.search_fts("咖啡") == []
        await s.close()

    async def test_kv_cas(self, tmp_path):
        s = Storage(tmp_path / "e.db")
        await s.init()
        assert await s.kv_compare_set("lease:t1", None, "w1")
        assert not await s.kv_compare_set("lease:t1", None, "w2")
        assert await s.kv_compare_set("lease:t1", "w1", "w2")
        assert await s.kv_get("lease:t1") == "w2"
        await s.close()


def test_types_utils():
    assert sha256_text("a") != sha256_text("b")
    call = ToolCallRequest(id="1", name="bash", arguments={"cmd": "dir"})
    assert call.arguments["cmd"] == "dir"
    assert fts_query('hello "world" x') == '"hello" AND "world" AND "x"'
