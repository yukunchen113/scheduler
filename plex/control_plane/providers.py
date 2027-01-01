"""Privileged provider contracts (Section 6) and deterministic in-memory reference providers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional, Protocol

from plex.control_plane.models import (
    AuthorizedWorkloadSpec,
    Lease,
    ResolvedService,
    RuntimeBinding,
)


class ComputeProvider(Protocol):
    def provision(self, spec: AuthorizedWorkloadSpec) -> RuntimeBinding:
        ...

    def inspect(self, binding: RuntimeBinding) -> bool:
        ...

    def resolve_service(
        self, binding: RuntimeBinding, service_id: str, port: int
    ) -> ResolvedService:
        ...

    def destroy(self, binding: RuntimeBinding) -> None:
        ...


class ConnectivityProvider(Protocol):
    def ensure_ingress(self, listener_id: str) -> str:
        ...

    def remove_ingress(self, listener_id: str) -> None:
        ...


class IngressGateway(Protocol):
    def install_route(
        self,
        endpoint_id: str,
        target: ResolvedService,
        audience: frozenset[str],
        lease: Lease,
    ) -> None:
        ...

    def remove_route(self, endpoint_id: str) -> None:
        ...

    def forward_request(
        self,
        endpoint_id: str,
        caller_principal_id: str,
        *,
        stream_id: Optional[str] = None,
    ) -> tuple[bool, str]:
        ...

    def is_stream_open(self, stream_id: str) -> bool:
        ...


@dataclass
class _GatewayRoute:
    endpoint_id: str
    target: ResolvedService
    audience: frozenset[str]
    lease: Lease
    active_streams: set[str]


class InMemoryComputeProvider:
    """Deterministic microVM compute provider for invariant & adversarial testing.

    Simulates realistic IP reuse across generations so tests can falsify I4
    (a stale route pointing to an old generation must NEVER route to a new
    workload that happens to reuse the same internal IP).
    """

    def __init__(self, *, fail_destroy: bool = False):
        self.fail_destroy = fail_destroy
        self._ip_pool: list[str] = [
            "10.200.0.10",
            "10.200.0.11",
            "10.200.0.12",
            "10.200.0.13",
        ]
        self._active: dict[str, RuntimeBinding] = {}  # provider_runtime_id -> binding
        self._live_by_ip: dict[str, RuntimeBinding] = {}

    def provision(self, spec: AuthorizedWorkloadSpec) -> RuntimeBinding:
        if not self._ip_pool:
            ip = f"10.200.0.{20 + len(self._active)}"
        else:
            ip = self._ip_pool.pop(0)
        runtime_id = f"vm-{spec.workload_id}-g{spec.generation}"
        binding = RuntimeBinding(
            provider_runtime_id=runtime_id,
            workload_id=spec.workload_id,
            generation=spec.generation,
            internal_ip=ip,
        )
        self._active[runtime_id] = binding
        self._live_by_ip[ip] = binding
        return binding

    def inspect(self, binding: RuntimeBinding) -> bool:
        live = self._active.get(binding.provider_runtime_id)
        return (
            live is not None
            and live.workload_id == binding.workload_id
            and live.generation == binding.generation
        )

    def resolve_service(
        self, binding: RuntimeBinding, service_id: str, port: int
    ) -> ResolvedService:
        if not self.inspect(binding):
            raise RuntimeError(
                "Workload runtime is not active or generation mismatched."
            )
        return ResolvedService(
            service_id=service_id,
            workload_id=binding.workload_id,
            generation=binding.generation,
            internal_ip=binding.internal_ip,
            port=port,
        )

    def destroy(self, binding: RuntimeBinding) -> None:
        if self.fail_destroy:
            raise RuntimeError("Simulated provider teardown failure.")
        removed = self._active.pop(binding.provider_runtime_id, None)
        if removed is not None:
            if self._live_by_ip.get(removed.internal_ip) == removed:
                del self._live_by_ip[removed.internal_ip]
            # Deliberately recycle IP to front of pool to stress-test I4 IP-reuse fencing!
            self._ip_pool.insert(0, removed.internal_ip)

    def verify_target_generation(self, target: ResolvedService) -> bool:
        """Checks that the runtime currently holding `target.internal_ip` matches exact workload+generation."""
        live = self._live_by_ip.get(target.internal_ip)
        return (
            live is not None
            and live.workload_id == target.workload_id
            and live.generation == target.generation
        )


class InMemoryIngressGateway:
    """Trusted data-plane gateway enforcing I4 (generation), I5 (lease/streams), and I9 (independent fail-closed)."""

    def __init__(
        self,
        compute: InMemoryComputeProvider,
        *,
        clock: Callable[[], float],
        max_revocation_delay_seconds: float = 0.0,
    ):
        self._compute = compute
        self._clock = clock
        self.max_revocation_delay_seconds = max_revocation_delay_seconds
        self._routes: dict[str, _GatewayRoute] = {}
        self._open_streams: dict[str, str] = {}  # stream_id -> endpoint_id
        self.kill_switch_active: bool = False
        self.fail_remove: bool = False

    def install_route(
        self,
        endpoint_id: str,
        target: ResolvedService,
        audience: frozenset[str],
        lease: Lease,
    ) -> None:
        self._routes[endpoint_id] = _GatewayRoute(
            endpoint_id=endpoint_id,
            target=target,
            audience=audience,
            lease=lease,
            active_streams=set(),
        )

    def remove_route(self, endpoint_id: str) -> None:
        if self.fail_remove:
            raise RuntimeError("Gateway unreachable during route removal.")
        route = self._routes.pop(endpoint_id, None)
        if route is not None:
            for sid in list(route.active_streams):
                self._open_streams.pop(sid, None)
            route.active_streams.clear()

    def _terminate_expired_routes(self) -> None:
        now = self._clock()
        for ep_id in list(self._routes.keys()):
            route = self._routes[ep_id]
            if now >= route.lease.expires_at or self.kill_switch_active:
                for sid in list(route.active_streams):
                    self._open_streams.pop(sid, None)
                route.active_streams.clear()

    def is_stream_open(self, stream_id: str) -> bool:
        self._terminate_expired_routes()
        ep_id = self._open_streams.get(stream_id)
        if ep_id is None:
            return False
        route = self._routes.get(ep_id)
        if route is None or not self._compute.verify_target_generation(route.target):
            self._open_streams.pop(stream_id, None)
            return False
        return True

    def forward_request(
        self,
        endpoint_id: str,
        caller_principal_id: str,
        *,
        stream_id: Optional[str] = None,
    ) -> tuple[bool, str]:
        self._terminate_expired_routes()
        if self.kill_switch_active:
            return False, "kill_switch_active"
        route = self._routes.get(endpoint_id)
        if route is None:
            return False, "route_not_found"
        if self._clock() >= route.lease.expires_at:
            return False, "lease_expired"
        if caller_principal_id not in route.audience:
            return False, "audience_denied"
        # Generation fencing (I4): refuse even if a newer workload reused the same IP!
        if not self._compute.verify_target_generation(route.target):
            return False, "generation_mismatch"
        if stream_id is not None:
            route.active_streams.add(stream_id)
            self._open_streams[stream_id] = endpoint_id
        return True, f"routed:{route.target.workload_id}:g{route.target.generation}"
