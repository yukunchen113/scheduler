"""End-to-end Pydantic + gRPC tests through the decoupled Security Gateway (`GrpcDataPlaneServer`)."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import grpc
import pytest
from pydantic import ValidationError

from gateway_stack.control.grpc_proxy import GrpcDataPlaneServer, parse_grpc_peer_ip
from gateway_stack.control.server import PlatformState
from plex.server.app import AppServer
from plex.server.grpc_client import PlexGrpcClient
from plex.server.grpc_server import PlexGrpcServer
from plex.server.schemas import (
    DiffTaskRequest,
    GetDayRequest,
    SaveDayRequest,
    dump_json_bytes,
    load_json_bytes,
)

ADMIN_TOKEN = "platform-admin-grpc-test-token-0123456"
APP_AUTH_TOKEN = "plex-app-grpc-auth-token-0123456789"
SESSION_SECRET = "plex-app-grpc-session-secret-0123456789"
OWNER = "owner@example.com"


class _FakeClock:
    def __init__(self, start: float = 1_800_000_000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def grpc_gateway_env(tmp_path: Path):
    clock = _FakeClock()
    daily_dir = tmp_path / "daily"
    daily_dir.mkdir()
    kill_switch = tmp_path / "KILL_SWITCH"

    app_server = AppServer(
        ("127.0.0.1", 0),
        daily_dir=daily_dir,
        auth_token=APP_AUTH_TOKEN,
        session_secret=SESSION_SECRET,
        allowed_origins={"https://plex-ingress.tail.ts.net"},
        trust_proxy_user=True,
        allowed_users={OWNER},
        kill_switch_file=kill_switch,
    )
    plex_grpc = PlexGrpcServer("127.0.0.1:0", app_server)
    plex_grpc.start()

    state = PlatformState(
        admin_token=ADMIN_TOKEN,
        public_base_url="https://plex-ingress.tail.ts.net",
        state_file=tmp_path / "routes.json",
        audit_file=tmp_path / "audit.jsonl",
        kill_switch_file=kill_switch,
        clock=clock,
    )
    state.register_app(
        app_id="plex",
        upstream="http://plex-app:8081",
        grpc_upstream=f"http://plex-app:{plex_grpc.bound_port}",
        audience=[OWNER],
        ttl_seconds=300,
        is_default=True,
        registered_by=OWNER,
    )
    # Point upstream_host to loopback for in-process test
    state._apps["plex"].grpc_upstream_host = "127.0.0.1"

    gw_grpc = GrpcDataPlaneServer("127.0.0.1:0", state)
    gw_grpc.start()

    try:
        yield {
            "clock": clock,
            "state": state,
            "kill_switch": kill_switch,
            "gw_port": gw_grpc.bound_port,
            "plex_grpc_port": plex_grpc.bound_port,
        }
    finally:
        gw_grpc.stop(0.5)
        plex_grpc.stop(0.5)
        app_server.server_close()


def test_pydantic_schema_validation_and_peer_parsing():
    req = GetDayRequest(datestr="2026-12-30")
    assert load_json_bytes(GetDayRequest, dump_json_bytes(req)).datestr == "2026-12-30"

    with pytest.raises(ValidationError):
        GetDayRequest(datestr="../../etc/passwd")
    with pytest.raises(ValidationError):
        GetDayRequest(datestr="2026-02-30")
    with pytest.raises(ValidationError):
        DiffTaskRequest(datestr="2026-12-30", uuid="t/0", delta=500)
    with pytest.raises(ValidationError):
        SaveDayRequest(datestr="2026-12-30", raw="x" * 200_001)

    assert parse_grpc_peer_ip("ipv4:172.18.0.3:45123") == "172.18.0.3"
    assert parse_grpc_peer_ip("ipv6:[::1]:45123") == "::1"
    assert parse_grpc_peer_ip("ipv6:[::ffff:172.18.0.3]:45123") == "172.18.0.3"


def test_plex_grpc_unary_rpcs_through_gateway(grpc_gateway_env):
    gw_port = grpc_gateway_env["gw_port"]
    with PlexGrpcClient(
        f"127.0.0.1:{gw_port}",
        tls=False,
        extra_metadata=[("x-platform-user", OWNER)],
    ) as client:
        h = client.health()
        assert h.status == "ok"
        assert h.grpc_enabled is True

        # Save, list, get, diff, and annotate a day via typed Pydantic gRPC RPCs
        sample = "focus work |work/0| [30]\n-------------\n"
        saved = client.save_day("2026-12-30", sample, process=True)
        assert saved.exists is True
        assert saved.datestr == "2026-12-30"
        assert len(saved.taskgroups) == 1
        task = saved.taskgroups[0].tasks[0]
        assert task.name == "focus work"
        assert task.uuid is not None

        days = client.list_days()
        assert days.days == ["2026-12-30"]

        fetched = client.get_day("2026-12-30")
        assert fetched.raw == saved.raw

        diffed = client.diff_task("2026-12-30", task.uuid, delta=15, field="end_diff")
        assert diffed.taskgroups[0].tasks[0].end_diff == 15

        noted = client.add_note(
            "2026-12-30", task.uuid, "shipped grpc gateway", mode="replace"
        )
        assert any(
            "shipped grpc gateway" in n for n in noted.taskgroups[0].tasks[0].notes
        )


def test_plex_grpc_server_streaming_watch_day_and_live_revocation(grpc_gateway_env):
    gw_port = grpc_gateway_env["gw_port"]
    state: PlatformState = grpc_gateway_env["state"]

    events = []
    stream_err: list[grpc.RpcError] = []
    got_snapshot = threading.Event()
    got_update = threading.Event()

    def _watch():
        with PlexGrpcClient(
            f"127.0.0.1:{gw_port}",
            tls=False,
            extra_metadata=[("x-platform-user", OWNER)],
        ) as cli:
            try:
                for ev in cli.watch_day("2026-12-31", poll_interval_seconds=0.05):
                    events.append(ev)
                    if ev.event == "snapshot":
                        got_snapshot.set()
                    elif ev.event == "updated":
                        got_update.set()
            except grpc.RpcError as err:
                stream_err.append(err)

    t = threading.Thread(target=_watch, daemon=True)
    t.start()
    assert got_snapshot.wait(timeout=3.0)
    assert events[0].event == "snapshot"
    assert events[0].day.exists is False

    # Mutate day through gateway -> WatchDay pushes live "updated" event immediately
    with PlexGrpcClient(
        f"127.0.0.1:{gw_port}",
        tls=False,
        extra_metadata=[("x-platform-user", OWNER)],
    ) as writer:
        writer.save_day("2026-12-31", "new task |t/0| [20]\n-------------\n")

    assert got_update.wait(timeout=3.0)
    assert events[-1].event == "updated"
    assert events[-1].day.exists is True

    # Revoking the app mid-stream must terminate the open gRPC stream within <= 1.2s (I5/S17)
    t0 = time.monotonic()
    state.revoke_app("plex")
    t.join(timeout=2.0)
    elapsed = time.monotonic() - t0

    assert not t.is_alive()
    assert elapsed < 1.2
    assert len(stream_err) == 1
    assert stream_err[0].code() == grpc.StatusCode.PERMISSION_DENIED


def test_grpc_gateway_security_negative_gates(grpc_gateway_env, tmp_path: Path):
    gw_port = grpc_gateway_env["gw_port"]
    state: PlatformState = grpc_gateway_env["state"]
    clock: _FakeClock = grpc_gateway_env["clock"]
    kill_switch: Path = grpc_gateway_env["kill_switch"]

    # 1. SSRF grpc_upstream rejected at registration
    with pytest.raises(ValueError):
        state.register_app(
            app_id="bad",
            upstream="http://good-app:8081",
            grpc_upstream="http://169.254.169.254:50051",
            audience=[OWNER],
            ttl_seconds=60,
            is_default=False,
            registered_by=OWNER,
        )

    # 2. Missing / unauthorized x-platform-user denied (PERMISSION_DENIED)
    with PlexGrpcClient(f"127.0.0.1:{gw_port}", tls=False) as unauth:
        with pytest.raises(grpc.RpcError) as exc:
            unauth.list_days()
        assert exc.value.code() == grpc.StatusCode.PERMISSION_DENIED

    with PlexGrpcClient(
        f"127.0.0.1:{gw_port}",
        tls=False,
        extra_metadata=[("x-platform-user", "outsider@example.com")],
    ) as outsider:
        with pytest.raises(grpc.RpcError) as exc:
            outsider.list_days()
        assert exc.value.code() == grpc.StatusCode.PERMISSION_DENIED

    # 3. Kill switch blocks gRPC immediately (UNAVAILABLE)
    kill_switch.write_text("off", encoding="utf-8")
    with PlexGrpcClient(
        f"127.0.0.1:{gw_port}",
        tls=False,
        extra_metadata=[("x-platform-user", OWNER)],
    ) as cli:
        with pytest.raises(grpc.RpcError) as exc:
            cli.list_days()
        assert exc.value.code() == grpc.StatusCode.UNAVAILABLE
    kill_switch.unlink()

    # 4. Expired lease blocks gRPC (PERMISSION_DENIED)
    clock.advance(301)
    with PlexGrpcClient(
        f"127.0.0.1:{gw_port}",
        tls=False,
        extra_metadata=[("x-platform-user", OWNER)],
    ) as cli:
        with pytest.raises(grpc.RpcError) as exc:
            cli.list_days()
        assert exc.value.code() == grpc.StatusCode.PERMISSION_DENIED

    # 5. Trusted edge host rejects untrusted lateral container peers
    strict_state = PlatformState(
        admin_token=ADMIN_TOKEN,
        trusted_edge_host="nonexistent-edge.invalid",
        allow_loopback_edge=False,
    )
    strict_gw = GrpcDataPlaneServer("127.0.0.1:0", strict_state)
    strict_gw.start()
    try:
        with PlexGrpcClient(
            f"127.0.0.1:{strict_gw.bound_port}",
            tls=False,
            extra_metadata=[("x-platform-user", OWNER)],
        ) as lateral:
            with pytest.raises(grpc.RpcError) as exc:
                lateral.health()
            assert exc.value.code() == grpc.StatusCode.PERMISSION_DENIED
    finally:
        strict_gw.stop(0.5)
