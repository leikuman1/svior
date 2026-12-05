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
async def test_recall_never_mutates_system_and_respects_scopes(hub):
    await hub.memory.add("coconut LOCAL secret", scope="local")
    await hub.memory.add("coconut SHARED fact", scope="shared:kb")
    await hub.memory.add("coconut PRIVATE fact", scope="qq:u:2")
    await hub.memory.add("coconut own fact", scope="qq:u:1")
    hub.config.governance.rules[0].knowledge_scopes = ["local", "qq:u:2"]
    # Default mode: auto_recall is off; system prefix is strictly static across queries.
    first = await hub.build("coconut", "qq:u:1")
    second = await hub.build("completely different query", "qq:u:1")
    assert first["system"] == second["system"]
    assert first["recall"] == ""
    assert first["metadata"]["cache_stable_system"] is True
    # Opt-in auto_recall returns recalled text separately (never in system) and obeys rule scopes.
    hub.config.context.auto_recall = True
    opt_in = await hub.build("coconut", "qq:u:1")
    assert "own fact" in opt_in["recall"]
    assert "own fact" not in opt_in["system"]
    assert all(word not in opt_in["recall"] for word in ("LOCAL", "SHARED", "PRIVATE"))
    rule = PolicyRule(knowledge_scopes=["shared:kb", "shared:kb"])
    scoped = await hub.build("coconut", "qq:u:1", rule)
    assert "SHARED fact" in scoped["recall"] and "LOCAL" not in scoped["recall"]
    assert scoped["metadata"]["knowledge_scopes"] == ["qq:u:1", "shared:kb"]
    disabled = await hub.build("coconut", "local", PolicyRule(memory_layers=[]))
    assert not disabled["metadata"]["sources"] and disabled["recall"] == ""


@pytest.mark.asyncio
async def test_exact_context_budgets_and_complete_pairs(hub):
    cfg = hub.config.context
    cfg.recent_turns, cfg.history_chars = 2, 80
    cfg.resident_chars, cfg.recall_chars = 21, 37
    cfg.auto_recall = True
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
    entries, _ = await hub.storage.load_active_context_entries("local")
    assert entries == []


@pytest.mark.asyncio
async def test_concurrent_history_updates_across_hubs(hub):
    hub.config.context.recent_turns = 30
    other = ContextHub(hub.config, hub.storage, hub.memory)
    await asyncio.gather(*(instance.record("local", f"u-{i}", f"a-{i}")
                           for i, instance in enumerate([hub, other] * 10)))
    result = await hub.build("", "local")
    assert result["metadata"]["history_turns"] == 20
    assert len({m["content"] for m in result["messages"]}) == 40
    assert (await hub.build("", "qq:u:1"))["messages"] == []


@pytest.mark.asyncio
async def test_record_persists_history_only_without_regex_memory_mutations(hub):
    await hub.record("local", "请始终简洁回答。我的编辑器是VS Code。我使用Python。", "明白")
    assert await hub.memory.list(MemoryLayer.preference, "local") == []
    assert await hub.memory.list(MemoryLayer.semantic_fact, "local") == []
    assert await hub.memory.list(MemoryLayer.task_summary, "local") == []
    built = await hub.build("next", "local")
    assert len(built["messages"]) == 2
    assert built["messages"][0]["content"].startswith("请始终简洁回答")


@pytest.mark.asyncio
async def test_explicit_private_binding_restart_unbind_and_group_isolation(hub):
    private = ChannelMessage("feishu", "oc_p2p_123", "ou_owner123")
    assert await hub.resolve_scope(ChannelMessage("local", "desktop", "local-user")) == "local"
    assert await hub.resolve_scope(private) == "feishu:u:ou_owner123"
    await hub.bind_identity("feishu", "ou_owner123")
    await hub.memory.add("以后用中文回答", MemoryLayer.preference, "local")
    restarted = ContextHub(hub.config, hub.storage, hub.memory)
    assert await restarted.resolve_scope(private) == "local"
    assert "以后用中文回答" in (await restarted.build("unrelated", await restarted.resolve_scope(private)))["system"]
    assert await restarted.resolve_scope(ChannelMessage("feishu", "oc_grp_123", "ou_owner123", is_group=True)) == "feishu:g:oc_grp_123"
    assert await restarted.resolve_scope(ChannelMessage("feishu", "oc_p2p_456", "ou_other456")) == "feishu:u:ou_other456"
    assert await restarted.resolve_scope(ChannelMessage("feishu", "oc_p2p_456", "ou_other456", raw={"principal": "owner"})) == "feishu:u:ou_other456"
    assert (await restarted.snapshot())["bindings"] == [{
        "channel": "feishu", "external_id": "ou_owner123", "principal": "owner", "verified_local": True,
    }]
    assert await restarted.unbind_identity("feishu", "ou_owner123")
    assert not await restarted.unbind_identity("feishu", "ou_owner123")
    assert await hub.resolve_scope(private) == "feishu:u:ou_owner123"
    assert (await hub.build("", "feishu:u:ou_owner123"))["messages"] == []
    assert await hub.list_bindings() == []
    for channel, external in (("local", "123"), ("qq", "123"), ("feishu", " 123"), ("feishu", "ou_owner123:owner")):
        with pytest.raises(ValueError):
            await hub.bind_identity(channel, external)
    with pytest.raises(ValueError):
        await hub.bind_identity("feishu", "ou_owner123", "someone-else")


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
