"""Core domain entities and supporting records (Section 3 of Secure Agent Execution Environment)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

PrincipalKind = Literal["human_operator", "agent", "application", "builder"]
DomainLevel = Literal["public", "private"]
WorkloadRole = Literal["agent", "builder", "application"]
Reachability = Literal["tailnet", "public"]
EndpointStatus = Literal[
    "provisioning", "active", "revoking", "revoked", "expired", "failed"
]
OperationStatus = Literal[
    "pending", "awaiting_approval", "running", "succeeded", "failed", "canceled"
]


def canonical_digest(payload: Any) -> str:
    """Deterministic SHA-256 hex digest over canonical JSON."""
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class Principal:
    """Authenticated caller identity derived exclusively by the control plane (I2)."""

    principal_id: str
    kind: PrincipalKind
    workspace_id: Optional[str] = None
    domain_id: Optional[str] = None
    workload_id: Optional[str] = None


@dataclass(frozen=True)
class TrustDomain:
    """Information-flow boundary and permitted exposure / destinations (R7 / I3)."""

    domain_id: str
    level: DomainLevel
    allow_public_endpoints: bool = False
    permitted_destinations: frozenset[str] = frozenset()


@dataclass
class ResourceBudget:
    """Aggregate resource limits with atomic reservations (R6 / I7)."""

    max_workloads: int = 2
    max_endpoints: int = 2
    max_memory_mb: int = 512
    reserved_workloads: int = 0
    reserved_endpoints: int = 0
    reserved_memory_mb: int = 0


@dataclass
class Workspace:
    workspace_id: str
    owner_principal_id: str
    domain_id: str
    profile_id: str
    budget: ResourceBudget
    destroyed: bool = False


@dataclass(frozen=True)
class Artifact:
    """Immutable digest-bound artifact with provenance and source domain (R7/R10/I3/I10)."""

    artifact_id: str
    workspace_id: str
    domain_id: str
    digest: str
    origin_workload_id: Optional[str] = None
    host_execution_authorized: bool = False  # Never auto-authorized (R10 / I10)


@dataclass
class Transfer:
    """Explicit declassification of an exact immutable artifact digest across domains (R7 / I3)."""

    transfer_id: str
    artifact_id: str
    artifact_digest: str
    source_domain_id: str
    destination_domain_id: str
    requested_by: str
    status: Literal["pending", "approved", "denied"] = "pending"
    approved_by: Optional[str] = None


@dataclass(frozen=True)
class AuthorizedWorkloadSpec:
    """Typed spec produced exclusively by the trusted control plane (never raw Docker flags, R1/I1)."""

    workspace_id: str
    workload_id: str
    generation: int
    domain_id: str
    role: WorkloadRole
    artifact_digest: str
    memory_mb: int
    allow_guest_docker: bool
    permitted_egress: frozenset[str]


@dataclass(frozen=True)
class RuntimeBinding:
    """Provider-owned runtime identity + generation binding (never caller-chosen IP, I4)."""

    provider_runtime_id: str
    workload_id: str
    generation: int
    internal_ip: str


@dataclass(frozen=True)
class ResolvedService:
    """Generation-bound listener target returned by trusted compute provider (R3 / I4)."""

    service_id: str
    workload_id: str
    generation: int
    internal_ip: str
    port: int


@dataclass
class Workload:
    workload_id: str
    workspace_id: str
    domain_id: str
    role: WorkloadRole
    artifact_digest: str
    generation: int
    memory_mb: int
    binding: Optional[RuntimeBinding] = None
    status: Literal[
        "provisioning", "running", "deleting", "deleted", "quarantined"
    ] = "provisioning"


@dataclass
class Service:
    service_id: str
    workspace_id: str
    workload_id: str
    port: int
    resolved: ResolvedService
    active: bool = True


@dataclass(frozen=True)
class Lease:
    expires_at: float


@dataclass
class Endpoint:
    endpoint_id: str
    service_id: str
    workspace_id: str
    reachability: Reachability
    audience: frozenset[str]
    lease: Lease
    origin: str  # Strictly distinct from operator management origin (R10 / I10 / S29)
    status: EndpointStatus = "provisioning"


@dataclass
class Grant:
    """Revocable scoped authority for a principal (I2)."""

    grant_id: str
    principal_id: str
    actions: frozenset[str]
    workspace_id: Optional[str] = None
    domain_id: Optional[str] = None
    expires_at: float = float("inf")
    revoked: bool = False


@dataclass(frozen=True)
class Policy:
    """Operator-owned, versioned policy governing allowed profiles, leases, and actions (I1)."""

    version: str
    allowed_profiles: frozenset[str] = frozenset({"restricted-microvm"})
    max_endpoint_ttl_seconds: int = 3600
    allow_public_reachability: bool = False
    management_origin: str = "https://admin.plex.internal"
    app_origin_template: str = "https://{endpoint_id}.apps.plex.internal"
    high_impact_operations: frozenset[str] = frozenset(
        {"calendar.commit", "git.push", "deploy.public"}
    )


@dataclass(frozen=True)
class ExternalService:
    """Operator-registered integration with pinned operations and external credential ref (R4/S21/S28)."""

    service_id: str
    allowed_operations: frozenset[str]
    credential_ref: str  # Held strictly outside workloads (I6)


@dataclass
class Operation:
    """Idempotent async mutation / high-impact approval record (R11 / I11 / S32)."""

    operation_id: str
    principal_id: str
    action: str
    resource_id: str
    arguments_digest: str
    status: OperationStatus = "pending"
    expires_at: float = float("inf")
    approved_by: Optional[str] = None
    approved_digest: Optional[str] = None
    result: Optional[dict[str, Any]] = None
    error: Optional[str] = None


@dataclass(frozen=True)
class AuditEvent:
    """Immutable authoritative audit record (R9 / I8 / S10)."""

    ts: float
    principal_id: str
    policy_version: str
    action: str
    resource_id: str
    decision: Literal["allow", "deny", "error"]
    detail: str
    generation: Optional[int] = None
