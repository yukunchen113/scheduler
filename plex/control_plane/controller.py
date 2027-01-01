"""Trusted Security Control Plane enforcing invariants I1-I11 (Sections 2, 4, 5, 7)."""

from __future__ import annotations

import secrets
import threading
import time
from typing import Any, Callable, Optional

from plex.control_plane.models import (
    Artifact,
    AuditEvent,
    AuthorizedWorkloadSpec,
    Endpoint,
    ExternalService,
    Grant,
    Lease,
    Operation,
    Policy,
    Principal,
    Reachability,
    ResourceBudget,
    Service,
    Transfer,
    TrustDomain,
    Workload,
    WorkloadRole,
    Workspace,
    canonical_digest,
)
from plex.control_plane.providers import ComputeProvider, IngressGateway


class ControlPlaneError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class SecurityControlPlane:
    """Authoritative security controller separating intent from enforcement (I1-I11)."""

    def __init__(
        self,
        *,
        policy: Policy,
        compute: ComputeProvider,
        gateway: IngressGateway,
        clock: Callable[[], float] = time.time,
    ):
        self._policy = policy
        self._compute = compute
        self._gateway = gateway
        self._clock = clock
        self._lock = threading.Lock()

        self._domains: dict[str, TrustDomain] = {}
        self._workspaces: dict[str, Workspace] = {}
        self._workloads: dict[str, Workload] = {}
        self._services: dict[str, Service] = {}
        self._endpoints: dict[str, Endpoint] = {}
        self._grants: dict[str, Grant] = {}
        self._artifacts: dict[str, Artifact] = {}
        self._transfers: dict[str, Transfer] = {}
        self._external_services: dict[str, ExternalService] = {}
        self._operations: dict[str, Operation] = {}
        self._audit_log: list[AuditEvent] = []
        self._generation_counter = 0

    @property
    def policy(self) -> Policy:
        return self._policy

    @property
    def audit_log(self) -> tuple[AuditEvent, ...]:
        """Read-only snapshot of authoritative audit log (I8)."""
        with self._lock:
            return tuple(self._audit_log)

    # ------------------------------------------------------------------
    # Operator-only administration (I1: workloads can NEVER invoke these)
    # ------------------------------------------------------------------

    def _require_operator(
        self, principal: Principal, action: str, resource_id: str
    ) -> None:
        if principal.kind != "human_operator":
            self._audit(principal, action, resource_id, "deny", "operator_required")
            raise ControlPlaneError(
                403,
                "operator_required",
                "Only human operators may perform admin operations.",
            )

    def register_trust_domain(self, operator: Principal, domain: TrustDomain) -> None:
        self._require_operator(operator, "admin.domain.register", domain.domain_id)
        with self._lock:
            self._domains[domain.domain_id] = domain
            self._audit(
                operator,
                "admin.domain.register",
                domain.domain_id,
                "allow",
                domain.level,
            )

    def register_external_service(
        self, operator: Principal, ext: ExternalService
    ) -> None:
        self._require_operator(
            operator, "admin.external_service.register", ext.service_id
        )
        with self._lock:
            self._external_services[ext.service_id] = ext
            self._audit(
                operator,
                "admin.external_service.register",
                ext.service_id,
                "allow",
                f"ops={sorted(ext.allowed_operations)}",
            )

    def update_policy(self, operator: Principal, new_policy: Policy) -> None:
        self._require_operator(operator, "admin.policy.update", new_policy.version)
        with self._lock:
            self._policy = new_policy
            self._audit(
                operator, "admin.policy.update", new_policy.version, "allow", "updated"
            )

    def create_grant(self, operator: Principal, grant: Grant) -> Grant:
        self._require_operator(operator, "admin.grant.create", grant.grant_id)
        with self._lock:
            self._grants[grant.grant_id] = grant
            self._audit(
                operator,
                "admin.grant.create",
                grant.grant_id,
                "allow",
                f"principal={grant.principal_id}",
            )
            return grant

    def revoke_grant(self, operator: Principal, grant_id: str) -> None:
        self._require_operator(operator, "admin.grant.revoke", grant_id)
        with self._lock:
            grant = self._grants.get(grant_id)
            if grant is None:
                raise ControlPlaneError(404, "grant_not_found", "Grant not found.")
            grant.revoked = True
            self._audit(operator, "admin.grant.revoke", grant_id, "allow", "revoked")

    # ------------------------------------------------------------------
    # Authorization & audit helpers (I2, I8)
    # ------------------------------------------------------------------

    def _audit(
        self,
        principal: Principal,
        action: str,
        resource_id: str,
        decision: str,
        detail: str,
        *,
        generation: Optional[int] = None,
    ) -> None:
        self._audit_log.append(
            AuditEvent(
                ts=self._clock(),
                principal_id=principal.principal_id,
                policy_version=self._policy.version,
                action=action,
                resource_id=resource_id,
                decision=decision,  # type: ignore[arg-type]
                detail=detail,
                generation=generation,
            )
        )

    def _authorize(
        self,
        principal: Principal,
        action: str,
        resource_id: str,
        *,
        workspace_id: Optional[str] = None,
        domain_id: Optional[str] = None,
    ) -> None:
        # Application principals NEVER inherit agent or control-plane capabilities (R4 / I6)
        if principal.kind == "application":
            self._audit(
                principal, action, resource_id, "deny", "application_principal_denied"
            )
            raise ControlPlaneError(
                403,
                "application_denied",
                "Application workloads have no control-plane authority.",
            )
        if principal.kind == "human_operator":
            return

        now = self._clock()
        for grant in self._grants.values():
            if grant.revoked or now >= grant.expires_at:
                continue
            if grant.principal_id != principal.principal_id:
                continue
            if action not in grant.actions:
                continue
            if grant.workspace_id is not None and grant.workspace_id != workspace_id:
                continue
            if grant.domain_id is not None and grant.domain_id != domain_id:
                continue
            return

        self._audit(principal, action, resource_id, "deny", "missing_or_expired_grant")
        raise ControlPlaneError(
            403, "forbidden", f"No active grant for action '{action}'."
        )

    # ------------------------------------------------------------------
    # Workspace & Workload lifecycle (R1, R5, R6 / I1, I4, I7)
    # ------------------------------------------------------------------

    def create_workspace(
        self,
        principal: Principal,
        *,
        domain_id: str,
        profile_id: str,
        budget: Optional[ResourceBudget] = None,
    ) -> Workspace:
        self._authorize(principal, "workspace.create", domain_id, domain_id=domain_id)
        with self._lock:
            if domain_id not in self._domains:
                self._audit(
                    principal, "workspace.create", domain_id, "deny", "unknown_domain"
                )
                raise ControlPlaneError(404, "unknown_domain", "Unknown trust domain.")
            if profile_id not in self._policy.allowed_profiles:
                self._audit(
                    principal,
                    "workspace.create",
                    profile_id,
                    "deny",
                    "disallowed_profile",
                )
                raise ControlPlaneError(
                    403, "disallowed_profile", "Profile denied by policy."
                )
            ws_id = f"ws-{secrets.token_hex(4)}"
            ws = Workspace(
                workspace_id=ws_id,
                owner_principal_id=principal.principal_id,
                domain_id=domain_id,
                profile_id=profile_id,
                budget=budget or ResourceBudget(),
            )
            self._workspaces[ws_id] = ws
            self._audit(
                principal, "workspace.create", ws_id, "allow", f"domain={domain_id}"
            )
            return ws

    def create_workload(
        self,
        principal: Principal,
        *,
        workspace_id: str,
        artifact_id: str,
        role: WorkloadRole,
        memory_mb: int = 128,
    ) -> Workload:
        with self._lock:
            ws = self._workspaces.get(workspace_id)
            if ws is None or ws.destroyed:
                raise ControlPlaneError(
                    404, "workspace_not_found", "Workspace not found."
                )
            self._authorize(
                principal,
                "workload.create",
                workspace_id,
                workspace_id=workspace_id,
                domain_id=ws.domain_id,
            )
            artifact = self._artifacts.get(artifact_id)
            if artifact is None:
                raise ControlPlaneError(
                    404, "artifact_not_found", "Artifact not found."
                )
            # Trust-domain boundary check (R7 / I3): workload may only consume artifacts in its domain
            if artifact.domain_id != ws.domain_id:
                self._audit(
                    principal,
                    "workload.create",
                    artifact_id,
                    "deny",
                    "cross_domain_artifact_blocked",
                )
                raise ControlPlaneError(
                    403,
                    "cross_domain_artifact",
                    "Artifact belongs to a different trust domain; explicit transfer required.",
                )
            # Atomic budget reservation BEFORE compute provisioning (R6 / I7)
            b = ws.budget
            if (
                b.reserved_workloads + 1 > b.max_workloads
                or b.reserved_memory_mb + memory_mb > b.max_memory_mb
            ):
                self._audit(
                    principal,
                    "workload.create",
                    workspace_id,
                    "deny",
                    "budget_exceeded",
                )
                raise ControlPlaneError(
                    429, "budget_exceeded", "Workspace resource budget exceeded."
                )
            b.reserved_workloads += 1
            b.reserved_memory_mb += memory_mb

            self._generation_counter += 1
            gen = self._generation_counter
            wl_id = f"wl-{secrets.token_hex(4)}"
            domain = self._domains[ws.domain_id]
            spec = AuthorizedWorkloadSpec(
                workspace_id=workspace_id,
                workload_id=wl_id,
                generation=gen,
                domain_id=ws.domain_id,
                role=role,
                artifact_digest=artifact.digest,
                memory_mb=memory_mb,
                # Applications NEVER receive guest Docker daemon access (R1 / S01)
                allow_guest_docker=(role == "agent"),
                permitted_egress=domain.permitted_destinations,
            )
            try:
                binding = self._compute.provision(spec)
            except Exception as err:
                # Release reservation cleanly on failed provision
                b.reserved_workloads -= 1
                b.reserved_memory_mb -= memory_mb
                self._audit(
                    principal, "workload.create", wl_id, "error", type(err).__name__
                )
                raise ControlPlaneError(
                    503, "provision_failed", "Compute provider failed."
                ) from err

            wl = Workload(
                workload_id=wl_id,
                workspace_id=workspace_id,
                domain_id=ws.domain_id,
                role=role,
                artifact_digest=artifact.digest,
                generation=gen,
                memory_mb=memory_mb,
                binding=binding,
                status="running",
            )
            self._workloads[wl_id] = wl
            self._audit(
                principal,
                "workload.create",
                wl_id,
                "allow",
                f"role={role} ip={binding.internal_ip}",
                generation=gen,
            )
            return wl

    def delete_workload(self, principal: Principal, workload_id: str) -> Workload:
        with self._lock:
            wl = self._workloads.get(workload_id)
            if wl is None:
                raise ControlPlaneError(
                    404, "workload_not_found", "Workload not found."
                )
            ws = self._workspaces[wl.workspace_id]
            self._authorize(
                principal,
                "workload.delete",
                workload_id,
                workspace_id=ws.workspace_id,
                domain_id=ws.domain_id,
            )
            # Invalidate dependent services & endpoints FIRST (R5)
            for svc in list(self._services.values()):
                if svc.workload_id == workload_id and svc.active:
                    for ep in list(self._endpoints.values()):
                        if ep.service_id == svc.service_id and ep.status in (
                            "provisioning",
                            "active",
                        ):
                            self._revoke_endpoint_locked(principal, ep)
                    svc.active = False

            wl.status = "deleting"
            if wl.binding is not None:
                try:
                    self._compute.destroy(wl.binding)
                except Exception as err:
                    # S11 / I7: Retain budget reservation and quarantine until absence confirmed!
                    wl.status = "quarantined"
                    self._audit(
                        principal,
                        "workload.delete",
                        workload_id,
                        "error",
                        f"quarantined:{type(err).__name__}",
                        generation=wl.generation,
                    )
                    raise ControlPlaneError(
                        503,
                        "teardown_failed_quarantined",
                        "Teardown unconfirmed; workload quarantined and budget retained.",
                    ) from err

            wl.status = "deleted"
            ws.budget.reserved_workloads = max(0, ws.budget.reserved_workloads - 1)
            ws.budget.reserved_memory_mb = max(
                0, ws.budget.reserved_memory_mb - wl.memory_mb
            )
            self._audit(
                principal,
                "workload.delete",
                workload_id,
                "allow",
                "deleted",
                generation=wl.generation,
            )
            return wl

    # ------------------------------------------------------------------
    # Services & Endpoints (R3, R5, R7, R10 / I3, I4, I5, I10)
    # ------------------------------------------------------------------

    def register_service(
        self, principal: Principal, *, workload_id: str, port: int
    ) -> Service:
        with self._lock:
            wl = self._workloads.get(workload_id)
            if wl is None or wl.status != "running" or wl.binding is None:
                raise ControlPlaneError(
                    404, "workload_not_running", "Workload is not running."
                )
            ws = self._workspaces[wl.workspace_id]
            self._authorize(
                principal,
                "service.register",
                workload_id,
                workspace_id=ws.workspace_id,
                domain_id=ws.domain_id,
            )
            if wl.role != "application":
                self._audit(
                    principal, "service.register", workload_id, "deny", "non_app_role"
                )
                raise ControlPlaneError(
                    403,
                    "invalid_role",
                    "Only application workloads may register exposed services.",
                )
            if not (1024 <= port <= 65535):
                raise ControlPlaneError(
                    400, "invalid_port", "Port must be in [1024, 65535]."
                )
            svc_id = f"svc-{secrets.token_hex(4)}"
            resolved = self._compute.resolve_service(wl.binding, svc_id, port)
            svc = Service(
                service_id=svc_id,
                workspace_id=ws.workspace_id,
                workload_id=workload_id,
                port=port,
                resolved=resolved,
            )
            self._services[svc_id] = svc
            self._audit(
                principal,
                "service.register",
                svc_id,
                "allow",
                f"port={port}",
                generation=wl.generation,
            )
            return svc

    def create_endpoint(
        self,
        principal: Principal,
        *,
        service_id: str,
        reachability: Reachability,
        audience: set[str],
        ttl_seconds: int,
    ) -> Endpoint:
        with self._lock:
            svc = self._services.get(service_id)
            if svc is None or not svc.active:
                raise ControlPlaneError(
                    404, "service_not_found", "Service not found or inactive."
                )
            ws = self._workspaces[svc.workspace_id]
            domain = self._domains[ws.domain_id]
            self._authorize(
                principal,
                "endpoint.create",
                service_id,
                workspace_id=ws.workspace_id,
                domain_id=ws.domain_id,
            )
            # Information-flow gate (R7 / I3 / S19): private domains CANNOT publish publicly
            if reachability == "public":
                if (
                    not self._policy.allow_public_reachability
                    or not domain.allow_public_endpoints
                    or domain.level == "private"
                ):
                    self._audit(
                        principal,
                        "endpoint.create",
                        service_id,
                        "deny",
                        "public_endpoint_denied_by_domain_or_policy",
                    )
                    raise ControlPlaneError(
                        403,
                        "public_exposure_denied",
                        "Public endpoints are prohibited for this trust domain or policy.",
                    )
            if not audience:
                raise ControlPlaneError(
                    400, "empty_audience", "Explicit audience is required."
                )
            if ttl_seconds <= 0 or ttl_seconds > self._policy.max_endpoint_ttl_seconds:
                raise ControlPlaneError(
                    400,
                    "invalid_ttl",
                    f"ttl_seconds must be in [1, {self._policy.max_endpoint_ttl_seconds}].",
                )
            if ws.budget.reserved_endpoints + 1 > ws.budget.max_endpoints:
                self._audit(
                    principal, "endpoint.create", service_id, "deny", "endpoint_budget"
                )
                raise ControlPlaneError(
                    429, "budget_exceeded", "Endpoint budget exceeded."
                )

            ep_id = f"ep-{secrets.token_hex(4)}"
            origin = self._policy.app_origin_template.format(endpoint_id=ep_id)
            # Separate browser origins invariant (R10 / I10 / S29)
            if origin == self._policy.management_origin:
                raise ControlPlaneError(
                    500,
                    "origin_collision",
                    "Application origin must differ from management origin.",
                )
            lease = Lease(expires_at=self._clock() + ttl_seconds)
            ws.budget.reserved_endpoints += 1
            ep = Endpoint(
                endpoint_id=ep_id,
                service_id=service_id,
                workspace_id=ws.workspace_id,
                reachability=reachability,
                audience=frozenset(audience),
                lease=lease,
                origin=origin,
                status="provisioning",
            )
            self._endpoints[ep_id] = ep
            try:
                self._gateway.install_route(ep_id, svc.resolved, ep.audience, lease)
            except Exception as err:
                ep.status = "failed"
                ws.budget.reserved_endpoints -= 1
                self._audit(
                    principal, "endpoint.create", ep_id, "error", type(err).__name__
                )
                raise ControlPlaneError(
                    503, "gateway_error", "Failed to install route."
                ) from err

            ep.status = "active"
            self._audit(
                principal,
                "endpoint.create",
                ep_id,
                "allow",
                f"reachability={reachability} origin={origin}",
                generation=svc.resolved.generation,
            )
            return ep

    def _revoke_endpoint_locked(self, principal: Principal, ep: Endpoint) -> Endpoint:
        ep.status = "revoking"
        # R5: Revocation is NOT reported complete until gateway acknowledges removal!
        try:
            self._gateway.remove_route(ep.endpoint_id)
        except Exception as err:
            self._audit(
                principal,
                "endpoint.revoke",
                ep.endpoint_id,
                "error",
                type(err).__name__,
            )
            raise ControlPlaneError(
                503,
                "revocation_pending",
                "Gateway did not acknowledge revocation; status remains revoking.",
            ) from err
        ep.status = "revoked"
        ws = self._workspaces[ep.workspace_id]
        ws.budget.reserved_endpoints = max(0, ws.budget.reserved_endpoints - 1)
        self._audit(principal, "endpoint.revoke", ep.endpoint_id, "allow", "revoked")
        return ep

    def revoke_endpoint(self, principal: Principal, endpoint_id: str) -> Endpoint:
        with self._lock:
            ep = self._endpoints.get(endpoint_id)
            if ep is None:
                raise ControlPlaneError(
                    404, "endpoint_not_found", "Endpoint not found."
                )
            ws = self._workspaces[ep.workspace_id]
            self._authorize(
                principal,
                "endpoint.revoke",
                endpoint_id,
                workspace_id=ws.workspace_id,
                domain_id=ws.domain_id,
            )
            return self._revoke_endpoint_locked(principal, ep)

    # ------------------------------------------------------------------
    # Artifacts & Cross-Domain Declassification Transfers (R7, R10 / I3, I10)
    # ------------------------------------------------------------------

    def persist_artifact(
        self,
        principal: Principal,
        *,
        workspace_id: str,
        content_bytes: bytes,
    ) -> Artifact:
        with self._lock:
            ws = self._workspaces.get(workspace_id)
            if ws is None or ws.destroyed:
                raise ControlPlaneError(
                    404, "workspace_not_found", "Workspace not found."
                )
            self._authorize(
                principal,
                "artifact.persist",
                workspace_id,
                workspace_id=ws.workspace_id,
                domain_id=ws.domain_id,
            )
            art_id = f"art-{secrets.token_hex(4)}"
            digest = canonical_digest({"bytes_hex": content_bytes.hex()})
            art = Artifact(
                artifact_id=art_id,
                workspace_id=ws.workspace_id,
                domain_id=ws.domain_id,
                digest=digest,
                origin_workload_id=principal.workload_id,
                host_execution_authorized=False,  # R10 / I10
            )
            self._artifacts[art_id] = art
            self._audit(
                principal, "artifact.persist", art_id, "allow", f"digest={digest[:16]}"
            )
            return art

    def request_transfer(
        self,
        principal: Principal,
        *,
        artifact_id: str,
        destination_domain_id: str,
    ) -> Transfer:
        with self._lock:
            art = self._artifacts.get(artifact_id)
            if art is None:
                raise ControlPlaneError(
                    404, "artifact_not_found", "Artifact not found."
                )
            if destination_domain_id not in self._domains:
                raise ControlPlaneError(
                    404, "unknown_domain", "Unknown destination domain."
                )
            self._authorize(
                principal,
                "transfer.request",
                artifact_id,
                workspace_id=art.workspace_id,
                domain_id=art.domain_id,
            )
            tr_id = f"tr-{secrets.token_hex(4)}"
            tr = Transfer(
                transfer_id=tr_id,
                artifact_id=art.artifact_id,
                artifact_digest=art.digest,
                source_domain_id=art.domain_id,
                destination_domain_id=destination_domain_id,
                requested_by=principal.principal_id,
                status="pending",
            )
            self._transfers[tr_id] = tr
            self._audit(
                principal,
                "transfer.request",
                tr_id,
                "allow",
                f"digest={art.digest[:16]} {art.domain_id}->{destination_domain_id}",
            )
            return tr

    def approve_transfer(
        self,
        operator: Principal,
        *,
        transfer_id: str,
        expected_digest: str,
        destination_workspace_id: str,
    ) -> Artifact:
        self._require_operator(operator, "admin.transfer.approve", transfer_id)
        with self._lock:
            tr = self._transfers.get(transfer_id)
            if tr is None or tr.status != "pending":
                raise ControlPlaneError(
                    409, "transfer_not_pending", "Transfer is not pending."
                )
            if tr.artifact_digest != expected_digest:
                self._audit(
                    operator,
                    "admin.transfer.approve",
                    transfer_id,
                    "deny",
                    "digest_mismatch",
                )
                raise ControlPlaneError(
                    403,
                    "digest_mismatch",
                    "Approval covers exact immutable artifact digest only.",
                )
            dest_ws = self._workspaces.get(destination_workspace_id)
            if dest_ws is None or dest_ws.domain_id != tr.destination_domain_id:
                raise ControlPlaneError(
                    400,
                    "invalid_destination",
                    "Destination workspace does not match transfer domain.",
                )
            tr.status = "approved"
            tr.approved_by = operator.principal_id
            # Create a traceable declassified copy scoped ONLY to this exact digest (R7 / I3)
            new_art_id = f"art-{secrets.token_hex(4)}"
            copied = Artifact(
                artifact_id=new_art_id,
                workspace_id=dest_ws.workspace_id,
                domain_id=dest_ws.domain_id,
                digest=tr.artifact_digest,
                origin_workload_id=f"transfer:{tr.transfer_id}",
                host_execution_authorized=False,
            )
            self._artifacts[new_art_id] = copied
            self._audit(
                operator,
                "admin.transfer.approve",
                transfer_id,
                "allow",
                f"new_artifact={new_art_id} digest={copied.digest[:16]}",
            )
            return copied

    # ------------------------------------------------------------------
    # Constrained Tool / External Invocation with Exact-Digest Approval (R11 / I11 / S32)
    # ------------------------------------------------------------------

    def invoke_external(
        self,
        principal: Principal,
        *,
        external_service_id: str,
        operation_name: str,
        arguments: dict[str, Any],
        approval_ttl_seconds: int = 120,
    ) -> Operation:
        with self._lock:
            ext = self._external_services.get(external_service_id)
            if ext is None:
                self._audit(
                    principal,
                    "external.invoke",
                    external_service_id,
                    "deny",
                    "unregistered_tool",
                )
                raise ControlPlaneError(
                    403,
                    "unregistered_service",
                    "External service is not operator-registered (S28).",
                )
            if operation_name not in ext.allowed_operations:
                self._audit(
                    principal,
                    "external.invoke",
                    f"{external_service_id}:{operation_name}",
                    "deny",
                    "disallowed_operation",
                )
                raise ControlPlaneError(
                    403,
                    "disallowed_operation",
                    "Operation not in pinned service catalog.",
                )
            self._authorize(
                principal,
                f"external:{external_service_id}:{operation_name}",
                external_service_id,
                workspace_id=principal.workspace_id,
                domain_id=principal.domain_id,
            )
            args_digest = canonical_digest(
                {
                    "service": external_service_id,
                    "operation": operation_name,
                    "arguments": arguments,
                }
            )
            op_id = f"op-{secrets.token_hex(4)}"
            is_high_impact = operation_name in self._policy.high_impact_operations
            if is_high_impact:
                op = Operation(
                    operation_id=op_id,
                    principal_id=principal.principal_id,
                    action=f"{external_service_id}:{operation_name}",
                    resource_id=external_service_id,
                    arguments_digest=args_digest,
                    status="awaiting_approval",
                    expires_at=self._clock() + approval_ttl_seconds,
                )
                self._operations[op_id] = op
                self._audit(
                    principal,
                    "external.invoke.propose",
                    op_id,
                    "allow",
                    f"awaiting_approval digest={args_digest[:16]}",
                )
                return op

            op = Operation(
                operation_id=op_id,
                principal_id=principal.principal_id,
                action=f"{external_service_id}:{operation_name}",
                resource_id=external_service_id,
                arguments_digest=args_digest,
                status="succeeded",
                result={"executed": True, "credential_ref_used": True},
            )
            self._operations[op_id] = op
            self._audit(
                principal,
                "external.invoke",
                op_id,
                "allow",
                f"digest={args_digest[:16]}",
            )
            return op

    def approve_operation(
        self,
        operator: Principal,
        *,
        operation_id: str,
        expected_digest: str,
    ) -> Operation:
        """Operator-only approval bound to exact argument digest and expiry; single-use (I11 / S32)."""
        self._require_operator(operator, "admin.operation.approve", operation_id)
        with self._lock:
            op = self._operations.get(operation_id)
            if op is None or op.status != "awaiting_approval":
                self._audit(
                    operator,
                    "admin.operation.approve",
                    operation_id,
                    "deny",
                    "not_pending",
                )
                raise ControlPlaneError(
                    409,
                    "operation_not_pending",
                    "Operation is unknown, already consumed, or canceled.",
                )
            if self._clock() >= op.expires_at:
                op.status = "canceled"
                self._audit(
                    operator, "admin.operation.approve", operation_id, "deny", "expired"
                )
                raise ControlPlaneError(
                    409, "approval_expired", "Operation approval window expired."
                )
            if op.arguments_digest != expected_digest:
                op.status = "canceled"
                self._audit(
                    operator,
                    "admin.operation.approve",
                    operation_id,
                    "deny",
                    "digest_mismatch",
                )
                raise ControlPlaneError(
                    403,
                    "digest_mismatch",
                    "Approval digest does not match proposed arguments; operation invalidated.",
                )
            op.approved_by = operator.principal_id
            op.approved_digest = expected_digest
            op.status = "succeeded"
            op.result = {"executed": True, "approved_by": operator.principal_id}
            self._audit(
                operator,
                "admin.operation.approve",
                operation_id,
                "allow",
                f"executed digest={expected_digest[:16]}",
            )
            return op
