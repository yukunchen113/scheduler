"""Security and functional tests for the standalone decoupled Security Platform (`gateway_stack/`)."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import socket
import threading
import time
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
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002
        return

    def do_GET(self):
        # 1. WebSocket 101 Switching Protocols full-duplex echo
        if (
            self.path.startswith("/ws")
            and "websocket" in (self.headers.get("Upgrade") or "").lower()
        ):
            self.connection.sendall(
                b"HTTP/1.1 101 Switching Protocols\r\n"
                b"Upgrade: websocket\r\n"
                b"Connection: Upgrade\r\n"
                b"Sec-WebSocket-Accept: dummy-accept\r\n"
                b"X-Echo-User: "
                + (self.headers.get("X-Platform-User") or "").encode("ascii")
                + b"\r\n\r\n"
            )
            self.close_connection = True
            self.connection.settimeout(2.0)
            try:
                while True:
                    data = self.connection.recv(4096)
                    if not data:
                        break
                    self.connection.sendall(b"ECHO:" + data)
            except OSError:
                pass
            return

        # 2. Server-Sent Events (SSE) continuous stream
        if self.path.startswith("/sse"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                for idx in range(50):
                    self.wfile.write(f"data: tick-{idx}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    time.sleep(0.08)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return

        # 3. Standard JSON request/response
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

    def do_POST(self):
        # Arbitrary binary blob echo (both Content-Length and Transfer-Encoding: chunked)
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks = []
            while True:
                line = self.rfile.readline(64)
                if not line:
                    break
                size = int(line.split(b";", 1)[0].strip(), 16)
                if size == 0:
                    self.rfile.readline(64)
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
            body = b"".join(chunks)
        else:
            cl = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(cl) if cl > 0 else b""

        self.send_response(200)
        self.send_header(
            "Content-Type",
            self.headers.get("Content-Type") or "application/octet-stream",
        )
        self.send_header("X-Blob-Sha256", hashlib.sha256(body).hexdigest())
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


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
    dummy_app.daemon_threads = True
    dummy_port = dummy_app.server_address[1]

    state = PlatformState(
        admin_token=ADMIN_TOKEN,
        public_base_url="https://plex-ingress.tail.ts.net",
        admin_base_url="https://plex-ingress.tail.ts.net:8444",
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


def test_arbitrary_binary_blob_streaming_content_length_and_chunked(gateway_env):
    ctrl_port = gateway_env["ctrl_port"]
    proxy_port = gateway_env["proxy_port"]
    dummy_port = gateway_env["dummy_port"]

    client = PlatformClient(f"http://127.0.0.1:{ctrl_port}", ADMIN_TOKEN)
    client.register_app(
        "blobapp",
        f"http://blob-svc:{dummy_port}",
        ["owner@example.com"],
        ttl_seconds=300,
    )
    gateway_env["state"]._apps["blobapp"].upstream_host = "127.0.0.1"

    # 1. Fixed Content-Length arbitrary binary blob (512 KB including null bytes & 0xFF)
    payload = b"\x00\xff\xfe\x00" + os.urandom(512 * 1024)
    conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=10)
    conn.request(
        "POST",
        "/apps/blobapp/upload",
        body=payload,
        headers={
            "X-Platform-User": "owner@example.com",
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(payload)),
        },
    )
    resp = conn.getresponse()
    echoed = resp.read()
    sha_hdr = resp.getheader("X-Blob-Sha256")
    conn.close()

    assert resp.status == 200
    assert echoed == payload
    assert sha_hdr == hashlib.sha256(payload).hexdigest()

    # 2. Chunked Transfer-Encoding binary blob upload
    c1 = b"\x00chunk-one\xff" * 1000
    c2 = b"\xde\xad\xbe\xef" * 2048
    expected = c1 + c2
    raw_sock = socket.create_connection(("127.0.0.1", proxy_port), timeout=10)
    try:
        req = (
            b"POST /apps/blobapp/upload-chunked HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"X-Platform-User: owner@example.com\r\n"
            b"Content-Type: application/octet-stream\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n"
            + f"{len(c1):x}\r\n".encode("ascii")
            + c1
            + b"\r\n"
            + f"{len(c2):x}\r\n".encode("ascii")
            + c2
            + b"\r\n0\r\n\r\n"
        )
        raw_sock.sendall(req)
        raw_resp = b""
        while True:
            part = raw_sock.recv(65536)
            if not part:
                break
            raw_resp += part
    finally:
        raw_sock.close()

    hdrs, body = raw_resp.split(b"\r\n\r\n", 1)
    assert hdrs.startswith(b"HTTP/1.1 200")
    assert body == expected


def test_sse_streaming_and_live_revocation_cutoff(gateway_env):
    ctrl_port = gateway_env["ctrl_port"]
    proxy_port = gateway_env["proxy_port"]
    dummy_port = gateway_env["dummy_port"]

    client = PlatformClient(f"http://127.0.0.1:{ctrl_port}", ADMIN_TOKEN)
    client.register_app(
        "sseapp",
        f"http://sse-svc:{dummy_port}",
        ["owner@example.com"],
        ttl_seconds=300,
    )
    gateway_env["state"]._apps["sseapp"].upstream_host = "127.0.0.1"

    conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=5)
    conn.request(
        "GET",
        "/apps/sseapp/sse",
        headers={"X-Platform-User": "owner@example.com"},
    )
    resp = conn.getresponse()
    assert resp.status == 200
    assert "text/event-stream" in (resp.getheader("Content-Type") or "")

    # First SSE event must stream immediately before upstream finishes all 50 ticks
    first_chunk = resp.read1(1024)
    assert b"data: tick-0" in first_chunk

    # Revoking route mid-stream must cut off open SSE stream within <= 1.0s (I5/S17)
    t0 = time.monotonic()
    client.revoke_app("sseapp")
    tail = resp.read()
    elapsed = time.monotonic() - t0
    conn.close()

    assert elapsed < 1.2
    assert b"tick-49" not in tail


def test_websocket_full_duplex_and_live_lease_expiry_cutoff(gateway_env):
    ctrl_port = gateway_env["ctrl_port"]
    proxy_port = gateway_env["proxy_port"]
    dummy_port = gateway_env["dummy_port"]
    clock: _FakeClock = gateway_env["clock"]

    client = PlatformClient(f"http://127.0.0.1:{ctrl_port}", ADMIN_TOKEN)
    client.register_app(
        "wsapp",
        f"http://ws-svc:{dummy_port}",
        ["owner@example.com"],
        ttl_seconds=60,
    )
    gateway_env["state"]._apps["wsapp"].upstream_host = "127.0.0.1"

    sock = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
    try:
        sock.sendall(
            b"GET /apps/wsapp/ws HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Upgrade: websocket\r\n"
            b"Connection: Upgrade\r\n"
            b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            b"Sec-WebSocket-Version: 13\r\n"
            b"X-Platform-User: owner@example.com\r\n\r\n"
        )
        handshake = sock.recv(4096)
        assert handshake.startswith(b"HTTP/1.1 101 Switching Protocols")
        assert b"X-Echo-User: owner@example.com" in handshake

        # Full-duplex binary frames work over the live tunnel
        frame = b"\x82\x05\x00\x01\x02\xff\xfe"
        sock.sendall(frame)
        reply = sock.recv(4096)
        assert reply == b"ECHO:" + frame

        # Advancing clock past lease TTL must terminate the open WebSocket tunnel (I5/S17)
        t0 = time.monotonic()
        clock.advance(61)
        sock.settimeout(1.5)
        closed_data = sock.recv(4096)
        elapsed = time.monotonic() - t0
        assert closed_data == b""
        assert elapsed < 1.2
    finally:
        sock.close()


def test_admin_realm_isolation_from_app_origin(gateway_env):
    ctrl_port = gateway_env["ctrl_port"]
    proxy_port = gateway_env["proxy_port"]
    dummy_port = gateway_env["dummy_port"]

    client = PlatformClient(f"http://127.0.0.1:{ctrl_port}", ADMIN_TOKEN)
    reg = client.register_app(
        "plex-broker",
        f"http://plex-broker:{dummy_port}",
        ["owner@example.com"],
        ttl_seconds=300,
        realm="admin",
    )
    assert reg["realm"] == "admin"
    assert reg["url"] == "https://plex-ingress.tail.ts.net:8444/apps/plex-broker/"
    gateway_env["state"]._apps["plex-broker"].upstream_host = "127.0.0.1"

    # Admin-realm app MUST NOT be reachable on untrusted App Origin (:8090) -> 404 (S29)
    status, _ = _req(
        proxy_port,
        "GET",
        "/apps/plex-broker/admin/v1/audit",
        headers={"X-Platform-User": "owner@example.com"},
    )
    assert status == 404

    # Admin Origin (:8091) fails closed without verified X-Platform-Admin -> 403
    status, _ = _req(ctrl_port, "GET", "/apps/plex-broker/admin/v1/audit")
    assert status == 403
    status, _ = _req(
        ctrl_port,
        "GET",
        "/apps/plex-broker/admin/v1/audit",
        headers={"X-Platform-Admin": "outsider@example.com"},
    )
    assert status == 403

    # Authorized owner on Admin Origin reaches plex-broker cleanly -> 200
    status, data = _req(
        ctrl_port,
        "GET",
        "/apps/plex-broker/admin/v1/audit?limit=10",
        headers={"X-Platform-Admin": "owner@example.com"},
    )
    assert status == 200
    body = json.loads(data)
    assert body["path"] == "/admin/v1/audit?limit=10"
    assert body["user"] == "owner@example.com"


def test_trusted_edge_host_blocks_untrusted_lateral_peers(tmp_path: Path):
    """Compromised containers on gateway_apps/gateway_admin cannot bypass Caddy to forge headers."""
    state = PlatformState(
        admin_token=ADMIN_TOKEN,
        public_base_url="https://plex-ingress.tail.ts.net",
        state_file=tmp_path / "routes.json",
        audit_file=tmp_path / "audit.jsonl",
        trusted_edge_host="nonexistent-edge.invalid",
        allow_loopback_edge=False,
    )
    ctrl = ControlPlaneServer(("127.0.0.1", 0), state)
    proxy = DataPlaneProxyServer(("127.0.0.1", 0), state)
    for srv in (ctrl, proxy):
        threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        ).start()
    try:
        # Direct call to Control Plane (:8091) with valid token + spoofed admin header -> 403
        st_ctrl, body_ctrl = _req(
            ctrl.server_address[1],
            "GET",
            "/v1/apps",
            headers={
                "Authorization": f"Bearer {ADMIN_TOKEN}",
                "X-Platform-Admin": "owner@example.com",
            },
        )
        assert st_ctrl == 403
        assert json.loads(body_ctrl)["error"]["code"] == "untrusted_edge"

        # Direct call to Data Plane (:8090) with spoofed X-Platform-User -> 403
        st_proxy, body_proxy = _req(
            proxy.server_address[1],
            "GET",
            "/",
            headers={"X-Platform-User": "owner@example.com"},
        )
        assert st_proxy == 403
        assert json.loads(body_proxy)["error"]["code"] == "untrusted_edge"
    finally:
        for srv in (proxy, ctrl):
            srv.shutdown()
            srv.server_close()
