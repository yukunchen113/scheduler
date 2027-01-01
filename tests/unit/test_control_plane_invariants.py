"""Adversarial invariant falsification tests for Phase 3 Control Plane (I1-I11)."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from plex.control_plane import (
    ControlPlaneError,
    ExternalService,
    Grant,
    InMemoryComputeProvider,
    InMemoryIngressGateway,
    Policy,
    Principal,
    ResourceBudget,
    SecurityControlPlane,
    TrustDomain,
)


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def env():
    clock = FakeClock()
    compute = InMemoryComputeProvider()
    gateway = InMemoryIngressGateway(compute, clock=clock)
    policy = Policy(version="v1", allow_public_reachability=True)
    cp = SecurityControlPlane(
        policy=policy, compute=compute, gateway=gateway, clock=clock
    )

    operator = Principal(principal_id="human-1", kind="human_operator")
    agent = Principal(principal_id="agent-1", kind="agent", domain_id="dom-priv")
    app_principal = Principal(
        principal_id="app-1", kind="application", domain_id="dom-priv"
    )

    cp.register_trust_domain(
        operator,
        TrustDomain(domain_id="dom-pub", level="public", allow_public_endpoints=True),
    )
    cp.register_trust_domain(
        operator,
        TrustDomain(
            domain_id="dom-priv", level="private", allow_public_endpoints=False
        ),
    )
    cp.register_external_service(
        operator,
        ExternalService(
            service_id="gcal",
            allowed_operations=frozenset({"calendar.read", "calendar.commit"}),
            credential_ref="vault://gcal-oauth",
        ),
    )
    return {
        "clock": clock,
        "compute": compute,
        "gateway": gateway,
        "cp": cp,
        "operator": operator,
        "agent": agent,
        "app": app_principal,
    }


def test_i1_and_i2_workloads_cannot_expand_authority_or_use_expired_grants(env):
    cp: SecurityControlPlane = env["cp"]
    clock: FakeClock = env["clock"]
    operator: Principal = env["operator"]
    agent: Principal = env["agent"]

    # I1: Agent cannot update policy or grant itself authority
    with pytest.raises(ControlPlaneError) as err:
        cp.update_policy(agent, Policy(version="pwned"))
    assert err.value.code == "operator_required"

    with pytest.raises(ControlPlaneError) as err:
        cp.create_grant(
            agent,
            Grant(
                grant_id="g-self",
                principal_id=agent.principal_id,
                actions=frozenset({"workspace.create"}),
            ),
        )
    assert err.value.code == "operator_required"

    # I2: Scoped grant works until expiry or revocation
    cp.create_grant(
        operator,
        Grant(
            grant_id="g-1",
            principal_id=agent.principal_id,
            actions=frozenset({"workspace.create"}),
            domain_id="dom-priv",
            expires_at=clock() + 60,
        ),
    )
    ws = cp.create_workspace(
        agent, domain_id="dom-priv", profile_id="restricted-microvm"
    )
    assert ws.domain_id == "dom-priv"

    # Cross-domain workspace creation denied
    with pytest.raises(ControlPlaneError) as err:
        cp.create_workspace(agent, domain_id="dom-pub", profile_id="restricted-microvm")
    assert err.value.code == "forbidden"

    # After clock expiry, grant is rejected
    clock.advance(61)
    with pytest.raises(ControlPlaneError) as err:
        cp.create_workspace(
            agent, domain_id="dom-priv", profile_id="restricted-microvm"
        )
    assert err.value.code == "forbidden"


def test_i3_and_i10_private_domain_cannot_publish_public_and_transfers_are_digest_bound(
    env,
):
    cp: SecurityControlPlane = env["cp"]
    operator: Principal = env["operator"]
    agent: Principal = env["agent"]

    priv_ws = cp.create_workspace(
        operator, domain_id="dom-priv", profile_id="restricted-microvm"
    )
    pub_ws = cp.create_workspace(
        operator, domain_id="dom-pub", profile_id="restricted-microvm"
    )
    priv_art = cp.persist_artifact(
        operator, workspace_id=priv_ws.workspace_id, content_bytes=b"app-v1"
    )
    # I10: Persisted artifacts never auto-authorize host execution
    assert priv_art.host_execution_authorized is False

    # Even with an endpoint.create grant, private domain CANNOT publish publicly (I3 / R7)
    cp.create_grant(
        operator,
        Grant(
            grant_id="g-ep",
            principal_id=agent.principal_id,
            actions=frozenset(
                {
                    "workload.create",
                    "service.register",
                    "endpoint.create",
                    "transfer.request",
                }
            ),
            workspace_id=priv_ws.workspace_id,
            domain_id="dom-priv",
        ),
    )
    wl = cp.create_workload(
        agent,
        workspace_id=priv_ws.workspace_id,
        artifact_id=priv_art.artifact_id,
        role="application",
    )
    svc = cp.register_service(agent, workload_id=wl.workload_id, port=8080)
    with pytest.raises(ControlPlaneError) as err:
        cp.create_endpoint(
            agent,
            service_id=svc.service_id,
            reachability="public",
            audience={"anyone"},
            ttl_seconds=60,
        )
    assert err.value.code == "public_exposure_denied"

    # Tailnet endpoint succeeds and gets a distinct browser origin from management (I10 / S29)
    ep = cp.create_endpoint(
        agent,
        service_id=svc.service_id,
        reachability="tailnet",
        audience={"human-1"},
        ttl_seconds=60,
    )
    assert ep.origin != cp.policy.management_origin

    # Public workspace CANNOT directly consume private artifact (I3)
    with pytest.raises(ControlPlaneError) as err:
        cp.create_workload(
            operator,
            workspace_id=pub_ws.workspace_id,
            artifact_id=priv_art.artifact_id,
            role="application",
        )
    assert err.value.code == "cross_domain_artifact"

    # Explicit operator declassification covers ONLY the exact immutable digest (I3)
    tr = cp.request_transfer(
        agent, artifact_id=priv_art.artifact_id, destination_domain_id="dom-pub"
    )
    with pytest.raises(ControlPlaneError) as err:
        cp.approve_transfer(
            agent,
            transfer_id=tr.transfer_id,
            expected_digest=priv_art.digest,
            destination_workspace_id=pub_ws.workspace_id,
        )
    assert err.value.code == "operator_required"

    with pytest.raises(ControlPlaneError) as err:
        cp.approve_transfer(
            operator,
            transfer_id=tr.transfer_id,
            expected_digest="0" * 64,
            destination_workspace_id=pub_ws.workspace_id,
        )
    assert err.value.code == "digest_mismatch"

    declassified = cp.approve_transfer(
        operator,
        transfer_id=tr.transfer_id,
        expected_digest=priv_art.digest,
        destination_workspace_id=pub_ws.workspace_id,
    )
    assert declassified.domain_id == "dom-pub"
    assert declassified.digest == priv_art.digest
    assert declassified.host_execution_authorized is False


def test_i4_i5_i9_generation_fencing_ip_reuse_stream_expiry_and_fail_closed(env):
    cp: SecurityControlPlane = env["cp"]
    clock: FakeClock = env["clock"]
    compute: InMemoryComputeProvider = env["compute"]
    gateway: InMemoryIngressGateway = env["gateway"]
    operator: Principal = env["operator"]

    ws = cp.create_workspace(
        operator, domain_id="dom-priv", profile_id="restricted-microvm"
    )
    art = cp.persist_artifact(
        operator, workspace_id=ws.workspace_id, content_bytes=b"app"
    )
    wl1 = cp.create_workload(
        operator,
        workspace_id=ws.workspace_id,
        artifact_id=art.artifact_id,
        role="application",
    )
    old_ip = wl1.binding.internal_ip  # type: ignore[union-attr]
    svc1 = cp.register_service(operator, workload_id=wl1.workload_id, port=8080)
    ep1 = cp.create_endpoint(
        operator,
        service_id=svc1.service_id,
        reachability="tailnet",
        audience={"human-1"},
        ttl_seconds=60,
    )

    # Open a stream on ep1 as authorized owner; unauthorized user denied
    ok, _ = gateway.forward_request(ep1.endpoint_id, "stranger")
    assert not ok
    ok, _ = gateway.forward_request(ep1.endpoint_id, "human-1", stream_id="stream-1")
    assert ok and gateway.is_stream_open("stream-1")

    # I5 & I9: Gateway independently expires lease & cuts open stream WITHOUT controller involvement
    clock.advance(61)
    assert not gateway.is_stream_open("stream-1")
    ok, reason = gateway.forward_request(ep1.endpoint_id, "human-1")
    assert not ok and reason == "lease_expired"

    # Re-create active endpoint with fresh lease, then simulate IP reuse after provider crash/destroy (I4)
    ep2 = cp.create_endpoint(
        operator,
        service_id=svc1.service_id,
        reachability="tailnet",
        audience={"human-1"},
        ttl_seconds=60,
    )
    ok, _ = gateway.forward_request(ep2.endpoint_id, "human-1", stream_id="stream-2")
    assert ok and gateway.is_stream_open("stream-2")

    # Simulate out-of-band destroy + new workload reusing the exact same IP!
    compute.destroy(wl1.binding)  # type: ignore[arg-type]
    wl2 = cp.create_workload(
        operator,
        workspace_id=ws.workspace_id,
        artifact_id=art.artifact_id,
        role="application",
    )
    assert wl2.binding.internal_ip == old_ip  # type: ignore[union-attr]
    assert wl2.generation > wl1.generation

    # I4: Stale route ep2 MUST NOT route to wl2 despite identical IP!
    assert not gateway.is_stream_open("stream-2")
    ok, reason = gateway.forward_request(ep2.endpoint_id, "human-1")
    assert not ok and reason == "generation_mismatch"

    # R5: Revocation is NOT reported complete if gateway fails to acknowledge
    gateway.fail_remove = True
    with pytest.raises(ControlPlaneError) as err:
        cp.revoke_endpoint(operator, ep2.endpoint_id)
    assert err.value.code == "revocation_pending"
    assert ep2.status == "revoking"
    gateway.fail_remove = False
    cp.revoke_endpoint(operator, ep2.endpoint_id)
    assert ep2.status == "revoked"


def test_i6_i7_i8_application_isolation_concurrent_budgets_and_quarantine(env):
    cp: SecurityControlPlane = env["cp"]
    compute: InMemoryComputeProvider = env["compute"]
    operator: Principal = env["operator"]
    app_principal: Principal = env["app"]

    # I6: Compromised application principal cannot invoke control-plane or external actions
    ws = cp.create_workspace(
        operator,
        domain_id="dom-priv",
        profile_id="restricted-microvm",
        budget=ResourceBudget(max_workloads=2, max_memory_mb=256),
    )
    art = cp.persist_artifact(
        operator, workspace_id=ws.workspace_id, content_bytes=b"app"
    )
    with pytest.raises(ControlPlaneError) as err:
        cp.create_workload(
            app_principal,
            workspace_id=ws.workspace_id,
            artifact_id=art.artifact_id,
            role="application",
        )
    assert err.value.code == "application_denied"

    # I7: Concurrent individually valid requests cannot exceed aggregate budget
    barrier = threading.Barrier(5)

    def try_spawn(_: int) -> bool:
        barrier.wait()
        try:
            cp.create_workload(
                operator,
                workspace_id=ws.workspace_id,
                artifact_id=art.artifact_id,
                role="application",
                memory_mb=128,
            )
            return True
        except ControlPlaneError:
            return False

    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(try_spawn, range(5)))
    assert sum(results) == 2
    assert ws.budget.reserved_workloads == 2
    assert ws.budget.reserved_memory_mb == 256

    # S11 / I7: Failed teardown quarantines workload and retains budget until absence confirmed
    wl_id = next(iter(cp._workloads))
    compute.fail_destroy = True
    with pytest.raises(ControlPlaneError) as err:
        cp.delete_workload(operator, wl_id)
    assert err.value.code == "teardown_failed_quarantined"
    assert ws.budget.reserved_workloads == 2

    # I8: Authoritative audit log captured decisions and is immutable snapshot
    assert len(cp.audit_log) > 0
    assert any(
        ev.decision == "deny" and ev.detail == "application_principal_denied"
        for ev in cp.audit_log
    )


def test_i11_high_impact_approval_digest_replay_expiry_and_tool_catalog(env):
    cp: SecurityControlPlane = env["cp"]
    clock: FakeClock = env["clock"]
    operator: Principal = env["operator"]
    agent: Principal = env["agent"]

    # S28: Unregistered tool or disallowed operation denied
    with pytest.raises(ControlPlaneError) as err:
        cp.invoke_external(
            agent,
            external_service_id="shell",
            operation_name="exec",
            arguments={"cmd": "id"},
        )
    assert err.value.code == "unregistered_service"

    cp.create_grant(
        operator,
        Grant(
            grant_id="g-cal",
            principal_id=agent.principal_id,
            actions=frozenset({"external:gcal:calendar.commit"}),
            domain_id="dom-priv",
        ),
    )

    # I11 / S32: High-impact operation pauses in awaiting_approval with exact argument digest
    op = cp.invoke_external(
        agent,
        external_service_id="gcal",
        operation_name="calendar.commit",
        arguments={"date": "2027-01-01", "count": 5},
        approval_ttl_seconds=60,
    )
    assert op.status == "awaiting_approval"

    # Agent cannot approve its own operation
    with pytest.raises(ControlPlaneError) as err:
        cp.approve_operation(
            agent, operation_id=op.operation_id, expected_digest=op.arguments_digest
        )
    assert err.value.code == "operator_required"

    # Altered argument digest invalidates operation
    with pytest.raises(ControlPlaneError) as err:
        cp.approve_operation(
            operator, operation_id=op.operation_id, expected_digest="f" * 64
        )
    assert err.value.code == "digest_mismatch"
    assert op.status == "canceled"

    # Replay of invalidated operation denied
    with pytest.raises(ControlPlaneError) as err:
        cp.approve_operation(
            operator, operation_id=op.operation_id, expected_digest=op.arguments_digest
        )
    assert err.value.code == "operation_not_pending"

    # Expired approval window denied
    op2 = cp.invoke_external(
        agent,
        external_service_id="gcal",
        operation_name="calendar.commit",
        arguments={"date": "2027-01-02", "count": 2},
        approval_ttl_seconds=30,
    )
    clock.advance(31)
    with pytest.raises(ControlPlaneError) as err:
        cp.approve_operation(
            operator,
            operation_id=op2.operation_id,
            expected_digest=op2.arguments_digest,
        )
    assert err.value.code == "approval_expired"

    # Exact operator approval within TTL succeeds once, replay fails
    op3 = cp.invoke_external(
        agent,
        external_service_id="gcal",
        operation_name="calendar.commit",
        arguments={"date": "2027-01-03", "count": 3},
        approval_ttl_seconds=60,
    )
    done = cp.approve_operation(
        operator, operation_id=op3.operation_id, expected_digest=op3.arguments_digest
    )
    assert done.status == "succeeded"
    with pytest.raises(ControlPlaneError) as err:
        cp.approve_operation(
            operator,
            operation_id=op3.operation_id,
            expected_digest=op3.arguments_digest,
        )
    assert err.value.code == "operation_not_pending"


def test_sbx_compute_provider_fail_closed_posture_and_mountless_create():
    import subprocess

    from plex.control_plane import AuthorizedWorkloadSpec, SbxComputeProvider

    spec = AuthorizedWorkloadSpec(
        workspace_id="ws-1",
        workload_id="wl-1",
        generation=1,
        domain_id="dom-pub",
        role="agent",
        artifact_digest="a" * 64,
        memory_mb=128,
        allow_guest_docker=True,
        permitted_egress=frozenset(),
    )

    # S27: Old sbx version (< 0.55.0) MUST fail closed
    def old_ver_runner(cmd):
        return subprocess.CompletedProcess(
            cmd, 0, stdout="sbx version v0.54.9\n", stderr=""
        )

    with pytest.raises(RuntimeError, match="S27 gate failed"):
        SbxComputeProvider(runner=old_ver_runner).provision(spec)

    # S24: Enabled SSH agent forwarding MUST fail closed
    def ssh_on_runner(cmd):
        if cmd[1] == "version":
            return subprocess.CompletedProcess(
                cmd, 0, stdout="sbx version v0.57.0\n", stderr=""
            )
        if cmd[1:4] == ["settings", "get", "ssh.agentForwardingEnabled"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="false\n", stderr="")

    with pytest.raises(RuntimeError, match="S24 gate failed"):
        SbxComputeProvider(runner=ssh_on_runner).provision(spec)

    # S09: Disabled kit.requireSignature MUST fail closed
    def unsigned_kit_runner(cmd):
        if cmd[1] == "version":
            return subprocess.CompletedProcess(
                cmd, 0, stdout="sbx version v0.57.0\n", stderr=""
            )
        if cmd[1:3] == ["settings", "get"]:
            val = "off" if cmd[3] == "skills.defaultMode" else "false"
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{val}\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    with pytest.raises(RuntimeError, match="kit.requireSignature"):
        SbxComputeProvider(runner=unsigned_kit_runner).provision(spec)

    # Hardened posture passes and issues strictly mountless --skills=off create
    recorded: list[list[str]] = []

    def hardened_runner(cmd):
        recorded.append(list(cmd))
        if cmd[1] == "version":
            return subprocess.CompletedProcess(
                cmd, 0, stdout="sbx version v0.57.0\n", stderr=""
            )
        if cmd[1:3] == ["settings", "get"]:
            expected_map = {
                "ssh.agentForwardingEnabled": "false",
                "skills.defaultMode": "off",
                "browser.enabled": "false",
                "kit.requireSignature": "true",
                "kit.allowLocalKits": "false",
            }
            val = expected_map.get(cmd[3], "false")
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{val}\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    provider = SbxComputeProvider(runner=hardened_runner)
    binding = provider.provision(spec)
    assert binding.provider_runtime_id == "plex-wl-1-g1"
    create_cmd = next(c for c in recorded if c[1] == "create")
    assert create_cmd == [
        "sbx",
        "create",
        "--name",
        "plex-wl-1-g1",
        "--skills=off",
        "shell",
    ]
    assert provider.inspect(binding)
    provider.destroy(binding)
    assert not provider.inspect(binding)
