"""Phase 26 regression suite: Feishu long-connection bot, interactive Card 2.0
approvals, inbound debounce coalescing, Feishu scope/governance isolation,
and secret redaction."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from svior.app import SviorApp
from svior.bus import EventBus
from svior.channels.feishu import FeishuChannel, build_approval_card, build_markdown_card
from svior.config import FeishuConfig, GovernanceConfig, SviorConfig
from svior.context import ContextHub
from svior.governance import Governance
from svior.memory import MemoryStore
from svior.storage import Storage
from svior.types import ApprovalRequest, ChannelMessage, Event, EventKind
from svior.web import create_server


def _im_payload(
    *,
    open_id: str = "ou_admin_001",
    chat_id: str = "oc_chat_001",
    chat_type: str = "p2p",
    message_id: str = "om_msg_001",
    message_type: str = "text",
    content: dict | str | None = None,
    mentions: list[dict] | None = None,
    sender_type: str = "user",
) -> dict:
    if content is None:
        content = {"text": "你好 Svior"}
    raw_content = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    return {
        "event": {
            "sender": {
                "sender_type": sender_type,
                "sender_id": {"open_id": open_id},
            },
            "message": {
                "message_id": message_id,
                "chat_id": chat_id,
                "chat_type": chat_type,
                "message_type": message_type,
                "content": raw_content,
                "mentions": mentions or [],
            },
        }
    }


def _card_action_payload(*, open_id: str, action: str, approval_id: str) -> dict:
    return {
        "event": {
            "operator": {"open_id": open_id},
            "action": {"value": {"action": action, "approval_id": approval_id}},
        }
    }


@pytest.mark.asyncio
async def test_feishu_inbound_parsing_allowlist_and_dedupe(tmp_path):
    storage = Storage(tmp_path / "feishu_in.db")
    await storage.init()
    bus = EventBus()
    received: list[ChannelMessage] = []

    async def on_msg(msg: ChannelMessage):
        received.append(msg)

    cfg = FeishuConfig(
        enabled=True,
        app_id="cli_test_app",
        app_secret="test-p26-feishu-secret",
        admin_users=["ou_admin_001"],
        allowed_groups=["oc_group_ok"],
    )
    channel = FeishuChannel(cfg, bus, storage, on_msg)
    try:
        # 1. Unlisted p2p user is rejected, but last_seen_open_id is captured for one-click adoption.
        dispatched = await channel.handle_im_payload(
            _im_payload(open_id="ou_stranger_99", chat_id="oc_p2p_99", message_id="om_1")
        )
        assert dispatched is False
        assert channel.last_seen_open_id == "ou_stranger_99"
        assert received == []

        # 2. Admin p2p text message dispatches and caches user chat_id.
        dispatched = await channel.handle_im_payload(
            _im_payload(
                open_id="ou_admin_001",
                chat_id="oc_admin_p2p",
                message_id="om_2",
                content={"text": "@_user_1 帮我看下日志"},
            )
        )
        assert dispatched is True
        assert len(received) == 1
        assert received[0].text == "帮我看下日志"
        assert received[0].channel == "feishu"
        assert received[0].is_group is False
        assert channel.target_for_admin("ou_admin_001") == ("oc_admin_p2p", "chat_id")

        # 3. Duplicate message_id is ignored by ChannelPersistence.
        await channel.handle_im_payload(
            _im_payload(open_id="ou_admin_001", chat_id="oc_admin_p2p", message_id="om_2")
        )
        assert len(received) == 1

        # 4. Rich text (post) payload extracts title + paragraphs cleanly.
        post_content = {
            "title": "部署巡检",
            "content": [[{"tag": "text", "text": "检查 Debian 服务状态"}]],
        }
        assert await channel.handle_im_payload(
            _im_payload(
                open_id="ou_admin_001",
                chat_id="oc_admin_p2p",
                message_id="om_3",
                message_type="post",
                content=post_content,
            )
        )
        assert received[-1].text == "部署巡检\n检查 Debian 服务状态"

        # 5. Group chat requires allowed_groups AND (@ mention or /svior prefix).
        assert not await channel.handle_im_payload(
            _im_payload(chat_id="oc_group_denied", chat_type="group", message_id="om_4", mentions=[{"key": "@_user_1"}])
        )
        assert not await channel.handle_im_payload(
            _im_payload(chat_id="oc_group_ok", chat_type="group", message_id="om_5", mentions=[])
        )
        assert await channel.handle_im_payload(
            _im_payload(
                open_id="ou_member_01",
                chat_id="oc_group_ok",
                chat_type="group",
                message_id="om_6",
                content={"text": "@_user_1 总结一下今天进度"},
                mentions=[{"key": "@_user_1"}],
            )
        )
        assert received[-1].is_group is True
        assert received[-1].text == "总结一下今天进度"

        # 6. Bot messages are ignored to prevent self-reply loops.
        assert not await channel.handle_im_payload(
            _im_payload(sender_type="app", message_id="om_7")
        )
    finally:
        await channel.stop()
        await bus.close()
        await storage.close()


@pytest.mark.asyncio
async def test_feishu_approval_card_callback_enforces_admin_and_resolves(tmp_path):
    storage = Storage(tmp_path / "feishu_card.db")
    await storage.init()
    bus = EventBus()
    decisions: list[tuple[str, bool]] = []

    async def on_approval(approval_id: str, allow: bool) -> bool:
        decisions.append((approval_id, allow))
        return approval_id == "appr_valid"

    cfg = FeishuConfig(enabled=True, app_id="cli_x", app_secret="test-p26-secret", admin_users=["ou_owner"])
    channel = FeishuChannel(cfg, bus, storage, lambda _m: asyncio.sleep(0), on_approval=on_approval)
    channel._approval_meta["appr_valid"] = ("运行 bash 命令", '{"command": "ls"}')
    try:
        # Non-admin click is rejected without calling on_approval.
        denied_resp = await channel.handle_card_action_payload(
            _card_action_payload(open_id="ou_other", action="approve", approval_id="appr_valid")
        )
        assert denied_resp["toast"]["type"] == "error"
        assert decisions == []

        # Admin approve invokes callback and replaces interactive buttons with resolved state.
        ok_resp = await channel.handle_card_action_payload(
            _card_action_payload(open_id="ou_owner", action="approve", approval_id="appr_valid")
        )
        assert decisions == [("appr_valid", True)]
        assert ok_resp["toast"]["type"] == "success"
        card_elements = ok_resp["card"]["data"]["body"]["elements"]
        assert all(el.get("tag") != "column_set" for el in card_elements)
        assert "已批准执行" in ok_resp["card"]["data"]["header"]["title"]["content"]

        # Expired / already handled approval returns warning toast.
        exp_resp = await channel.handle_card_action_payload(
            _card_action_payload(open_id="ou_owner", action="deny", approval_id="appr_expired")
        )
        assert exp_resp["toast"]["type"] == "warning"
    finally:
        await channel.stop()
        await bus.close()
        await storage.close()


@pytest.mark.asyncio
async def test_feishu_token_caching_and_card_delivery(tmp_path):
    storage = Storage(tmp_path / "feishu_send.db")
    await storage.init()
    bus = EventBus()
    calls: list[tuple[str, str, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        calls.append((req.url.path, str(req.url.params), body))
        if req.url.path.endswith("/auth/v3/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-cached-token-01", "expire": 7200})
        if req.url.path.endswith("/im/v1/messages"):
            assert req.headers.get("Authorization") == "Bearer t-cached-token-01"
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_sent_1"}})
        raise AssertionError(f"Unexpected URL: {req.url}")

    cfg = FeishuConfig(enabled=True, app_id="cli_send", app_secret="test-p26-send-secret")
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    channel = FeishuChannel(cfg, bus, storage, lambda _m: asyncio.sleep(0), http_client=http_client)
    try:
        receipt = await channel.send("oc_target_1", "## 汇总\n- 一切正常", title="巡检报告")
        assert receipt.ok is True
        appr = ApprovalRequest(id="appr_99", session_id="feishu:u:ou_owner", summary="执行 pytest", detail='{"cmd":"pytest"}')
        sent_card = await channel.send_approval_card("ou_owner", appr, receive_id_type="open_id")
        assert sent_card is True

        # Token endpoint called exactly once despite two outbound API calls.
        token_calls = [c for c in calls if c[0].endswith("/tenant_access_token/internal")]
        msg_calls = [c for c in calls if c[0].endswith("/im/v1/messages")]
        assert len(token_calls) == 1
        assert len(msg_calls) == 2
        assert msg_calls[0][2]["msg_type"] == "interactive"
        first_card = json.loads(msg_calls[0][2]["content"])
        assert first_card["schema"] == "2.0"
        assert first_card["header"]["title"]["content"] == "巡检报告"
        assert "receive_id_type=open_id" in msg_calls[1][1]
        appr_card = json.loads(msg_calls[1][2]["content"])
        assert appr_card == build_approval_card("appr_99", "执行 pytest", '{"cmd":"pytest"}')
        assert build_markdown_card("hi")["schema"] == "2.0"
    finally:
        await http_client.aclose()
        await channel.stop()
        await bus.close()
        await storage.close()


@pytest.mark.asyncio
async def test_feishu_governance_and_context_scope_isolation(tmp_path):
    storage = Storage(tmp_path / "feishu_scope.db")
    await storage.init()
    bus = EventBus()
    cfg = SviorConfig(data_dir=str(tmp_path))
    cfg.feishu.admin_users = ["ou_owner_001"]
    memory = MemoryStore(storage, bus)
    context = ContextHub(cfg, storage, memory, bus)
    gov = Governance(GovernanceConfig(), bus, feishu_admins=cfg.feishu.admin_users)
    try:
        admin_p2p = ChannelMessage(channel="feishu", chat_id="oc_1", sender_id="ou_owner_001", text="hi")
        guest_p2p = ChannelMessage(channel="feishu", chat_id="oc_2", sender_id="ou_guest_002", text="hi")
        admin_grp = ChannelMessage(channel="feishu", chat_id="oc_grp", sender_id="ou_owner_001", text="hi", is_group=True)

        assert gov.session_id_for(admin_p2p) == "feishu:u:ou_owner_001"
        assert gov.session_id_for(admin_grp) == "feishu:g:oc_grp"

        # Admin p2p gets owner rule + "local" personal memory scope.
        admin_rule = gov.rule_for(admin_p2p.chat_id, admin_p2p.sender_id, gov.session_id_for(admin_p2p))
        assert "bash" in admin_rule.allowed_tools and admin_rule.allow_task_spawn is True
        assert await context.resolve_scope(admin_p2p) == "local"

        # Non-admin p2p is read-only and isolated until explicitly bound.
        guest_rule = gov.rule_for(guest_p2p.chat_id, guest_p2p.sender_id, gov.session_id_for(guest_p2p))
        assert guest_rule.allowed_tools == ["read", "glob", "grep"]
        assert guest_rule.allow_task_spawn is False
        assert await context.resolve_scope(guest_p2p) == "feishu:u:ou_guest_002"

        await context.bind_identity("feishu", "ou_guest_002")
        assert await context.resolve_scope(guest_p2p) == "local"

        # Group chat stays read-only & isolated even for an admin sender.
        grp_rule = gov.rule_for(admin_grp.chat_id, admin_grp.sender_id, gov.session_id_for(admin_grp))
        assert grp_rule.allowed_tools == ["read", "glob", "grep"]
        assert await context.resolve_scope(admin_grp) == "feishu:g:oc_grp"
    finally:
        await bus.close()
        await storage.close()


@pytest.mark.asyncio
async def test_svior_app_feishu_debounce_proactive_approval_and_redaction(tmp_path):
    cfg_path = tmp_path / "svior.json"
    cfg = SviorConfig(data_dir=str(tmp_path))
    cfg.llm.api_key = "test-p26-llm-secret"
    cfg.feishu.enabled = False
    cfg.feishu.app_id = "cli_app_p26"
    cfg.feishu.app_secret = "test-p26-super-secret-value"
    cfg.feishu.admin_users = ["ou_owner_99"]
    cfg.feishu.debounce_seconds = 0.08
    cfg.save(cfg_path)

    app = SviorApp(str(cfg_path))
    await app.start()
    try:
        # 1. Verify /api/config never leaks feishu.app_secret and exposes app_secret_configured.
        web = create_server(app)
        with TestClient(web) as client:
            res = client.get("/api/config")
            assert res.status_code == 200
            assert "test-p26-super-secret-value" not in res.text
            data = res.json()
            assert "app_secret" not in data["feishu"]
            assert data["feishu"]["app_secret_configured"] is True

            snap = client.get("/api/snapshot")
            assert snap.status_code == 200
            assert "test-p26-super-secret-value" not in snap.text
            assert snap.json()["feishu_status"]["state"] == "disabled"

        # 2. Rapid-fire Feishu messages coalesce into a single engine.run call.
        engine_inputs: list[str] = []
        sent_feishu: list[tuple[str, str]] = []

        async def fake_run(**kwargs):
            engine_inputs.append(kwargs["text"])
            return {"ok": True, "output": "收到合并消息"}

        async def fake_send(chat_id: str, text: str, **kwargs):
            sent_feishu.append((chat_id, text))
            from svior.types import DeliveryReceipt
            return DeliveryReceipt(channel="feishu", chat_id=chat_id, ok=True)

        app.engine.run = fake_run  # type: ignore[method-assign]
        app.feishu.send = fake_send  # type: ignore[method-assign]

        await app._on_message(ChannelMessage(channel="feishu", chat_id="oc_1", sender_id="ou_owner_99", text="第一句"))
        await asyncio.sleep(0.02)
        await app._on_message(ChannelMessage(channel="feishu", chat_id="oc_1", sender_id="ou_owner_99", text="补充第二句"))
        await asyncio.sleep(0.18)

        assert engine_inputs == ["第一句\n补充第二句"]
        assert sent_feishu == [("oc_1", "收到合并消息")]

        # 3. /approve bypasses debounce immediately.
        resolved_calls: list[tuple[str, bool]] = []

        async def fake_resolve(req_id: str, allow: bool, **_kw):
            resolved_calls.append((req_id, allow))
            return True

        app.resolve_approval = fake_resolve  # type: ignore[method-assign]
        await app._on_message(ChannelMessage(channel="feishu", chat_id="oc_1", sender_id="ou_owner_99", text="/approve appr_fast"))
        await asyncio.sleep(0.03)
        assert resolved_calls == [("appr_fast", True)]

        # 4. Proactive approval push sends interactive card to Feishu when enabled.
        pushed_cards: list[tuple[str, str, str]] = []

        async def fake_push_card(target_id: str, approval: ApprovalRequest, *, receive_id_type: str = "chat_id"):
            pushed_cards.append((target_id, receive_id_type, approval.id))
            return True

        app.config.feishu.enabled = True
        app.feishu.send_approval_card = fake_push_card  # type: ignore[method-assign]
        pending_req = ApprovalRequest(id="appr_push_1", session_id="feishu:u:ou_owner_99", summary="运行 bash")
        app.engine.approvals._pending[pending_req.id] = (pending_req, asyncio.get_running_loop().create_future())
        await app._approval_event(Event(EventKind.approval_requested, {"id": "appr_push_1"}, session_id="feishu:u:ou_owner_99"))
        assert pushed_cards == [("ou_owner_99", "open_id", "appr_push_1")]
    finally:
        await app.stop()
