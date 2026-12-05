"""Phase 33 tests: Tailscale Serve loopback identity header authorization for
zero-token WSS edge nodes, plus anti-spoofing enforcement for non-loopback peers.
"""
from __future__ import annotations

from types import SimpleNamespace

from svior.bus import EventBus
from svior.config import NodesConfig
from svior.nodes import NodeRegistry


class _FakeWs:
    def __init__(self, host: str, headers: dict[str, str]):
        self.client = SimpleNamespace(host=host, port=54321)
        self.headers = {k.lower(): v for k, v in headers.items()}


def test_tailscale_serve_loopback_identity_authorizes_without_token():
    cfg = NodesConfig(enabled=True, token="", trust_tailscale_serve=True)
    reg = NodeRegistry(cfg, EventBus(), None)

    ws_ts = _FakeWs("127.0.0.1", {"Tailscale-User-Login": "owner@example.com"})
    assert reg.verify_websocket(ws_ts) is True

    ws_ts_v6 = _FakeWs("::1", {"Tailscale-User-Login": "owner@example.com"})
    assert reg.verify_websocket(ws_ts_v6) is True

    # Uvicorn proxy_headers rewrites client.host to the Tailscale CGNAT peer IP.
    ws_ts_cgnat = _FakeWs("100.94.12.97", {"Tailscale-User-Login": "owner@example.com"})
    assert reg.verify_websocket(ws_ts_cgnat) is True

    # Loopback without Tailscale-User-Login and without Bearer token is rejected.
    ws_anon = _FakeWs("127.0.0.1", {})
    assert reg.verify_websocket(ws_anon) is False


def test_tailscale_serve_header_rejected_from_non_loopback_and_when_disabled():
    cfg = NodesConfig(enabled=True, token="secret-tok", trust_tailscale_serve=True)
    reg = NodeRegistry(cfg, EventBus(), None)

    # Anti-spoofing: non-loopback peer sending Tailscale-User-Login MUST be rejected.
    ws_spoof = _FakeWs("203.0.113.10", {"Tailscale-User-Login": "owner@example.com"})
    assert reg.verify_websocket(ws_spoof) is False

    # Bearer token still works regardless of source IP.
    ws_bearer = _FakeWs("203.0.113.10", {"Authorization": "Bearer secret-tok"})
    assert reg.verify_websocket(ws_bearer) is True

    # Disabled trust_tailscale_serve rejects header-only auth even from loopback.
    cfg_off = NodesConfig(enabled=True, token="secret-tok", trust_tailscale_serve=False)
    reg_off = NodeRegistry(cfg_off, EventBus(), None)
    ws_loop = _FakeWs("127.0.0.1", {"Tailscale-User-Login": "owner@example.com"})
    assert reg_off.verify_websocket(ws_loop) is False
