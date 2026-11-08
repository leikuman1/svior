"""Persistent context boundaries and real HTTP transport embedding contracts."""
import asyncio
import json
import uuid

import httpx
import pytest
import pytest_asyncio

from svior.bus import EventBus
from svior.config import PolicyRule, SviorConfig
from svior.context import ContextHub
from svior.embedding import EmbeddingClient, EmbeddingError
from svior.memory import MemoryStore
from svior.storage import Storage
from svior.types import ChannelMessage, MemoryLayer


@pytest_asyncio.fixture
async def hub(tmp_path):
    storage = Storage(tmp_path / "context.db")
    await storage.init()
    instance = ContextHub(SviorConfig(), storage, MemoryStore(storage))
    await instance.start()
    try:
        yield instance
    finally:
        await storage.close()


def mock_client(client, handler):
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_identity_cas_concurrent_connections_and_restart(tmp_path):
    path = tmp_path / "identity.db"
    first, second = Storage(path), Storage(path)
    await first.init()
    await second.init()
    try:
        a = ContextHub(SviorConfig(), first, MemoryStore(first))
        b = ContextHub(SviorConfig(), second, MemoryStore(second))
        await asyncio.gather(a.start(), b.start())
        assert (await a.identity()) == (await b.identity())
        identity = await a.identity()
        assert str(uuid.UUID(identity["uuid"])) == identity["uuid"]
        assert set(identity) == {"uuid", "name", "persona", "owner"}
        await a.record("local", "hello", "hello back")
        await first.close()
        await first.init()
        restarted = ContextHub(SviorConfig(), first, MemoryStore(first))
        assert await restarted.identity() == identity
        assert (await restarted.build("next", "local"))["messages"] == [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hello back"},
        ]
    finally:
        await first.close()
        await second.close()


@pytest.mark.asyncio
async def test_resident_preferences_ignore_query_overlap_and_scope(hub):
    own = await hub.memory.add("请始终用中文回答", MemoryLayer.preference, "local")
    await hub.memory.add("PRIVATE remote preference", MemoryLayer.preference, "qq:u:2")
    await hub.memory.add("GLOBAL private preference", MemoryLayer.preference, "global")
    result = await hub.build("zzzz no overlap", "local")
    assert own.content in result["system"]
    assert "PRIVATE" not in result["system"] and "GLOBAL" not in result["system"]
    assert result["metadata"]["sources"] == [{
        "kind": "resident", "scope": "local", "id": own.id,
        "chars": len(own.content) + 1,
    }]
    assert hub.config.identity.persona in result["system"]


@pytest.mark.asyncio
async def test_recall_extra_scopes_require_supplied_rule(hub):
    await hub.memory.add("coconut LOCAL secret", scope="local")
    await hub.memory.add("coconut SHARED fact", scope="shared:kb")
    await hub.memory.add("coconut PRIVATE fact", scope="qq:u:2")
    await hub.memory.add("coconut own fact", scope="qq:u:1")
    hub.config.governance.rules[0].knowledge_scopes = ["local", "qq:u:2"]
    result = await hub.build("coconut", "qq:u:1")
    assert "own fact" in result["system"]
    assert all(word not in result["system"] for word in ("LOCAL", "SHARED", "PRIVATE"))
    rule = PolicyRule(knowledge_scopes=["shared:kb", "shared:kb"])
    result = await hub.build("coconut", "qq:u:1", rule)
    assert "SHARED fact" in result["system"] and "LOCAL" not in result["system"]
    assert result["metadata"]["knowledge_scopes"] == ["qq:u:1", "shared:kb"]
    disabled = await hub.build("coconut", "local", PolicyRule(memory_layers=[]))
    assert not disabled["metadata"]["sources"]


@pytest.mark.asyncio
async def test_exact_context_budgets_and_complete_pairs(hub):
    cfg = hub.config.context
    cfg.recent_turns, cfg.history_chars = 2, 80
    cfg.resident_chars, cfg.recall_chars = 21, 37
    cfg.consolidate = False
    for index in range(5):
        await hub.record("local", f"user{index}" * 2, f"assistant{index}" * 2)
    await hub.memory.add("coconut resident" * 5, MemoryLayer.preference, "local")
    await hub.memory.add("coconut recall" * 10, scope="local")
    result = await hub.build("coconut", "local")
    assert len(result["messages"]) == 4
    assert sum(len(m["content"]) for m in result["messages"]) <= 80
    for kind, budget in (("resident", 21), ("recall", 37)):
        assert sum(s["chars"] for s in result["metadata"]["sources"] if s["kind"] == kind) <= budget
    assert [m["role"] for m in result["messages"]] == ["user", "assistant"] * 2
    await hub.record("local", "u" * 1000, "a" * 1000)
    messages = (await hub.build("", "local"))["messages"]
    assert len(messages) == 2 and sum(len(m["content"]) for m in messages) == 80
    assert not (await hub.build("", "local", history=False))["messages"]
    cfg.recent_turns = cfg.resident_chars = cfg.recall_chars = 0
    result = await hub.build("coconut", "local")
    assert result["messages"] == [] and result["metadata"]["sources"] == []
    await hub.record("local", "still", "valid")
    assert json.loads(await hub.storage.kv_get(hub._history_key("local"))) == []


@pytest.mark.asyncio
async def test_concurrent_history_updates_across_hubs(hub):
    hub.config.context.recent_turns = 30
    hub.config.context.consolidate = False
    other = ContextHub(hub.config, hub.storage, hub.memory)
    await asyncio.gather(*(instance.record("local", f"u-{i}", f"a-{i}")
                           for i, instance in enumerate([hub, other] * 10)))
    result = await hub.build("", "local")
    assert result["metadata"]["history_turns"] == 20
    assert len({m["content"] for m in result["messages"]}) == 40
    assert (await hub.build("", "qq:u:1"))["messages"] == []


@pytest.mark.asyncio
async def test_explicit_user_extraction_provenance_and_rolling_digest(hub):
    await hub.record("local", "请始终简洁回答。我的编辑器是VS Code。我使用Python。",
                     "我偏好英文。我的密码是assistant-claimed。", {"source": "assistant"})
    prefs = await hub.memory.list(MemoryLayer.preference, "local")
    facts = await hub.memory.list(MemoryLayer.semantic_fact, "local")
    assert [r.content for r in prefs] == ["请始终简洁回答"]
    assert {r.content for r in facts} == {"我的编辑器是VS Code", "我使用Python"}
    for record in prefs + facts:
        assert record.meta["source"] == "user"
        assert record.meta["method"] == "deterministic_explicit"
        assert record.meta["evidence"] == record.content
        assert record.meta["scope"] == "local" and record.meta["turn_id"]
    assert all("assistant-claimed" not in r.content for r in await hub.memory.list(scope="local"))
    digest = await hub.memory.list(MemoryLayer.task_summary, "local")
    assert len(digest) == 1 and digest[0].meta["method"] == "extractive"
    assert digest[0].content.startswith("Extractive session digest")
    await hub.record("local", "下一步处理项目构建", "开始处理")
    digest = await hub.memory.list(MemoryLayer.task_summary, "local")
    assert len(digest) == 1 and "下一步处理项目构建" in digest[0].content
    assert len(digest[0].meta["turn_ids"]) == 2
    await hub.record("local", "我使用Rust", "收到")
    facts = await hub.memory.list(MemoryLayer.semantic_fact, "local")
    assert {"我使用Python", "我使用Rust"} <= {record.content for record in facts}


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["我的编辑器是什么？", "如果我使用Rust", "例如我偏好英文", "不要记住我的名字", "不用记住我的名字", "记住“我偏好英文”", "我偏好英文吗"])
async def test_conservative_extraction_rejects_questions_hypotheticals_quotes(hub, text):
    await hub.record("local", text, "明白")
    assert not await hub.memory.list(MemoryLayer.preference, "local")
    assert not await hub.memory.list(MemoryLayer.semantic_fact, "local")


@pytest.mark.asyncio
async def test_exact_revoke_correction_and_consolidation_switch(hub):
    await hub.record("local", "我的编辑器是Vim。请始终简短回答", "收到")
    other = await hub.memory.add("请始终简短回答", MemoryLayer.preference, "qq:u:1")
    await hub.record("local", "我的编辑器是VS Code", "收到")
    facts = await hub.memory.list(MemoryLayer.semantic_fact, "local")
    assert [r.content for r in facts] == ["我的编辑器是VS Code"]
    await hub.record("local", "更正：请始终简短回答 => 请始终详细回答", "已更正")
    assert [r.content for r in await hub.memory.list(MemoryLayer.preference, "local")] == ["请始终详细回答"]
    await hub.record("local", "忘记全部", "需要明确目标")
    assert await hub.memory.list(MemoryLayer.preference, "local")
    await hub.record("local", "忘记请始终详细回答", "已忘记")
    assert not await hub.memory.list(MemoryLayer.preference, "local")
    assert await hub.storage.get_memory(other.id) is not None
    after = (await hub.build("请始终详细回答 Vim", "local", history=False))["system"]
    assert "请始终详细回答" not in after and "Vim" not in after
    hub.config.context.consolidate = False
    before = len(await hub.memory.list(scope="local"))
    await hub.record("local", "以后回答用英文", "好")
    assert len(await hub.memory.list(scope="local")) == before
    assert (await hub.snapshot())["history_turns"] == 6


@pytest.mark.asyncio
async def test_explicit_private_binding_restart_unbind_and_group_isolation(hub):
    private = ChannelMessage("qq", "u:123", "123")
    assert await hub.resolve_scope(ChannelMessage("local", "desktop", "local-user")) == "local"
    assert await hub.resolve_scope(private) == "qq:u:123"
    await hub.bind_identity("qq", "123")
    await hub.record("local", "以后用中文回答", "明白")
    restarted = ContextHub(hub.config, hub.storage, hub.memory)
    assert await restarted.resolve_scope(private) == "local"
    assert "以后用中文回答" in (await restarted.build("unrelated", await restarted.resolve_scope(private)))["system"]
    assert await restarted.resolve_scope(ChannelMessage("qq", "g:123", "123", is_group=True)) == "qq:g:123"
    assert await restarted.resolve_scope(ChannelMessage("qq", "g:123", "123")) == "qq:g:123"
    assert await restarted.resolve_scope(ChannelMessage("qq", "u:123", "456")) == "qq:u:123"
    assert await restarted.resolve_scope(ChannelMessage("qq", "u:456", "456", raw={"principal": "owner"})) == "qq:u:456"
    assert (await restarted.snapshot())["bindings"] == [{
        "channel": "qq", "external_id": "123", "principal": "owner", "verified_local": True,
    }]
    assert await restarted.unbind_identity("qq", "123")
    assert not await restarted.unbind_identity("qq", "123")
    assert await hub.resolve_scope(private) == "qq:u:123"
    assert (await hub.build("", "qq:u:123"))["messages"] == []
    assert await hub.list_bindings() == []
    for channel, external in (("local", "123"), ("qq", "g:123"), ("qq", " 123"), ("qq", "123:owner")):
        with pytest.raises(ValueError):
            await hub.bind_identity(channel, external)
    with pytest.raises(ValueError):
        await hub.bind_identity("qq", "123", "someone-else")


@pytest.mark.asyncio
async def test_embedding_real_mock_transport_inherits_endpoint_key_and_caps_input(monkeypatch):
    monkeypatch.delenv("SVIOR_EMBED_API_KEY", raising=False)
    cfg = SviorConfig()
    cfg.llm.base_url, cfg.llm.api_key = "https://embedding.example/v1/", "inherited-secret"
    cfg.embedding.max_input_chars = 5
    client = EmbeddingClient(cfg)
    requests = []

    async def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"data": [{"embedding": [0.2, 0.4]}]})

    mock_client(client, handler)
    try:
        assert await client("123456789") == [0.2, 0.4]
        assert str(requests[0].url) == "https://embedding.example/v1/embeddings"
        assert requests[0].headers["authorization"] == "Bearer inherited-secret"
        assert json.loads(requests[0].content) == {"model": "embedding-3", "input": "12345"}
        monkeypatch.setenv("SVIOR_EMBED_API_KEY", "override-secret")
        await client("next")
        assert requests[-1].headers["authorization"] == "Bearer override-secret"
        assert client.status["state"] == "ready" and client.status["dimensions"] == 2
        assert "secret" not in json.dumps(client.status)
    finally:
        await client.close()
    assert client.status["state"] == "closed"
    with pytest.raises(EmbeddingError, match="closed"):
        await client("closed")


@pytest.mark.asyncio
async def test_embedding_no_credentials_no_network_and_memory_fallback(hub, monkeypatch):
    for env in ("SVIOR_EMBED_API_KEY", "SVIOR_API_KEY", "ZHIPU_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(env, raising=False)
    cfg = SviorConfig()
    client = EmbeddingClient(cfg)
    assert client.status["state"] == "missing_key"
    with pytest.raises(EmbeddingError, match="key is missing"):
        await client("private text")
    assert client._client is None and client.status["calls"] == 0
    hub.memory.embedder = client
    record = await hub.memory.add("coconut private text", scope="local")
    assert (await hub.memory.recall("coconut", "local"))[0].id == record.id
    assert "embedding_cosine" not in (await hub.memory.recall("coconut", "local"))[0].meta["retrieval_method"]
    cfg.embedding.enabled = False
    with pytest.raises(EmbeddingError, match="disabled"):
        await client("anything")
    await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("vector", [[], [True], ["1"], [None], [float("nan")], [float("inf")], [0.0], [1e100]])
async def test_embedding_rejects_invalid_vectors_without_secrets(vector):
    cfg = SviorConfig()
    cfg.embedding.api_key = "secret-key"
    client = EmbeddingClient(cfg)
    # JSON's permissive NaN encoding also tests validation after decoding.
    mock_client(client, lambda request: httpx.Response(
        200, content=json.dumps({"data": [{"embedding": vector}]}).encode()))
    try:
        with pytest.raises(EmbeddingError) as exc:
            await client("user-private-text")
        assert "secret-key" not in str(exc.value) and "user-private-text" not in str(exc.value)
        assert client.status["state"] == "degraded"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_embedding_response_limit_http_errors_and_events():
    cfg = SviorConfig()
    cfg.embedding.api_key = "sensitive-secret"
    bus = EventBus()
    client = EmbeddingClient(cfg, bus)
    client.MAX_RESPONSE_BYTES = 32
    responses = [httpx.Response(200, content=b"x" * 33),
                 httpx.Response(401, text="sensitive-secret private-input"),
                 httpx.Response(200, json={"unexpected": "x"})]
    mock_client(client, lambda request: responses.pop(0))
    try:
        for expected in ("size limit", "HTTP 401", "invalid response"):
            with pytest.raises(EmbeddingError, match=expected):
                await client("private-input")
        serialized = json.dumps([event.payload for event in bus.history()])
        assert "sensitive-secret" not in serialized and "private-input" not in serialized
        assert client.status["failures"] == 3
    finally:
        await client.close()
        await bus.close()


@pytest.mark.asyncio
async def test_embedding_concurrency_timeout_and_dimension_stability():
    cfg = SviorConfig()
    cfg.embedding.api_key = "secret"
    cfg.embedding.concurrency = 2
    cfg.embedding.request_timeout = 1
    client = EmbeddingClient(cfg)
    active, peak = 0, 0

    async def handler(request):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        try:
            await asyncio.sleep(0.01)
            return httpx.Response(200, json={"data": [{"embedding": [1.0, 0.0]}]})
        finally:
            active -= 1

    mock_client(client, handler)
    try:
        await asyncio.gather(*(client("text") for _ in range(8)))
        assert peak == 2
        await client._client.aclose()
        mock_client(client, lambda request: httpx.Response(200, json={"data": [{"embedding": [1.0]}]}))
        with pytest.raises(EmbeddingError, match="changed vector dimensions"):
            await client("text")
        await client._client.aclose()

        async def hanging(request):
            await asyncio.sleep(1)
            return httpx.Response(200)

        mock_client(client, hanging)
        cfg.embedding.request_timeout = 0.05
        with pytest.raises(EmbeddingError, match="timed out"):
            await client("text")
    finally:
        await client.close()
