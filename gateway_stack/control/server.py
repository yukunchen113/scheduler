"""Standalone Security Platform Container — Simple App Registration API + Streaming Data-Plane Gateway.

Zero third-party dependencies (Python stdlib only) and zero coupling to Plex or any
specific application. Supports arbitrary payloads over:
  - HTTP Request/Response (streaming arbitrary binary blobs, zero full-body buffering)
  - Server-Sent Events (SSE, `text/event-stream`, chunk-by-chunk flush + live revocation cutoff)
  - WebSockets (`101 Switching Protocols`, full-duplex bidirectional stream + live revocation cutoff)

Runs two strictly separated HTTP listeners on distinct internal ports:
1. Control Plane API (default :8091, exposed ONLY on Admin Origin :8444):
   - GET    /v1/health            Platform health, active apps, kill-switch state
   - GET    /v1/apps              List registered apps (app & admin realms), leases, generations
   - POST   /v1/apps              Register/update app route (SSRF-validated, lease-bound, realm=app|admin)
   - DELETE /v1/apps/{app_id}     Immediately revoke route & cut open SSE/WebSocket streams (I5/S17)
   - GET    /v1/audit             Authoritative JSONL audit log
   - /apps/{admin_app_id}/...     Proxies admin-realm routes (e.g. plex-broker /admin/*) on Admin Origin :8444 ONLY

2. Data-Plane Gateway (default :8090, exposed on App Origin :443 / :8443):
   Independently enforces operator KILL_SWITCH, active registration, lease expiry, and explicit
   per-app audience membership before forwarding app-realm routes over `gateway_apps` (`internal: true`).
"""

from __future__ import annotations

import hmac
import http.client
import json
import os
import re
import secrets
import select
import socket
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Literal, Optional
from urllib.parse import urlparse

APP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
SERVICE_HOST_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
FORBIDDEN_UPSTREAM_HOSTS = frozenset(
    {
        "localhost",
        "platform-control",
        "platform-caddy",
        "platform-tailscale",
        "platform-egress",
        "plex-caddy",
        "plex-tailscale",
        "plex-egress-proxy",
        "host.docker.internal",
    }
)
HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)
STRIP_INCOMING_HEADERS = frozenset(
    {
        "x-platform-user",
        "x-plex-verified-user",
        "x-auth-request-user",
        "x-auth-request-email",
        "x-forwarded-user",
    }
)
MAX_CONTROL_BODY_BYTES = 256 * 1024
MAX_PROXY_BODY_BYTES = int(
    os.environ.get("PLATFORM_MAX_BODY_BYTES", str(50 * 1024 * 1024))
)
STREAM_CHUNK_BYTES = 65536
STREAM_CHECK_INTERVAL_SECONDS = 0.25
MAX_TTL_SECONDS = 7 * 24 * 3600

Realm = Literal["app", "admin"]


def _read_secret_file(file_env: str, fallback_env: str) -> str:
    file_path = os.environ.get(file_env)
    if file_path and Path(file_path).is_file():
        val = Path(file_path).read_text(encoding="utf-8").strip()
        if val:
            return val
    val = os.environ.get(fallback_env, "").strip()
    if not val:
        raise RuntimeError(f"Missing required secret ({file_env} or {fallback_env}).")
    return val


def _ct_eq(a: Optional[str], b: Optional[str]) -> bool:
    if not a or not b:
        return False
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _bearer(header_val: Optional[str]) -> Optional[str]:
    if not header_val:
        return None
    parts = header_val.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip() or None


def validate_upstream_url(raw_url: str) -> tuple[str, int]:
    """Validate upstream is http://<internal-container-name>:<1024-65535> (blocks SSRF, S05/S14)."""
    if not isinstance(raw_url, str) or len(raw_url) > 256:
        raise ValueError("Field 'upstream' must be a valid http://service:port URL.")
    parsed = urlparse(raw_url.strip())
    if (
        parsed.scheme != "http"
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "Upstream must be bare http://<service>:<port> with no path/query."
        )
    if parsed.username or parsed.password:
        raise ValueError("Upstream URL must not contain embedded credentials.")
    host = (parsed.hostname or "").lower()
    if not SERVICE_HOST_RE.match(host) or host in FORBIDDEN_UPSTREAM_HOSTS:
        raise ValueError(
            f"Upstream host '{host}' is not an allowed internal app service."
        )
    port = parsed.port
    if port is None or not (1024 <= port <= 65535):
        raise ValueError("Upstream port must be an unprivileged port in [1024, 65535].")
    return host, port


@dataclass
class RegisteredApp:
    app_id: str
    upstream_host: str
    upstream_port: int
    audience: frozenset[str]
    expires_at: float
    generation: int
    registered_by: str
    is_default: bool = False
    realm: Realm = "app"
    grpc_upstream_host: Optional[str] = None
    grpc_upstream_port: Optional[int] = None

    def to_dict(
        self, *, base_url: str, admin_base_url: str, now: float
    ) -> dict[str, Any]:
        if self.realm == "admin":
            url = f"{admin_base_url}/apps/{self.app_id}/"
        elif self.is_default:
            url = f"{base_url}/"
        else:
            url = f"{base_url}/apps/{self.app_id}/"
        grpc_upstream = (
            f"http://{self.grpc_upstream_host}:{self.grpc_upstream_port}"
            if self.grpc_upstream_host and self.grpc_upstream_port
            else None
        )
        return {
            "app_id": self.app_id,
            "realm": self.realm,
            "upstream": f"http://{self.upstream_host}:{self.upstream_port}",
            "grpc_upstream": grpc_upstream,
            "audience": sorted(self.audience),
            "generation": self.generation,
            "is_default": self.is_default,
            "expires_at": int(self.expires_at),
            "expired": now >= self.expires_at,
            "url": url,
        }


class PlatformState:
    """Thread-safe route registry + JSONL audit store shared by Control & Proxy servers."""

    def __init__(
        self,
        *,
        admin_token: str,
        public_base_url: str = "https://localhost",
        admin_base_url: Optional[str] = None,
        state_file: Optional[Path] = None,
        audit_file: Optional[Path] = None,
        kill_switch_file: Optional[Path] = None,
        trusted_edge_host: Optional[str] = None,
        allow_loopback_edge: bool = True,
        clock: Callable[[], float] = time.time,
    ):
        if len(admin_token) < 16:
            raise ValueError("admin_token must be at least 16 characters.")
        self.admin_token = admin_token
        self.public_base_url = public_base_url.rstrip("/")
        self.admin_base_url = (admin_base_url or f"{self.public_base_url}:8444").rstrip(
            "/"
        )
        self.state_file = state_file
        self.audit_file = audit_file
        self.kill_switch_file = kill_switch_file
        self.trusted_edge_host = (trusted_edge_host or "").strip() or None
        self.allow_loopback_edge = allow_loopback_edge
        self.clock = clock
        self._lock = threading.Lock()
        self._apps: dict[str, RegisteredApp] = {}
        self._gen = 0
        self._audit_mem: list[dict[str, Any]] = []
        self._edge_ips: set[str] = set()
        self._edge_ips_ts: float = 0.0
        self._load_state()

    def is_trusted_edge(self, peer_ip: str) -> bool:
        """Enforce that requests arrive ONLY from the trusted ingress edge (e.g. platform-caddy).

        Prevents compromised containers on `gateway_apps` or `gateway_admin` from talking directly
        to :8090/:8091 and forging X-Platform-User / X-Platform-Admin headers (S02/S05/S14/S29).
        """
        if not self.trusted_edge_host:
            return True
        if self.allow_loopback_edge and peer_ip in ("127.0.0.1", "::1"):
            return True
        now = time.monotonic()
        with self._lock:
            if peer_ip in self._edge_ips and (now - self._edge_ips_ts) < 15.0:
                return True
        # Refresh DNS resolution of trusted edge (handles container restarts/IP changes)
        try:
            _, _, addrs = socket.gethostbyname_ex(self.trusted_edge_host)
            resolved = set(addrs)
        except OSError:
            resolved = set()
        with self._lock:
            self._edge_ips = resolved
            self._edge_ips_ts = now
        return peer_ip in resolved

    def is_killed(self) -> bool:
        return bool(self.kill_switch_file and self.kill_switch_file.exists())

    def is_route_valid(self, app_id: str, generation: int, *, realm: Realm) -> bool:
        """Live validity check for open SSE & WebSocket streams (I4 / I5 / S17)."""
        if realm == "app" and self.is_killed():
            return False
        now = self.clock()
        with self._lock:
            app = self._apps.get(app_id)
            return (
                app is not None
                and app.realm == realm
                and app.generation == generation
                and now < app.expires_at
            )

    def audit(
        self,
        *,
        request_id: str,
        principal: str,
        action: str,
        resource: str,
        decision: str,
        status_code: int,
        detail: str = "",
    ) -> None:
        ev = {
            "ts": datetime.fromtimestamp(self.clock(), tz=timezone.utc).isoformat(),
            "component": "platform-control",
            "request_id": request_id,
            "principal": principal,
            "action": action,
            "resource": resource,
            "decision": decision,
            "status_code": status_code,
            "detail": detail,
        }
        with self._lock:
            self._audit_mem.append(ev)
            if len(self._audit_mem) > 500:
                self._audit_mem = self._audit_mem[-500:]
            if self.audit_file is not None:
                try:
                    self.audit_file.parent.mkdir(parents=True, exist_ok=True)
                    with self.audit_file.open("a", encoding="utf-8") as f:
                        f.write(json.dumps(ev, separators=(",", ":")) + "\n")
                except OSError:
                    pass

    def recent_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 500))
        with self._lock:
            return list(reversed(self._audit_mem[-limit:]))

    def _persist_state_locked(self) -> None:
        if self.state_file is None:
            return
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "generation": self._gen,
                "apps": [
                    {
                        "app_id": a.app_id,
                        "upstream_host": a.upstream_host,
                        "upstream_port": a.upstream_port,
                        "grpc_upstream_host": a.grpc_upstream_host,
                        "grpc_upstream_port": a.grpc_upstream_port,
                        "audience": sorted(a.audience),
                        "expires_at": a.expires_at,
                        "generation": a.generation,
                        "registered_by": a.registered_by,
                        "is_default": a.is_default,
                        "realm": a.realm,
                    }
                    for a in self._apps.values()
                ],
            }
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(tmp, self.state_file)
        except OSError:
            pass

    def _load_state(self) -> None:
        if self.state_file is None or not self.state_file.is_file():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
            self._gen = int(raw.get("generation", 0))
            for item in raw.get("apps", []):
                realm: Realm = "admin" if item.get("realm") == "admin" else "app"
                grpc_host = item.get("grpc_upstream_host")
                grpc_port = item.get("grpc_upstream_port")
                app = RegisteredApp(
                    app_id=item["app_id"],
                    upstream_host=item["upstream_host"],
                    upstream_port=int(item["upstream_port"]),
                    grpc_upstream_host=str(grpc_host) if grpc_host else None,
                    grpc_upstream_port=int(grpc_port)
                    if grpc_port is not None
                    else None,
                    audience=frozenset(u.lower() for u in item["audience"]),
                    expires_at=float(item["expires_at"]),
                    generation=int(item["generation"]),
                    registered_by=str(item.get("registered_by", "operator")),
                    is_default=bool(item.get("is_default", False)),
                    realm=realm,
                )
                self._apps[app.app_id] = app
        except Exception:
            return

    def register_app(
        self,
        *,
        app_id: str,
        upstream: str,
        audience: list[str],
        ttl_seconds: int,
        is_default: bool,
        registered_by: str,
        realm: Realm = "app",
        grpc_upstream: Optional[str] = None,
    ) -> RegisteredApp:
        if not isinstance(app_id, str) or not APP_ID_RE.match(app_id):
            raise ValueError("Field 'app_id' must match ^[a-z0-9][a-z0-9_-]{0,31}$.")
        if realm not in ("app", "admin"):
            raise ValueError("Field 'realm' must be 'app' or 'admin'.")
        if realm == "admin" and is_default:
            raise ValueError(
                "Admin-realm apps cannot be default App Origin routes (S29)."
            )
        host, port = validate_upstream_url(upstream)
        grpc_host: Optional[str] = None
        grpc_port: Optional[int] = None
        if grpc_upstream is not None and str(grpc_upstream).strip():
            grpc_host, grpc_port = validate_upstream_url(str(grpc_upstream))
        if (
            not isinstance(audience, list)
            or not audience
            or not all(
                isinstance(u, str) and "@" in u and len(u) <= 128 for u in audience
            )
        ):
            raise ValueError(
                "Field 'audience' must be a non-empty list of email identities."
            )
        if not isinstance(ttl_seconds, int) or not (
            1 <= ttl_seconds <= MAX_TTL_SECONDS
        ):
            raise ValueError(
                f"Field 'ttl_seconds' must be integer in [1, {MAX_TTL_SECONDS}]."
            )

        with self._lock:
            self._gen += 1
            if is_default:
                for existing in self._apps.values():
                    existing.is_default = False
            app = RegisteredApp(
                app_id=app_id,
                upstream_host=host,
                upstream_port=port,
                grpc_upstream_host=grpc_host,
                grpc_upstream_port=grpc_port,
                audience=frozenset(u.strip().lower() for u in audience),
                expires_at=self.clock() + ttl_seconds,
                generation=self._gen,
                registered_by=registered_by,
                is_default=bool(is_default),
                realm=realm,
            )
            self._apps[app_id] = app
            self._persist_state_locked()
            return app

    def list_apps(self) -> list[dict[str, Any]]:
        now = self.clock()
        with self._lock:
            return [
                a.to_dict(
                    base_url=self.public_base_url,
                    admin_base_url=self.admin_base_url,
                    now=now,
                )
                for a in sorted(self._apps.values(), key=lambda x: x.app_id)
            ]

    def revoke_app(self, app_id: str) -> Optional[RegisteredApp]:
        with self._lock:
            removed = self._apps.pop(app_id, None)
            if removed is not None:
                self._persist_state_locked()
            return removed

    def resolve_route(
        self, path: str, *, realm: Realm
    ) -> tuple[Optional[RegisteredApp], str]:
        """Resolve `/apps/<id>/...` (or default app route for `realm=='app'`)."""
        with self._lock:
            if path.startswith("/apps/"):
                rest = path[len("/apps/") :]
                app_id, _, tail = rest.partition("/")
                app = self._apps.get(app_id)
                if app is None or app.realm != realm:
                    return None, path
                return app, "/" + tail
            if realm == "app":
                for app in self._apps.values():
                    if app.realm == "app" and app.is_default:
                        return app, path
            return None, path

    def resolve_grpc_route(
        self,
        method: str,
        *,
        app_hint: Optional[str] = None,
        realm: Realm = "app",
    ) -> Optional[RegisteredApp]:
        """Resolve a gRPC method (`/pkg.Service/Rpc`) to a registered gRPC-enabled app."""
        with self._lock:
            if app_hint:
                app = self._apps.get(app_hint.strip().lower())
                if (
                    app is not None
                    and app.realm == realm
                    and app.grpc_upstream_host
                    and app.grpc_upstream_port
                ):
                    return app
                return None

            # Infer app_id from gRPC package prefix (e.g. /plex.v1.PlexService/GetDay -> plex)
            pkg = method.lstrip("/").split("/", 1)[0].split(".", 1)[0].lower()
            if pkg:
                app = self._apps.get(pkg)
                if (
                    app is not None
                    and app.realm == realm
                    and app.grpc_upstream_host
                    and app.grpc_upstream_port
                ):
                    return app

            if realm == "app":
                for app in self._apps.values():
                    if (
                        app.realm == "app"
                        and app.is_default
                        and app.grpc_upstream_host
                        and app.grpc_upstream_port
                    ):
                        return app
            return None


def _send_json(
    handler: BaseHTTPRequestHandler, status: int, body: dict[str, Any]
) -> None:
    raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(raw)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(raw)


def _read_json(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    cl = handler.headers.get("Content-Length")
    if cl is None:
        return {}
    length = int(cl)
    if length < 0 or length > MAX_CONTROL_BODY_BYTES:
        raise ValueError("Request body exceeds control API size limit.")
    data = handler.rfile.read(length) if length else b"{}"
    parsed = json.loads(data.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("JSON body must be an object.")
    return parsed


def _is_websocket_upgrade(headers: Any) -> bool:
    upgrade = (headers.get("Upgrade") or "").strip().lower()
    conn = (headers.get("Connection") or "").lower()
    return upgrade == "websocket" and "upgrade" in conn


def _forward_websocket(
    handler: BaseHTTPRequestHandler,
    state: PlatformState,
    app: RegisteredApp,
    target_path: str,
    caller: str,
    req_id: str,
    *,
    realm: Realm,
) -> None:
    """Full-duplex WebSocket (101 Switching Protocols) tunnel with active lease/revocation cutoff (I5/S17)."""
    upstream = socket.create_connection(
        (app.upstream_host, app.upstream_port), timeout=10
    )
    try:
        # Build raw HTTP/1.1 upgrade request preserving Sec-WebSocket-* headers
        lines = [f"{handler.command} {target_path} HTTP/1.1"]
        for k, v in handler.headers.items():
            kl = k.lower()
            if kl in STRIP_INCOMING_HEADERS or kl == "host":
                continue
            lines.append(f"{k}: {v}")
        lines.append(f"Host: {app.upstream_host}:{app.upstream_port}")
        lines.append(f"X-Platform-User: {caller}")
        lines.append(f"X-Plex-Verified-User: {caller}")
        lines.append(f"X-Request-Id: {req_id}")
        raw_req = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
        upstream.sendall(raw_req)

        # Read upstream HTTP response headers up to \r\n\r\n
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = upstream.recv(4096)
            if not chunk:
                _send_json(
                    handler,
                    502,
                    {
                        "error": {
                            "code": "upstream_closed",
                            "message": "Upstream closed during upgrade.",
                        }
                    },
                )
                return
            buf += chunk
            if len(buf) > 65536:
                _send_json(
                    handler,
                    502,
                    {
                        "error": {
                            "code": "bad_upstream",
                            "message": "Upstream headers too large.",
                        }
                    },
                )
                return

        header_bytes, leftover = buf.split(b"\r\n\r\n", 1)
        client_sock = handler.connection
        client_sock.sendall(header_bytes + b"\r\n\r\n")
        if leftover:
            client_sock.sendall(leftover)

        status_line = header_bytes.split(b"\r\n", 1)[0]
        if b" 101 " not in status_line:
            return

        # Bidirectional raw frame pump with bounded <= 0.25s revocation/expiry enforcement (I5/S17)
        client_sock.setblocking(False)
        upstream.setblocking(False)
        sockets = [client_sock, upstream]
        while state.is_route_valid(app.app_id, app.generation, realm=realm):
            readable, _, errored = select.select(
                sockets, [], sockets, STREAM_CHECK_INTERVAL_SECONDS
            )
            if errored:
                break
            for s in readable:
                other = upstream if s is client_sock else client_sock
                try:
                    data = s.recv(STREAM_CHUNK_BYTES)
                except BlockingIOError:
                    continue
                if not data:
                    return
                # Ensure complete send on non-blocking peer
                view = memoryview(data)
                while view:
                    _, writable, _ = select.select(
                        [], [other], [], STREAM_CHECK_INTERVAL_SECONDS
                    )
                    if not state.is_route_valid(
                        app.app_id, app.generation, realm=realm
                    ):
                        return
                    if not writable:
                        continue
                    sent = other.send(view)
                    if sent <= 0:
                        return
                    view = view[sent:]
    except Exception:
        pass
    finally:
        try:
            upstream.close()
        except Exception:
            pass
        handler.close_connection = True


def _proxy_http_or_stream(
    handler: BaseHTTPRequestHandler,
    state: PlatformState,
    app: RegisteredApp,
    upstream_path: str,
    query: str,
    caller: str,
    req_id: str,
    *,
    realm: Realm,
) -> None:
    """Stream arbitrary request/response blobs, SSE, or WebSockets to `app`."""
    target_path = upstream_path + (f"?{query}" if query else "")

    if _is_websocket_upgrade(handler.headers):
        _forward_websocket(
            handler, state, app, target_path, caller, req_id, realm=realm
        )
        return

    # Stream request body safely up to MAX_PROXY_BODY_BYTES (supports arbitrary binary blobs)
    cl_header = handler.headers.get("Content-Length")
    te_header = (handler.headers.get("Transfer-Encoding") or "").lower()
    is_chunked_req = cl_header is None and "chunked" in te_header
    req_len: Optional[int] = None
    if cl_header is not None:
        req_len = int(cl_header)
        if req_len < 0 or req_len > MAX_PROXY_BODY_BYTES:
            _send_json(
                handler,
                413,
                {
                    "error": {
                        "code": "body_too_large",
                        "message": "Payload exceeds limit.",
                    }
                },
            )
            return

    conn = http.client.HTTPConnection(app.upstream_host, app.upstream_port, timeout=30)
    try:
        conn.putrequest(
            handler.command, target_path, skip_host=True, skip_accept_encoding=True
        )
        for k, v in handler.headers.items():
            kl = k.lower()
            if kl in HOP_BY_HOP_HEADERS or kl in STRIP_INCOMING_HEADERS or kl == "host":
                continue
            conn.putheader(k, v)
        if is_chunked_req:
            conn.putheader("Transfer-Encoding", "chunked")
        conn.putheader("Host", f"{app.upstream_host}:{app.upstream_port}")
        conn.putheader("X-Platform-User", caller)
        conn.putheader("X-Plex-Verified-User", caller)
        conn.putheader("X-Request-Id", req_id)
        conn.endheaders()

        # Stream request payload in chunks (zero full-blob buffering in RAM)
        if req_len is not None and req_len > 0:
            remaining = req_len
            while remaining > 0:
                chunk = handler.rfile.read(min(STREAM_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                conn.send(chunk)
                remaining -= len(chunk)
        elif is_chunked_req:
            total_sent = 0
            while True:
                size_line = handler.rfile.readline(64)
                if not size_line:
                    break
                chunk_size = int(size_line.split(b";", 1)[0].strip(), 16)
                if chunk_size == 0:
                    handler.rfile.readline(64)
                    conn.send(b"0\r\n\r\n")
                    break
                total_sent += chunk_size
                if total_sent > MAX_PROXY_BODY_BYTES:
                    _send_json(
                        handler,
                        413,
                        {
                            "error": {
                                "code": "body_too_large",
                                "message": "Chunked payload exceeds limit.",
                            }
                        },
                    )
                    return
                remaining_c = chunk_size
                conn.send(f"{chunk_size:x}\r\n".encode("ascii"))
                while remaining_c > 0:
                    piece = handler.rfile.read(min(STREAM_CHUNK_BYTES, remaining_c))
                    if not piece:
                        break
                    conn.send(piece)
                    remaining_c -= len(piece)
                handler.rfile.read(2)  # trailing CRLF
                conn.send(b"\r\n")

        resp = conn.getresponse()
        content_type = (resp.getheader("Content-Type") or "").lower()
        is_sse = "text/event-stream" in content_type
        resp_cl = resp.getheader("Content-Length")

        handler.send_response(resp.status, resp.reason)
        for k, v in resp.getheaders():
            kl = k.lower()
            if kl in HOP_BY_HOP_HEADERS or kl == "content-length":
                continue
            handler.send_header(k, v)

        if resp_cl is not None and not is_sse:
            handler.send_header("Content-Length", resp_cl)
        else:
            # Close-delimited streaming for SSE / unknown-length blobs (clean EOF on revoke)
            handler.send_header("Connection", "close")
            handler.close_connection = True
        handler.end_headers()

        if handler.command == "HEAD":
            return

        if is_sse and resp.fp is not None:
            # Non-blocking poll on SSE socket so revocation/expiry cuts stream within <= 0.25s (I5/S17)
            raw_sock = conn.sock
            if raw_sock is not None:
                raw_sock.settimeout(STREAM_CHECK_INTERVAL_SECONDS)
            while state.is_route_valid(app.app_id, app.generation, realm=realm):
                try:
                    chunk = resp.read1(4096) if hasattr(resp, "read1") else resp.read(1)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                handler.wfile.write(chunk)
                handler.wfile.flush()
        else:
            while state.is_route_valid(app.app_id, app.generation, realm=realm):
                chunk = resp.read(STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                handler.wfile.write(chunk)
                handler.wfile.flush()
    except BrokenPipeError:
        handler.close_connection = True
    except Exception:
        try:
            _send_json(
                handler,
                502,
                {
                    "error": {
                        "code": "upstream_unavailable",
                        "message": "App upstream unavailable.",
                    }
                },
            )
        except Exception:
            pass
    finally:
        conn.close()


class ControlPlaneServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: tuple[str, int], state: PlatformState):
        self.state = state
        super().__init__(addr, _ControlPlaneHandler)


class _ControlPlaneHandler(BaseHTTPRequestHandler):
    server: ControlPlaneServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _auth(self, req_id: str, action: str, resource: str) -> Optional[str]:
        tok = _bearer(self.headers.get("Authorization"))
        if not _ct_eq(tok, self.server.state.admin_token):
            self.server.state.audit(
                request_id=req_id,
                principal="unauthenticated",
                action=action,
                resource=resource,
                decision="deny",
                status_code=401,
                detail="invalid_platform_token",
            )
            _send_json(
                self,
                401,
                {
                    "error": {
                        "code": "unauthorized",
                        "message": "Platform admin token required.",
                    }
                },
            )
            return None
        return (self.headers.get("X-Platform-Admin") or "platform-operator").strip()[
            :128
        ]

    def _maybe_proxy_admin_app(self, req_id: str) -> bool:
        parsed = urlparse(self.path)
        if not parsed.path.startswith("/apps/"):
            return False
        app, upstream_path = self.server.state.resolve_route(parsed.path, realm="admin")
        if app is None:
            _send_json(
                self,
                404,
                {"error": {"code": "no_route", "message": "No registered admin app."}},
            )
            return True
        if self.server.state.clock() >= app.expires_at:
            self.server.state.audit(
                request_id=req_id,
                principal=self.headers.get("X-Platform-Admin", "unknown"),
                action="admin_proxy.forward",
                resource=f"admin:{app.app_id}",
                decision="deny",
                status_code=403,
                detail="lease_expired",
            )
            _send_json(
                self,
                403,
                {
                    "error": {
                        "code": "lease_expired",
                        "message": "Admin route lease expired.",
                    }
                },
            )
            return True
        caller = (self.headers.get("X-Platform-Admin") or "").strip().lower()
        if not caller or caller not in app.audience:
            self.server.state.audit(
                request_id=req_id,
                principal=caller or "unauthenticated",
                action="admin_proxy.forward",
                resource=f"admin:{app.app_id}",
                decision="deny",
                status_code=403,
                detail="audience_denied",
            )
            _send_json(
                self,
                403,
                {
                    "error": {
                        "code": "audience_denied",
                        "message": "Not in admin audience.",
                    }
                },
            )
            return True
        _proxy_http_or_stream(
            self,
            self.server.state,
            app,
            upstream_path,
            parsed.query,
            caller,
            req_id,
            realm="admin",
        )
        return True

    def _require_trusted_edge(self, req_id: str) -> bool:
        peer_ip = self.client_address[0]
        if self.server.state.is_trusted_edge(peer_ip):
            return True
        self.server.state.audit(
            request_id=req_id,
            principal=f"peer:{peer_ip}",
            action="control.connect",
            resource=urlparse(self.path).path,
            decision="deny",
            status_code=403,
            detail="untrusted_edge_peer",
        )
        _send_json(
            self,
            403,
            {
                "error": {
                    "code": "untrusted_edge",
                    "message": "Direct access forbidden; use platform ingress.",
                }
            },
        )
        return False

    def _admin_app_only(self) -> None:
        req_id = self.headers.get("X-Request-Id") or secrets.token_hex(8)
        if not self._require_trusted_edge(req_id):
            return
        if self._maybe_proxy_admin_app(req_id):
            return
        _send_json(
            self,
            404,
            {"error": {"code": "not_found", "message": "Unknown control route."}},
        )

    do_PUT = _admin_app_only
    do_PATCH = _admin_app_only
    do_HEAD = _admin_app_only

    def do_GET(self) -> None:
        req_id = self.headers.get("X-Request-Id") or secrets.token_hex(8)
        if not self._require_trusted_edge(req_id):
            return
        if self._maybe_proxy_admin_app(req_id):
            return
        path = urlparse(self.path).path

        if path == "/v1/health":
            _send_json(
                self,
                200,
                {
                    "status": "ok",
                    "service": "platform-control",
                    "kill_switch": self.server.state.is_killed(),
                    "registered_apps": len(self.server.state.list_apps()),
                },
            )
            return

        if path == "/v1/apps":
            principal = self._auth(req_id, "apps.list", "/v1/apps")
            if principal is None:
                return
            _send_json(
                self, 200, {"apps": self.server.state.list_apps(), "request_id": req_id}
            )
            return

        if path == "/v1/audit":
            principal = self._auth(req_id, "audit.read", "/v1/audit")
            if principal is None:
                return
            _send_json(self, 200, {"events": self.server.state.recent_audit(100)})
            return

        _send_json(
            self,
            404,
            {"error": {"code": "not_found", "message": "Unknown control route."}},
        )

    def do_POST(self) -> None:
        req_id = self.headers.get("X-Request-Id") or secrets.token_hex(8)
        if not self._require_trusted_edge(req_id):
            return
        if self._maybe_proxy_admin_app(req_id):
            return
        path = urlparse(self.path).path

        if path != "/v1/apps":
            _send_json(
                self,
                404,
                {"error": {"code": "not_found", "message": "Unknown control route."}},
            )
            return

        principal = self._auth(req_id, "apps.register", "/v1/apps")
        if principal is None:
            return

        try:
            body = _read_json(self)
            app = self.server.state.register_app(
                app_id=body.get("app_id", ""),
                upstream=body.get("upstream", ""),
                audience=body.get("audience", []),
                ttl_seconds=int(body.get("ttl_seconds", 86400)),
                is_default=bool(body.get("is_default", False)),
                registered_by=principal,
                realm=body.get("realm", "app"),
                grpc_upstream=body.get("grpc_upstream"),
            )
        except (ValueError, TypeError, json.JSONDecodeError) as err:
            self.server.state.audit(
                request_id=req_id,
                principal=principal,
                action="apps.register",
                resource="/v1/apps",
                decision="deny",
                status_code=400,
                detail=str(err)[:160],
            )
            _send_json(
                self, 400, {"error": {"code": "invalid_request", "message": str(err)}}
            )
            return

        self.server.state.audit(
            request_id=req_id,
            principal=principal,
            action="apps.register",
            resource=f"{app.realm}:{app.app_id}",
            decision="allow",
            status_code=201,
            detail=f"upstream={app.upstream_host}:{app.upstream_port} gen={app.generation}",
        )
        _send_json(
            self,
            201,
            {
                **app.to_dict(
                    base_url=self.server.state.public_base_url,
                    admin_base_url=self.server.state.admin_base_url,
                    now=self.server.state.clock(),
                ),
                "request_id": req_id,
            },
        )

    def do_DELETE(self) -> None:
        req_id = self.headers.get("X-Request-Id") or secrets.token_hex(8)
        if not self._require_trusted_edge(req_id):
            return
        if self._maybe_proxy_admin_app(req_id):
            return
        path = urlparse(self.path).path

        if not path.startswith("/v1/apps/"):
            _send_json(
                self,
                404,
                {"error": {"code": "not_found", "message": "Unknown control route."}},
            )
            return

        app_id = path[len("/v1/apps/") :].strip("/")
        principal = self._auth(req_id, "apps.revoke", f"app:{app_id}")
        if principal is None:
            return

        removed = self.server.state.revoke_app(app_id)
        if removed is None:
            _send_json(
                self,
                404,
                {"error": {"code": "not_found", "message": "App not registered."}},
            )
            return

        self.server.state.audit(
            request_id=req_id,
            principal=principal,
            action="apps.revoke",
            resource=f"{removed.realm}:{app_id}",
            decision="allow",
            status_code=200,
            detail=f"revoked gen={removed.generation}",
        )
        _send_json(
            self, 200, {"status": "revoked", "app_id": app_id, "request_id": req_id}
        )


class DataPlaneProxyServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: tuple[str, int], state: PlatformState):
        self.state = state
        super().__init__(addr, _DataPlaneProxyHandler)


class _DataPlaneProxyHandler(BaseHTTPRequestHandler):
    server: DataPlaneProxyServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _proxy(self) -> None:
        req_id = self.headers.get("X-Request-Id") or secrets.token_hex(8)
        peer_ip = self.client_address[0]
        if not self.server.state.is_trusted_edge(peer_ip):
            self.server.state.audit(
                request_id=req_id,
                principal=f"peer:{peer_ip}",
                action="proxy.connect",
                resource=urlparse(self.path).path,
                decision="deny",
                status_code=403,
                detail="untrusted_edge_peer",
            )
            _send_json(
                self,
                403,
                {
                    "error": {
                        "code": "untrusted_edge",
                        "message": "Direct access forbidden; use platform ingress.",
                    }
                },
            )
            return
        if self.server.state.is_killed():
            _send_json(
                self,
                503,
                {
                    "error": {
                        "code": "service_disabled",
                        "message": "Platform kill switch active.",
                    }
                },
            )
            return

        parsed = urlparse(self.path)
        app, upstream_path = self.server.state.resolve_route(parsed.path, realm="app")
        if app is None:
            _send_json(
                self,
                404,
                {"error": {"code": "no_route", "message": "No registered app."}},
            )
            return

        if self.server.state.clock() >= app.expires_at:
            self.server.state.audit(
                request_id=req_id,
                principal=self.headers.get("X-Platform-User", "unknown"),
                action="proxy.forward",
                resource=f"app:{app.app_id}",
                decision="deny",
                status_code=403,
                detail="lease_expired",
            )
            _send_json(
                self,
                403,
                {
                    "error": {
                        "code": "lease_expired",
                        "message": "App route lease expired.",
                    }
                },
            )
            return

        caller = (self.headers.get("X-Platform-User") or "").strip().lower()
        if not caller or caller not in app.audience:
            self.server.state.audit(
                request_id=req_id,
                principal=caller or "unauthenticated",
                action="proxy.forward",
                resource=f"app:{app.app_id}",
                decision="deny",
                status_code=403,
                detail="audience_denied",
            )
            _send_json(
                self,
                403,
                {
                    "error": {
                        "code": "audience_denied",
                        "message": "Not in app audience.",
                    }
                },
            )
            return

        _proxy_http_or_stream(
            self,
            self.server.state,
            app,
            upstream_path,
            parsed.query,
            caller,
            req_id,
            realm="app",
        )

    do_GET = _proxy
    do_POST = _proxy
    do_PUT = _proxy
    do_DELETE = _proxy
    do_PATCH = _proxy
    do_HEAD = _proxy


def main() -> None:
    admin_token = _read_secret_file("PLATFORM_ADMIN_TOKEN_FILE", "PLATFORM_ADMIN_TOKEN")
    public_base = os.environ.get("PLATFORM_PUBLIC_BASE_URL", "https://localhost")
    admin_base = os.environ.get("PLATFORM_ADMIN_BASE_URL")
    state_file_env = os.environ.get("PLATFORM_STATE_FILE")
    audit_file_env = os.environ.get("PLATFORM_AUDIT_LOG")
    ks_env = os.environ.get("PLATFORM_KILL_SWITCH_FILE")
    trusted_edge = os.environ.get("PLATFORM_TRUSTED_EDGE_HOST")
    control_port = int(os.environ.get("PLATFORM_CONTROL_PORT", "8091"))
    proxy_port = int(os.environ.get("PLATFORM_PROXY_PORT", "8090"))
    grpc_proxy_port = int(os.environ.get("PLATFORM_GRPC_PROXY_PORT", "8092"))

    state = PlatformState(
        admin_token=admin_token,
        public_base_url=public_base,
        admin_base_url=admin_base,
        state_file=Path(state_file_env) if state_file_env else None,
        audit_file=Path(audit_file_env) if audit_file_env else None,
        kill_switch_file=Path(ks_env) if ks_env else None,
        trusted_edge_host=trusted_edge,
    )

    control_srv = ControlPlaneServer(("0.0.0.0", control_port), state)
    proxy_srv = DataPlaneProxyServer(("0.0.0.0", proxy_port), state)

    grpc_srv = None
    if grpc_proxy_port > 0:
        from gateway_stack.control.grpc_proxy import GrpcDataPlaneServer

        grpc_srv = GrpcDataPlaneServer(f"0.0.0.0:{grpc_proxy_port}", state)
        grpc_srv.start()
        print(
            f"platform-grpc h2c data plane listening on 0.0.0.0:{grpc_srv.bound_port}",
            flush=True,
        )

    t_ctrl = threading.Thread(target=control_srv.serve_forever, daemon=True)
    t_ctrl.start()
    print(f"platform-control API listening on 0.0.0.0:{control_port}", flush=True)
    print(
        f"platform-proxy streaming data plane listening on 0.0.0.0:{proxy_port}",
        flush=True,
    )
    try:
        proxy_srv.serve_forever()
    finally:
        if grpc_srv is not None:
            grpc_srv.stop(1.0)


if __name__ == "__main__":
    main()
