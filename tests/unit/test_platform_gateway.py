"""Security and functional tests for the standalone decoupled Security Platform (`gateway_stack/`)."""

from __future__ import annotations

import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from gateway_stack.control.client import PlatformClient
from gateway_stack.control.server import (
    ControlPlaneServer,
    DataPlaneProxyServer,
    PlatformState,
    validate_upstream_url,
)

ADMIN_TOKEN = "platform-admin-test-token-0123456789"


class _FakeClock:
    def __init__(self, start: float = 1_800_000_000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _DummyAppHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        return

    def do_GET(self):
        payload = json.dumps(
            {
                "path": self.path,
                "user": self.headers.get("X-Platform-User"),
                "plex_user": self.headers.get("X-Plex-Verified-User"),
                "spoofed_auth": self.headers.get("X-Auth-Request-Email"),
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def _req(port: int, method: str, path: str, headers=None, body: bytes = b""):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request(method, path, body=body if body else None, headers=headers or {})
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp.status, data


@pytest.fixture
def gateway_env(tmp_path: Path):
    clock = _FakeClock()
    state_file = tmp_path / "routes.json"
    audit_file = tmp_path / "audit.jsonl"
    kill_switch = tmp_path / "KILL_SWITCH"

    dummy_app = ThreadingHTTPServer(("127.0.0.1", 0), _DummyAppHandler)
    dummy_port = dummy_app.server_address[1]

    state = PlatformState(
        admin_token=ADMIN_TOKEN,
        public_base_url="https://plex-ingress.tail.ts.net",
        state_file=state_file,
        audit_file=audit_file,
        kill_switch_file=kill_switch,
        clock=clock,
    )
    ctrl = ControlPlaneServer(("127.0.0.1", 0), state)
    proxy = DataPlaneProxyServer(("127.0.0.1", 0), state)
    ctrl_port = ctrl.server_address[1]
    proxy_port = proxy.server_address[1]

    for srv in (dummy_app, ctrl, proxy):
        threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        ).start()

    try:
        yield {
            "clock": clock,
            "state": state,
            "state_file": state_file,
            "audit_file": audit_file,
            "kill_switch": kill_switch,
            "ctrl_port": ctrl_port,
            "proxy_port": proxy_port,
            "dummy_port": dummy_port,
        }
    finally:
        for srv in (proxy, ctrl, dummy_app):
            srv.shutdown()
            srv.server_close()


def test_ssrf_upstream_validation_blocks_host_metadata_and_platform_internals():
    assert validate_upstream_url("http://plex-app:8081") == ("plex-app", 8081)
    assert validate_upstream_url("http://finance_ui:3000") == ("finance_ui", 3000)

    forbidden = [
        "http://127.0.0.1:8080",
        "http://localhost:8080",
        "http://169.254.169.254:80",
        "http://host.docker.internal:8443",
        "http://platform-control:8091",
        "http://platform-caddy:8444",
        "http://platform-tailscale:8080",
        "https://plex-app:8081",
        "http://plex-app:22",
        "http://user:pass@plex-app:8081",
        "http://plex-app:8081/secret",
    ]
    for bad in forbidden:
        with pytest.raises(ValueError):
            validate_upstream_url(bad)


def test_control_api_auth_ssrf_and_lifecycle(gateway_env):
    ctrl_port = gateway_env["ctrl_port"]
    proxy_port = gateway_env["proxy_port"]
    dummy_port = gateway_env["dummy_port"]
    clock: _FakeClock = gateway_env["clock"]
    kill_switch: Path = gateway_env["kill_switch"]

    # Unauthenticated control API denied (401)
    status, _ = _req(ctrl_port, "GET", "/v1/apps")
    assert status == 401

    client = PlatformClient(f"http://127.0.0.1:{ctrl_port}", ADMIN_TOKEN)
    assert client.health()["status"] == "ok"

    # SSRF attempt via API rejected (400)
    with pytest.raises(RuntimeError, match="HTTP 400"):
        client.register_app("evil", "http://169.254.169.254:80", ["owner@example.com"])
    with pytest.raises(RuntimeError, match="HTTP 400"):
        client.register_app(
            "evil2", "http://platform-control:8091", ["owner@example.com"]
        )

    # Register valid container service, then point host to loopback for unit proxy check
    reg = client.register_app(
        "demo",
        f"http://demo-app:{dummy_port}",
        ["owner@example.com"],
        ttl_seconds=60,
        is_default=True,
    )
    assert reg["app_id"] == "demo"
    assert reg["url"] == "https://plex-ingress.tail.ts.net/"
    assert len(client.list_apps()) == 1

    # Point internal upstream_host to 127.0.0.1 in-process to exercise live HTTP proxy path
    gateway_env["state"]._apps["demo"].upstream_host = "127.0.0.1"

    # Unauthorized / missing identity rejected (403)
    status, _ = _req(proxy_port, "GET", "/hello")
    assert status == 403
    status, _ = _req(
        proxy_port, "GET", "/hello", headers={"X-Platform-User": "outsider@example.com"}
    )
    assert status == 403

    # Authorized owner succeeds via both `/` (default) and `/apps/demo/` (prefix stripped), spoofed header stripped
    status, data = _req(
        proxy_port,
        "GET",
        "/apps/demo/ping?a=1",
        headers={
            "X-Platform-User": "OWNER@example.com",
            "X-Auth-Request-Email": "spoofed@evil.com",
        },
    )
    assert status == 200
    body = json.loads(data)
    assert body["path"] == "/ping?a=1"
    assert body["user"] == "owner@example.com"
    assert body["plex_user"] == "owner@example.com"
    assert body["spoofed_auth"] is None

    # Kill switch freezes data plane (503) while keeping Control Plane health & audit readable
    kill_switch.write_text("off", encoding="utf-8")
    status, _ = _req(
        proxy_port, "GET", "/ping", headers={"X-Platform-User": "owner@example.com"}
    )
    assert status == 503
    assert client.health()["kill_switch"] is True
    assert len(client.audit()) > 0
    kill_switch.unlink()

    # Lease expiry blocks traffic independently (403)
    clock.advance(61)
    status, data = _req(
        proxy_port, "GET", "/ping", headers={"X-Platform-User": "owner@example.com"}
    )
    assert status == 403
    assert json.loads(data)["error"]["code"] == "lease_expired"

    # Re-register fresh lease, then immediately revoke -> 404
    client.register_app(
        "demo", f"http://demo-app:{dummy_port}", ["owner@example.com"], ttl_seconds=60
    )
    client.revoke_app("demo")
    assert client.list_apps() == []
    status, _ = _req(
        proxy_port,
        "GET",
        "/apps/demo/ping",
        headers={"X-Platform-User": "owner@example.com"},
    )
    assert status == 404

    # Persisted routes survive restart
    client.register_app(
        "plex",
        "http://plex-app:8081",
        ["owner@example.com"],
        ttl_seconds=3600,
        is_default=True,
    )
    reloaded = PlatformState(
        admin_token=ADMIN_TOKEN, state_file=gateway_env["state_file"], clock=clock
    )
    assert [a["app_id"] for a in reloaded.list_apps()] == ["plex"]
