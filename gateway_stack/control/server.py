"""Standalone Security Platform Container — Simple App Registration API + Data-Plane Proxy.

Zero third-party dependencies (Python stdlib only) and zero coupling to Plex or any
specific application. Runs two strictly separated HTTP listeners on distinct ports:

1. Control Plane API (default :8091, exposed ONLY on Admin Origin :8444):
   Requires `Authorization: Bearer <platform_admin_token>` (+ Tailscale owner identity at edge).
   - GET    /v1/health          Platform health, active app count, kill-switch state
   - GET    /v1/apps            List registered apps, leases, generations, and URLs
   - POST   /v1/apps            Register or update an app route (SSRF-validated, lease-bound)
   - DELETE /v1/apps/{app_id}   Immediately revoke an app route (fail-closed)
   - GET    /v1/audit           Read-only authoritative JSONL audit log

2. Data-Plane Reverse Proxy (default :8090, exposed on App Origin :443 / :8443):
   Independently enforces operator KILL_SWITCH, active route registration, lease expiry,
   and explicit per-app audience membership before forwarding over internal `platform_apps` net.
   Routes:
   - /apps/{app_id}/...  -> registered app `app_id` (strips `/apps/{app_id}` prefix)
   - /...                -> default app (if configured via `default_app_id`, e.g. "plex")
"""

from __future__ import annotations

import hmac
import http.client
import json
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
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
MAX_BODY_BYTES = 256 * 1024
MAX_TTL_SECONDS = 7 * 24 * 3600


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

    def to_dict(self, *, base_url: str, now: float) -> dict[str, Any]:
        return {
            "app_id": self.app_id,
            "upstream": f"http://{self.upstream_host}:{self.upstream_port}",
            "audience": sorted(self.audience),
            "generation": self.generation,
            "is_default": self.is_default,
            "expires_at": int(self.expires_at),
            "expired": now >= self.expires_at,
            "url": f"{base_url}/"
            if self.is_default
            else f"{base_url}/apps/{self.app_id}/",
        }


class PlatformState:
    """Thread-safe route registry + JSONL audit store shared by Control & Proxy servers."""

    def __init__(
        self,
        *,
        admin_token: str,
        public_base_url: str = "https://localhost",
        state_file: Optional[Path] = None,
        audit_file: Optional[Path] = None,
        kill_switch_file: Optional[Path] = None,
        clock: Callable[[], float] = time.time,
    ):
        if len(admin_token) < 16:
            raise ValueError("admin_token must be at least 16 characters.")
        self.admin_token = admin_token
        self.public_base_url = public_base_url.rstrip("/")
        self.state_file = state_file
        self.audit_file = audit_file
        self.kill_switch_file = kill_switch_file
        self.clock = clock
        self._lock = threading.Lock()
        self._apps: dict[str, RegisteredApp] = {}
        self._gen = 0
        self._audit_mem: list[dict[str, Any]] = []
        self._load_state()

    def is_killed(self) -> bool:
        return bool(self.kill_switch_file and self.kill_switch_file.exists())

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
                        "audience": sorted(a.audience),
                        "expires_at": a.expires_at,
                        "generation": a.generation,
                        "registered_by": a.registered_by,
                        "is_default": a.is_default,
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
                app = RegisteredApp(
                    app_id=item["app_id"],
                    upstream_host=item["upstream_host"],
                    upstream_port=int(item["upstream_port"]),
                    audience=frozenset(u.lower() for u in item["audience"]),
                    expires_at=float(item["expires_at"]),
                    generation=int(item["generation"]),
                    registered_by=str(item.get("registered_by", "operator")),
                    is_default=bool(item.get("is_default", False)),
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
    ) -> RegisteredApp:
        if not isinstance(app_id, str) or not APP_ID_RE.match(app_id):
            raise ValueError("Field 'app_id' must match ^[a-z0-9][a-z0-9_-]{0,31}$.")
        host, port = validate_upstream_url(upstream)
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
                audience=frozenset(u.strip().lower() for u in audience),
                expires_at=self.clock() + ttl_seconds,
                generation=self._gen,
                registered_by=registered_by,
                is_default=bool(is_default),
            )
            self._apps[app_id] = app
            self._persist_state_locked()
            return app

    def list_apps(self) -> list[dict[str, Any]]:
        now = self.clock()
        with self._lock:
            return [
                a.to_dict(base_url=self.public_base_url, now=now)
                for a in sorted(self._apps.values(), key=lambda x: x.app_id)
            ]

    def revoke_app(self, app_id: str) -> Optional[RegisteredApp]:
        with self._lock:
            removed = self._apps.pop(app_id, None)
            if removed is not None:
                self._persist_state_locked()
            return removed

    def resolve_route(self, path: str) -> tuple[Optional[RegisteredApp], str]:
        """Resolve `/apps/<id>/...` or default app route."""
        with self._lock:
            if path.startswith("/apps/"):
                rest = path[len("/apps/") :]
                app_id, _, tail = rest.partition("/")
                app = self._apps.get(app_id)
                return app, "/" + tail
            for app in self._apps.values():
                if app.is_default:
                    return app, path
            return None, path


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
    if length < 0 or length > MAX_BODY_BYTES:
        raise ValueError("Request body exceeds size limit.")
    data = handler.rfile.read(length) if length else b"{}"
    parsed = json.loads(data.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("JSON body must be an object.")
    return parsed


class ControlPlaneServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: tuple[str, int], state: PlatformState):
        self.state = state
        super().__init__(addr, _ControlPlaneHandler)


class _ControlPlaneHandler(BaseHTTPRequestHandler):
    server: ControlPlaneServer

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

    def do_GET(self) -> None:
        req_id = self.headers.get("X-Request-Id") or secrets.token_hex(8)
        parsed = urlparse(self.path)
        path = parsed.path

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
            resource=f"app:{app.app_id}",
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
                    now=self.server.state.clock(),
                ),
                "request_id": req_id,
            },
        )

    def do_DELETE(self) -> None:
        req_id = self.headers.get("X-Request-Id") or secrets.token_hex(8)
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
            resource=f"app:{app_id}",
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

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _proxy(self) -> None:
        req_id = self.headers.get("X-Request-Id") or secrets.token_hex(8)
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
        app, upstream_path = self.server.state.resolve_route(parsed.path)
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

        # Read request body safely within limit
        cl = self.headers.get("Content-Length")
        body = b""
        if cl is not None:
            length = int(cl)
            if length < 0 or length > MAX_BODY_BYTES:
                _send_json(
                    self,
                    413,
                    {"error": {"code": "body_too_large", "message": "Body too large."}},
                )
                return
            body = self.rfile.read(length) if length else b""

        # Forward cleanly, injecting ONLY trusted identity header
        fwd_headers: dict[str, str] = {}
        for k, v in self.headers.items():
            kl = k.lower()
            if kl in HOP_BY_HOP_HEADERS or kl in STRIP_INCOMING_HEADERS or kl == "host":
                continue
            fwd_headers[k] = v
        fwd_headers["Host"] = f"{app.upstream_host}:{app.upstream_port}"
        fwd_headers["X-Platform-User"] = caller
        fwd_headers["X-Plex-Verified-User"] = caller
        fwd_headers["X-Request-Id"] = req_id

        target_path = upstream_path + (f"?{parsed.query}" if parsed.query else "")
        conn = http.client.HTTPConnection(
            app.upstream_host, app.upstream_port, timeout=15
        )
        try:
            conn.request(
                self.command,
                target_path,
                body=body if body else None,
                headers=fwd_headers,
            )
            resp = conn.getresponse()
            resp_body = resp.read()
            self.send_response(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() in HOP_BY_HOP_HEADERS or k.lower() == "content-length":
                    continue
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(resp_body)
        except Exception:
            _send_json(
                self,
                502,
                {
                    "error": {
                        "code": "upstream_unavailable",
                        "message": "App upstream unavailable.",
                    }
                },
            )
        finally:
            conn.close()

    do_GET = _proxy
    do_POST = _proxy
    do_PUT = _proxy
    do_DELETE = _proxy
    do_PATCH = _proxy
    do_HEAD = _proxy


def main() -> None:
    admin_token = _read_secret_file("PLATFORM_ADMIN_TOKEN_FILE", "PLATFORM_ADMIN_TOKEN")
    public_base = os.environ.get("PLATFORM_PUBLIC_BASE_URL", "https://localhost")
    state_file_env = os.environ.get("PLATFORM_STATE_FILE")
    audit_file_env = os.environ.get("PLATFORM_AUDIT_LOG")
    ks_env = os.environ.get("PLATFORM_KILL_SWITCH_FILE")
    control_port = int(os.environ.get("PLATFORM_CONTROL_PORT", "8091"))
    proxy_port = int(os.environ.get("PLATFORM_PROXY_PORT", "8090"))

    state = PlatformState(
        admin_token=admin_token,
        public_base_url=public_base,
        state_file=Path(state_file_env) if state_file_env else None,
        audit_file=Path(audit_file_env) if audit_file_env else None,
        kill_switch_file=Path(ks_env) if ks_env else None,
    )

    # Optional declarative bootstrap of initial default app (e.g. from env config)
    bootstrap_app = os.environ.get("PLATFORM_BOOTSTRAP_APP_ID", "").strip()
    bootstrap_upstream = os.environ.get("PLATFORM_BOOTSTRAP_UPSTREAM", "").strip()
    bootstrap_audience = [
        u.strip()
        for u in os.environ.get("PLATFORM_BOOTSTRAP_AUDIENCE", "").split(",")
        if u.strip()
    ]
    if (
        bootstrap_app
        and bootstrap_upstream
        and bootstrap_audience
        and not state.list_apps()
    ):
        state.register_app(
            app_id=bootstrap_app,
            upstream=bootstrap_upstream,
            audience=bootstrap_audience,
            ttl_seconds=MAX_TTL_SECONDS,
            is_default=True,
            registered_by="bootstrap",
        )

    control_srv = ControlPlaneServer(("0.0.0.0", control_port), state)
    proxy_srv = DataPlaneProxyServer(("0.0.0.0", proxy_port), state)

    t_ctrl = threading.Thread(target=control_srv.serve_forever, daemon=True)
    t_ctrl.start()
    print(f"platform-control API listening on 0.0.0.0:{control_port}", flush=True)
    print(f"platform-proxy data plane listening on 0.0.0.0:{proxy_port}", flush=True)
    proxy_srv.serve_forever()


if __name__ == "__main__":
    main()
