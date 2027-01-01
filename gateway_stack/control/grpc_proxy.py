"""Schema-agnostic native HTTP/2 (h2c) gRPC Data-Plane Gateway (`platform-control:8092`).

Forwards arbitrary raw binary gRPC payloads (Protobuf, Pydantic-over-gRPC, etc.) across all
four gRPC modes (Unary, Server-Streaming, Client-Streaming, Bidirectional-Streaming) with:
- Zero knowledge of application schemas or `.proto` definitions
- Trusted edge peer IP enforcement (`is_trusted_edge`, defeats lateral header spoofing S05/S14)
- Independent `KILL_SWITCH`, active registration, lease expiry, and explicit audience checks
- Live stream cancellation within <= 0.25s on revocation, lease expiry, or kill switch (I5/S17)
- Transparent upstream status code, detail, and trailing metadata propagation
"""

from __future__ import annotations

import secrets
import threading
from concurrent import futures
from typing import Any, Iterator, Optional
from urllib.parse import unquote

import grpc

from gateway_stack.control.server import (
    STREAM_CHECK_INTERVAL_SECONDS,
    PlatformState,
    RegisteredApp,
)

GRPC_STRIP_METADATA = frozenset(
    {
        "x-platform-user",
        "x-platform-admin",
        "x-plex-verified-user",
        "x-auth-request-user",
        "x-auth-request-email",
        "x-forwarded-user",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "tailscale-user-login",
        "tailscale-user-name",
        "tailscale-user-profile-pic",
        "host",
        "authority",
        "content-type",
        "te",
        "user-agent",
        "grpc-accept-encoding",
        "grpc-encoding",
        "grpc-timeout",
    }
)


def parse_grpc_peer_ip(peer: str) -> str:
    """Extract normalized client IP from gRPC `context.peer()` string."""
    raw = unquote(peer or "")
    if raw.startswith("ipv4:"):
        host = raw[5:].rsplit(":", 1)[0]
        return host
    if raw.startswith("ipv6:"):
        rest = raw[5:]
        if rest.startswith("["):
            host = rest[1:].split("]", 1)[0]
        else:
            host = rest.rsplit(":", 1)[0]
        if host.startswith("::ffff:"):
            return host[7:]
        return host
    return raw


def _identity_bytes(payload: bytes) -> bytes:
    return payload


class _ChannelPool:
    """Thread-safe pool of reusable internal h2c gRPC channels to app containers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._channels: dict[str, grpc.Channel] = {}

    def get(self, host: str, port: int) -> grpc.Channel:
        target = f"{host}:{port}"
        with self._lock:
            ch = self._channels.get(target)
            if ch is None:
                ch = grpc.insecure_channel(
                    target,
                    options=[
                        ("grpc.max_send_message_length", 50 * 1024 * 1024),
                        ("grpc.max_receive_message_length", 50 * 1024 * 1024),
                    ],
                )
                self._channels[target] = ch
            return ch

    def close_all(self) -> None:
        with self._lock:
            for ch in self._channels.values():
                try:
                    ch.close()
                except Exception:
                    pass
            self._channels.clear()


class _GenericGrpcProxyHandler(grpc.GenericRpcHandler):
    def __init__(self, state: PlatformState, pool: _ChannelPool) -> None:
        self._state = state
        self._pool = pool

    def service(self, handler_call_details: grpc.HandlerCallDetails) -> Any:
        method = handler_call_details.method

        def _handle(
            request_iterator: Iterator[bytes],
            context: grpc.ServicerContext,
        ) -> Iterator[bytes]:
            meta_list = list(context.invocation_metadata() or ())
            meta_map: dict[str, str] = {}
            for k, v in meta_list:
                if isinstance(v, str):
                    meta_map[k.lower()] = v

            req_id = meta_map.get("x-request-id") or secrets.token_hex(8)
            peer_ip = parse_grpc_peer_ip(context.peer())

            if not self._state.is_trusted_edge(peer_ip):
                self._state.audit(
                    request_id=req_id,
                    principal=f"peer:{peer_ip}",
                    action="grpc.connect",
                    resource=method,
                    decision="deny",
                    status_code=403,
                    detail="untrusted_edge_peer",
                )
                context.abort(
                    grpc.StatusCode.PERMISSION_DENIED,
                    "Direct gRPC access forbidden; use platform ingress.",
                )

            if self._state.is_killed():
                context.abort(
                    grpc.StatusCode.UNAVAILABLE,
                    "Platform kill switch active.",
                )

            app: Optional[RegisteredApp] = self._state.resolve_grpc_route(
                method,
                app_hint=meta_map.get("x-platform-app"),
                realm="app",
            )
            if app is None:
                context.abort(
                    grpc.StatusCode.NOT_FOUND,
                    "No registered gRPC app for this service.",
                )

            if self._state.clock() >= app.expires_at:
                self._state.audit(
                    request_id=req_id,
                    principal=meta_map.get("x-platform-user", "unknown"),
                    action="grpc.forward",
                    resource=f"app:{app.app_id}",
                    decision="deny",
                    status_code=403,
                    detail="lease_expired",
                )
                context.abort(
                    grpc.StatusCode.PERMISSION_DENIED,
                    "App route lease expired.",
                )

            caller = meta_map.get("x-platform-user", "").strip().lower()
            if not caller or caller not in app.audience:
                self._state.audit(
                    request_id=req_id,
                    principal=caller or "unauthenticated",
                    action="grpc.forward",
                    resource=f"app:{app.app_id}",
                    decision="deny",
                    status_code=403,
                    detail="audience_denied",
                )
                context.abort(
                    grpc.StatusCode.PERMISSION_DENIED,
                    "Not in app audience.",
                )

            assert app.grpc_upstream_host and app.grpc_upstream_port
            channel = self._pool.get(app.grpc_upstream_host, app.grpc_upstream_port)
            upstream_md: list[tuple[str, Any]] = []
            for k, v in meta_list:
                kl = k.lower()
                if kl.startswith(":") or kl in GRPC_STRIP_METADATA:
                    continue
                upstream_md.append((kl, v))
            upstream_md.append(("x-platform-user", caller))
            upstream_md.append(("x-plex-verified-user", caller))
            upstream_md.append(("x-request-id", req_id))

            invoker = channel.stream_stream(
                method,
                request_serializer=_identity_bytes,
                response_deserializer=_identity_bytes,
            )

            stop_watch = threading.Event()
            revoked_reason: list[str] = []

            def _guarded_requests() -> Iterator[bytes]:
                for msg in request_iterator:
                    if not self._state.is_route_valid(
                        app.app_id, app.generation, realm="app"
                    ):
                        break
                    yield msg

            remaining_time = context.time_remaining()
            upstream_call = invoker(
                _guarded_requests(),
                metadata=upstream_md,
                timeout=remaining_time
                if remaining_time and remaining_time > 0
                else None,
            )

            def _watch_validity() -> None:
                while not stop_watch.wait(STREAM_CHECK_INTERVAL_SECONDS):
                    if not context.is_active():
                        upstream_call.cancel()
                        return
                    if not self._state.is_route_valid(
                        app.app_id, app.generation, realm="app"
                    ):
                        if self._state.is_killed():
                            revoked_reason.append("killed")
                        else:
                            revoked_reason.append("revoked_or_expired")
                        upstream_call.cancel()
                        return

            watcher = threading.Thread(target=_watch_validity, daemon=True)
            watcher.start()

            try:
                for resp_bytes in upstream_call:
                    if not self._state.is_route_valid(
                        app.app_id, app.generation, realm="app"
                    ):
                        upstream_call.cancel()
                        context.abort(
                            grpc.StatusCode.PERMISSION_DENIED,
                            "Route revoked or lease expired.",
                        )
                    yield resp_bytes
                trailing = upstream_call.trailing_metadata()
                if trailing:
                    context.set_trailing_metadata(trailing)
            except grpc.RpcError as err:
                if revoked_reason:
                    if revoked_reason[0] == "killed":
                        context.abort(
                            grpc.StatusCode.UNAVAILABLE,
                            "Platform kill switch active.",
                        )
                    context.abort(
                        grpc.StatusCode.PERMISSION_DENIED,
                        "Route revoked or lease expired.",
                    )
                trailing = err.trailing_metadata()
                if trailing:
                    context.set_trailing_metadata(trailing)
                context.abort(err.code(), err.details() or "Upstream gRPC error.")
            finally:
                stop_watch.set()
                watcher.join(timeout=1.0)

        return grpc.stream_stream_rpc_method_handler(
            _handle,
            request_deserializer=_identity_bytes,
            response_serializer=_identity_bytes,
        )


class GrpcDataPlaneServer:
    """Native HTTP/2 (h2c) gRPC Data-Plane Gateway server wrapping a `grpc.Server`."""

    def __init__(
        self,
        bind_addr: str,
        state: PlatformState,
        *,
        max_workers: int = 16,
    ) -> None:
        self.state = state
        self._pool = _ChannelPool()
        self._server = grpc.server(
            futures.ThreadPoolExecutor(max_workers=max_workers),
            options=[
                ("grpc.max_send_message_length", 50 * 1024 * 1024),
                ("grpc.max_receive_message_length", 50 * 1024 * 1024),
            ],
        )
        self._server.add_generic_rpc_handlers(
            (_GenericGrpcProxyHandler(state, self._pool),)
        )
        self.bound_port = self._server.add_insecure_port(bind_addr)
        if self.bound_port == 0:
            raise RuntimeError(f"Failed to bind gRPC data plane on {bind_addr}")

    def start(self) -> None:
        self._server.start()

    def stop(self, grace: float = 1.0) -> None:
        self._server.stop(grace).wait()
        self._pool.close_all()
