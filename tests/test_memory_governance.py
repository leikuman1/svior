"""Offline contracts for scoped memory, file lifecycle and policy enforcement."""
import asyncio
from dataclasses import replace

import pytest
import pytest_asyncio

from svior.bus import EventBus
from svior.config import GovernanceConfig, PolicyRule
from svior.governance import Governance
from svior.memory import MemoryStore
from svior.storage import Storage
from svior.types import ChannelMessage, Decision, EventKind, MemoryLayer


@pytest_asyncio.fixture
async def store(tmp_path):
    storage = Storage(tmp_path / "memory.db")
    await storage.init()
    try:
        yield MemoryStore(storage)
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_exact_scope_and_no_global_inheritance(store):
    await store.add("secret apple user one", scope="qq:u:1")
    await store.add("secret apple user two", scope="qq:u:2")
    await store.add("secret apple group", scope="qq:g:1")
    await store.add("secret apple global")
    for scope in ("qq:u:1", "qq:u:2", "qq:g:1", "global"):
        result = await store.recall("secret apple", scope)
        assert len(result) == 1
        assert result[0].scope == scope
        missing_context = await store.context("secret apple", "missing")
        assert all(word not in missing_context for word in ("secret", "apple"))
    assert await store.recall("apple", "local:desktop") == []


@pytest.mark.asyncio
async def test_dedup_layers_scopes_and_restart(store):
    a, b = await asyncio.gather(store.add("  Tea   preference  ", scope="qq:u:1"),
                                store.add("tea preference", scope="qq:u:1"))
    assert a.id == b.id
    duplicate_store = MemoryStore(store.storage)
    assert (await duplicate_store.add("TEA preference", scope="qq:u:1")).id == a.id
    other = await store.add("tea preference", scope="qq:u:2")
    layered = await store.add("tea preference", MemoryLayer.preference, "qq:u:1")
    assert len({a.id, other.id, layered.id}) == 3
    assert len(await store.list(scope="qq:u:1")) == 2
    assert len(await store.recall("tea", "qq:u:1")) == 1
    assert (await store.recall("tea", "qq:u:1", ["preference"]))[0].id == layered.id
    assert await store.recall("tea", "qq:u:1", []) == []


@pytest.mark.asyncio
async def test_expiry_revoke_and_audit(store, monkeypatch):
    bus = EventBus()
    store.bus = bus
    clock = [1000.0]
    monkeypatch.setattr("svior.memory.time.time", lambda: clock[0])
    record = await store.add("temporary orange fact", meta={"ttl_seconds": 5})
    assert await store.recall("orange")
    clock[0] = 1006.0
    assert await store.recall("orange") == []
    assert await store.list() == []
    renewed = await store.add("temporary orange fact", meta={"ttl_seconds": 5})
    assert renewed.id == record.id
    assert await store.recall("orange")
    await store.revoke(renewed.id)
    assert await store.recall("orange") == []
    assert await store.storage.search_fts("orange") == []
    assert await store.storage.get_memory(renewed.id) is None
    assert [e.payload["op"] for e in bus.history(kind=EventKind.memory_op)] == ["add", "add", "revoke"]
    assert all("content" not in e.payload for e in bus.history())
    await bus.close()


@pytest.mark.asyncio
async def test_local_fallback_label_and_budget(store):
    await store.add("用户喜欢绿色的茶和安静的环境", scope="qq:u:1")
    result = await store.recall("绿色", "qq:u:1")
    assert len(result) == 1
    assert result[0].meta["retrieval_method"] == "fts+lexical_fallback"
    assert "lexical fallback" in await store.context("绿色", "qq:u:1")
    assert len(await store.context("绿色", "qq:u:1", max_chars=40)) <= 40
    assert await store.context("绿色", "qq:u:1", max_chars=0) == ""
    assert await store.recall("", "qq:u:1") == []
    assert await store.recall("绿色", "qq:u:1", limit=0) == []


@pytest.mark.asyncio
async def test_embedding_cosine_and_graceful_failure(store):
    async def embed(text):
        return [1.0, 0.0] if text in {"canine", "dog"} else [0.0, 1.0]

    store.embedder = embed
    dog = await store.add("dog", scope="qq:u:1")
    await store.add("cat", scope="qq:u:1")
    await store.add("canine private secret", scope="qq:u:2")
    result = await store.recall("canine", "qq:u:1")
    assert result[0].id == dog.id
    assert all(r.scope == "qq:u:1" for r in result)
    assert "embedding_cosine" in result[0].meta["retrieval_method"]

    def unavailable(text):
        raise RuntimeError("offline")

    store.embedder = unavailable
    await store.add("local lexical fallback")
    assert await store.recall("lexical")
    assert "embedding_cosine" not in (await store.recall("lexical"))[0].meta["retrieval_method"]
    assert len(await store.storage.all_embeddings()) == 3


@pytest.mark.asyncio
async def test_revoke_during_embedding_cannot_return_loaded_candidate(store):
    record = await store.add("durable coconut memory", scope="qq:u:1")
    entered = asyncio.Event()
    resume = asyncio.Event()

    async def embed(text):
        entered.set()
        await resume.wait()
        return [1.0, 0.0]

    store.embedder = embed
    pending = asyncio.create_task(store.recall("coconut", "qq:u:1"))
    await entered.wait()
    await store.revoke(record.id)
    resume.set()
    assert await pending == []


@pytest.mark.asyncio
async def test_time_decay_and_unrelated_results(store):
    recent = await store.add("fresh shared token")
    old = await store.add("old shared token")
    # Age the old row directly, because storage intentionally preserves creation
    # timestamps during upserts; use its transactional adapter in this fixture.
    await store.storage._run(lambda conn: conn.execute(
        "UPDATE memories SET created_at=created_at-? WHERE id=?", (86400 * 365, old.id)))
    result = await store.recall("shared token")
    assert result[0].id == recent.id
    assert result[0].meta["retrieval_score"] > result[1].meta["retrieval_score"]
    assert await store.recall("zzzzzzzz") == []


@pytest.mark.asyncio
async def test_file_binding_identity_hash_expiry_and_revoke(store, tmp_path, monkeypatch):
    path = tmp_path / "context.txt"
    path.write_text("bound grapefruit context", encoding="utf-8")
    clock = [1000.0]
    monkeypatch.setattr("svior.memory.time.time", lambda: clock[0])
    record = await store.bind_file(str(path), "qq:u:1", ttl_seconds=5)
    assert await store.recall("grapefruit", "qq:u:1")
    assert await store.recall("grapefruit", "qq:u:2") == []
    path.write_text("changed grapefruit context", encoding="utf-8")
    assert await store.recall("grapefruit", "qq:u:1") == []
    record = await store.bind_file(str(path), "qq:u:1", ttl_seconds=5)
    clock[0] += 6
    assert await store.recall("grapefruit", "qq:u:1") == []
    record = await store.bind_file(str(path), "qq:u:1", ttl_seconds=5)
    assert await store.recall("grapefruit", "qq:u:1")
    await store.revoke(record.id)
    assert await store.recall("grapefruit", "qq:u:1") == []
    await store.bind_file(str(path), "qq:u:1")
    path.unlink()
    assert await store.recall("grapefruit", "qq:u:1") == []
    with pytest.raises(ValueError):
        await store.bind_file(str(path), "qq:u:1", ttl_seconds=0)


@pytest.mark.asyncio
async def test_session_task_helpers_and_invalid_inputs(store):
    session = await store.remember_session("qq:u:1", "session banana transcript")
    assert session.scope == "qq:u:1"
    assert session.layer == MemoryLayer.session_text
    assert await store.recall("banana") == []
    summary = await store.summarize_task("task-one", "banana task result", "qq:u:1")
    assert summary.layer == MemoryLayer.task_summary
    assert summary.meta["task_id"] == "task-one"
    with pytest.raises(ValueError):
        await store.add(" ")
    with pytest.raises(ValueError):
        await store.add("fact", scope="")
    with pytest.raises(ValueError):
        await store.add("fact", scope="qq:u:1", meta={"file_binding": {"scope": "qq:u:2"}})


def test_local_defaults_and_remote_restrictions():
    governance = Governance(GovernanceConfig())
    local = governance.rule_for("desktop", "local-user", "local:desktop")
    assert governance.decide("write", local) == Decision.allow
    assert governance.decide("bash", local) == Decision.approval
    assert governance.decide("unknown", local) == Decision.deny
    for chat, session in (("g:123", "qq:g:123"), ("u:123", "qq:u:123"),
                          ("123", "qq:u:123"), ("g:123", "")):
        rule = governance.rule_for(chat, "123", session)
        assert governance.decide("read", rule) == Decision.allow
        assert governance.decide("write", rule) == Decision.deny
        assert governance.decide("bash", rule) == Decision.deny
        assert not rule.allow_task_spawn
    denied = replace(local, denied_tools=["bash", "read"])
    assert governance.decide("bash", denied) == Decision.deny
    assert governance.decide("read", denied) == Decision.deny
    approval_only = replace(local, allowed_tools=[], approval_tools=["bash"])
    assert governance.decide("bash", approval_only) == Decision.deny


@pytest.mark.parametrize("selector", ["group:123", "group:g:123"])
def test_rule_precedence_group_aliases_and_spawn(selector):
    group = PolicyRule(match=selector, allowed_tools=["write"], allow_task_spawn=False)
    user = PolicyRule(match="user:456", allowed_tools=["edit"])
    session = PolicyRule(match="session:qq:g:123", allowed_tools=["bash"])
    governance = Governance(GovernanceConfig(rules=[group, user, session]))
    assert governance.rule_for("g:123", "456", "qq:g:123").match == session.match
    assert governance.rule_for("g:123", "456", "qq:g:other").match == user.match
    assert governance.rule_for("g:123", "789", "qq:g:123").match == session.match
    assert governance.rule_for("g:123", "789").match == selector
    assert governance.rule_for("123", "789", "qq:g:123").match == session.match
    no_spawn = replace(group, allowed_tools=["spawn_task"])
    assert governance.decide("spawn_task", no_spawn) == Decision.deny
    explicit = replace(no_spawn, allow_task_spawn=True)
    assert governance.decide("spawn_task", explicit) == Decision.allow


def test_rate_limit_uses_monotonic_and_isolates_channel_chat(monkeypatch):
    governance = Governance(GovernanceConfig(rules=[PolicyRule(rate_per_minute=2)]))
    clock = [100.0]
    monkeypatch.setattr("svior.governance.time.monotonic", lambda: clock[0])
    group = ChannelMessage("qq", "g:123", "456", is_group=True, ts=0)
    other_sender = replace(group, sender_id="789", ts=10**20)
    private = ChannelMessage("qq", "u:123", "123")
    local = ChannelMessage("local", "123", "local-user")
    assert governance.inbound_allowed(group)
    assert governance.inbound_allowed(other_sender)
    assert not governance.inbound_allowed(group)
    assert governance.inbound_allowed(private)
    assert governance.inbound_allowed(local)
    assert governance.scope_for(group) == "qq:g:123"
    assert governance.memory_scope(private) == "qq:u:123"
    assert governance.session_id_for(local) == "local:123"
    clock[0] += 60
    assert governance.inbound_allowed(group)
    disabled = Governance(GovernanceConfig(rules=[PolicyRule(rate_per_minute=0)]))
    assert not disabled.inbound_allowed(local)
