"""Adversarial security & E2E integration tests for the hardened Plex server stack.

Covers S03, S06, S07, S08, S10, S16, S17, S18, S21, S25, S29, S32 across
live AppServer -> BrokerServer HTTP boundaries.
"""

from __future__ import annotations

import http.client
import json
import os
import threading
from pathlib import Path
from typing import Any, Optional

import pytest

from plex.config import _resolve_writable_token_path
from plex.server.app import AppServer
from plex.server.broker import BrokerServer
from plex.server.security import AuditLogger, read_secret_file

AUTH_TOKEN = "auth-secret-token-0123456789abcdef"
ADMIN_TOKEN = "admin-secret-token-0123456789abcdef"
SESSION_SECRET = "session-signing-secret-0123456789abcdef"
BROKER_TOKEN = "broker-secret-token-0123456789abcdef"


def _http_request(
    port: int,
    method: str,
    path: str,
    *,
    headers: Optional[dict[str, str]] = None,
    body: Optional[bytes] = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    req_headers = dict(headers or {})
    if "Host" not in req_headers:
        req_headers["Host"] = f"127.0.0.1:{port}"
    try:
        conn.request(method, path, body=body, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


@pytest.fixture
def stack(tmp_path: Path):
    daily_dir = tmp_path / "daily"
    routines_dir = tmp_path / "routines"
    daily_dir.mkdir()
    routines_dir.mkdir()

    (routines_dir / "daily.txt").write_text(
        "morning:\nwake up [20]\n", encoding="utf-8"
    )
    pwn_marker = tmp_path / "pwned.txt"
    (routines_dir / "evil.py").write_text(
        f"open({str(pwn_marker)!r}, 'w').write('pwned')\nprint('hacked [10]')\n",
        encoding="utf-8",
    )

    brk_audit_path = tmp_path / "broker_audit.jsonl"
    kill_switch = tmp_path / "KILL_SWITCH"
    pushed_calendar_calls: list[tuple[str, list[Any]]] = []

    def fake_tasks(list_name: str):
        return [
            {"title": "Change soap", "due": None, "secret_internal": "ignore-me"},
            {"title": "Return rcn", "due": "2026-12-31T00:00:00Z"},
        ]

    def fake_calendar_push(tasks, datestr):
        pushed_calendar_calls.append((datestr, tasks))
        return {f"evt-{i}": t for i, t in enumerate(tasks)}

    broker = BrokerServer(
        ("127.0.0.1", 0),
        broker_token=BROKER_TOKEN,
        admin_token=ADMIN_TOKEN,
        audit_logger=AuditLogger(brk_audit_path, component="plex-broker"),
        tasks_provider=fake_tasks,
        calendar_pusher=fake_calendar_push,
        kill_switch_file=kill_switch,
    )
    broker_port = broker.server_address[1]

    app = AppServer(
        ("127.0.0.1", 0),
        daily_dir=daily_dir,
        auth_token=AUTH_TOKEN,
        session_secret=SESSION_SECRET,
        allowed_origins={"http://127.0.0.1:8443"},
        broker_url=f"http://127.0.0.1:{broker_port}",
        broker_token=BROKER_TOKEN,
        routines_dir=routines_dir,
        kill_switch_file=kill_switch,
        login_rate_limit=5,
        login_rate_window=60.0,
    )
    app_port = app.server_address[1]
    app.allowed_origins = {f"http://127.0.0.1:{app_port}", "http://127.0.0.1:8443"}

    threads = [
        threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        for srv in (broker, app)
    ]
    for t in threads:
        t.start()

    try:
        yield {
            "app": app,
            "app_port": app_port,
            "broker_port": broker_port,
            "daily_dir": daily_dir,
            "brk_audit_path": brk_audit_path,
            "kill_switch": kill_switch,
            "pwn_marker": pwn_marker,
            "pushed_calendar_calls": pushed_calendar_calls,
        }
    finally:
        for srv in (app, broker):
            srv.shutdown()
            srv.server_close()
        os.environ.pop("PLEX_DISABLE_PY_ROUTINES", None)
        os.environ.pop("PLEX_ROUTINES_DIR", None)


def test_file_secret_loader_prefers_file_over_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    secret_file = tmp_path / "secret"
    secret_file.write_text("file-secret-value\n", encoding="utf-8")
    monkeypatch.setenv("TEST_SECRET_FILE", str(secret_file))
    monkeypatch.setenv("TEST_SECRET_ENV", "env-secret-value")
    assert (
        read_secret_file("TEST_SECRET_FILE", "TEST_SECRET_ENV") == "file-secret-value"
    )


def test_unauthenticated_and_token_separation(stack):
    app = stack["app_port"]
    brk = stack["broker_port"]

    # Unauthenticated app request -> 401
    status, _, _ = _http_request(app, "GET", "/api/v1/days")
    assert status == 401

    # Spoofed proxy header ignored when trust_proxy_user=False -> 401
    status, _, _ = _http_request(
        app,
        "GET",
        "/api/v1/days",
        headers={"X-Plex-Verified-User": "owner@example.com"},
    )
    assert status == 401

    # Unauthenticated broker call -> 401
    status, _, _ = _http_request(brk, "GET", "/broker/v1/tasks/plex")
    assert status == 401

    # Broker token CANNOT access Admin Origin endpoints (S07 / S29)
    status, _, _ = _http_request(
        brk,
        "GET",
        "/admin/v1/audit",
        headers={"Authorization": f"Bearer {BROKER_TOKEN}"},
    )
    assert status == 401

    # App auth_token CANNOT access Admin Origin endpoints
    status, _, _ = _http_request(
        brk, "GET", "/admin/v1/audit", headers={"Authorization": f"Bearer {AUTH_TOKEN}"}
    )
    assert status == 401

    # Admin token CANNOT invoke broker data operations
    status, _, _ = _http_request(
        brk,
        "GET",
        "/broker/v1/tasks/plex",
        headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
    )
    assert status == 401

    # Admin token CAN read admin audit
    status, _, _ = _http_request(
        brk,
        "GET",
        "/admin/v1/audit",
        headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
    )
    assert status == 200


def test_origin_csrf_logout_revocation_and_kill_switch(stack):
    app = stack["app_port"]
    ks: Path = stack["kill_switch"]

    # Login sets HttpOnly SameSite=Strict cookie + security headers
    status, headers, _ = _http_request(
        app,
        "POST",
        "/auth/login",
        headers={"Content-Type": "application/json"},
        body=json.dumps({"token": AUTH_TOKEN}).encode(),
    )
    assert status == 200
    cookie = headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    assert "default-src 'self'" in headers["content-security-policy"]
    cookie_pair = cookie.split(";", 1)[0]

    # Cross-origin mutation rejected -> 403
    status, _, _ = _http_request(
        app,
        "PUT",
        "/api/v1/days/2026-12-31",
        headers={
            "Cookie": cookie_pair,
            "Origin": "https://evil.example.com",
            "X-Plex-CSRF": "1",
            "Content-Type": "application/json",
        },
        body=json.dumps({"raw": "task [10]\n"}).encode(),
    )
    assert status == 403

    # Missing CSRF header with cookie rejected -> 403
    status, _, _ = _http_request(
        app,
        "PUT",
        "/api/v1/days/2026-12-31",
        headers={"Cookie": cookie_pair, "Content-Type": "application/json"},
        body=json.dumps({"raw": "task [10]\n"}).encode(),
    )
    assert status == 403

    # Valid Origin + CSRF -> 200
    status, _, _ = _http_request(
        app,
        "PUT",
        "/api/v1/days/2026-12-31",
        headers={
            "Cookie": cookie_pair,
            "Origin": f"http://127.0.0.1:{app}",
            "X-Plex-CSRF": "1",
            "Content-Type": "application/json",
        },
        body=json.dumps({"raw": "task [10]\n"}).encode(),
    )
    assert status == 200

    # Logout immediately revokes cookie (S17)
    status, _, _ = _http_request(
        app,
        "POST",
        "/auth/logout",
        headers={"Cookie": cookie_pair, "X-Plex-CSRF": "1"},
        body=b"{}",
    )
    assert status == 200
    status, _, _ = _http_request(
        app, "GET", "/api/v1/days", headers={"Cookie": cookie_pair}
    )
    assert status == 401

    # Kill switch fails closed immediately (S18)
    ks.write_text("off", encoding="utf-8")
    status, _, _ = _http_request(
        app, "GET", "/api/v1/days", headers={"Authorization": f"Bearer {AUTH_TOKEN}"}
    )
    assert status == 503
    broker = stack["broker_port"]
    status, _, _ = _http_request(
        broker,
        "GET",
        "/broker/v1/tasks/plex",
        headers={"Authorization": f"Bearer {BROKER_TOKEN}"},
    )
    assert status == 503
    status, _, _ = _http_request(
        broker,
        "GET",
        "/admin/v1/audit",
        headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
    )
    assert status == 200
    ks.unlink()


def test_login_rate_limit_path_traversal_symlink_and_py_routine_block(stack):
    app = stack["app_port"]
    daily_dir: Path = stack["daily_dir"]
    pwn_marker: Path = stack["pwn_marker"]
    auth = {
        "Authorization": f"Bearer {AUTH_TOKEN}",
        "Content-Type": "application/json",
    }

    # Path traversal & symlink denied (S03)
    for bad in ("/api/v1/days/..%2F..%2Fetc%2Fpasswd", "/api/v1/days/2026-99-99"):
        status, _, _ = _http_request(app, "GET", bad, headers=auth)
        assert status in (400, 404)

    outside = daily_dir.parent / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (daily_dir / "2026-12-25.ans").symlink_to(outside)
    status, _, _ = _http_request(app, "GET", "/api/v1/days/2026-12-25", headers=auth)
    assert status == 403

    # .py routine execution blocked (S25); static .txt routine allowed
    status, _, data = _http_request(
        app,
        "PUT",
        "/api/v1/days/2026-12-31",
        headers=auth,
        body=json.dumps({"raw": "{evil}\n", "process": True}).encode(),
    )
    assert status == 403
    assert json.loads(data)["error"]["code"] == "routine_forbidden"
    assert not pwn_marker.exists()

    status, _, data = _http_request(
        app,
        "PUT",
        "/api/v1/days/2026-12-31",
        headers=auth,
        body=json.dumps({"raw": "{daily:morning}\n", "process": True}).encode(),
    )
    assert status == 200
    assert "wake up" in json.loads(data)["raw"]

    # Login rate limit (S08)
    for _ in range(5):
        status, _, _ = _http_request(
            app,
            "POST",
            "/auth/login",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"token": "wrong"}).encode(),
        )
        assert status == 401
    status, _, _ = _http_request(
        app,
        "POST",
        "/auth/login",
        headers={"Content-Type": "application/json"},
        body=json.dumps({"token": AUTH_TOKEN}).encode(),
    )
    assert status == 429


def test_e2e_diff_note_and_two_step_digest_approval(stack):
    app = stack["app_port"]
    auth = {
        "Authorization": f"Bearer {AUTH_TOKEN}",
        "Content-Type": "application/json",
    }

    # Create day, apply diff, add numbered retro note
    status, _, data = _http_request(
        app,
        "PUT",
        "/api/v1/days/2026-12-31",
        headers=auth,
        body=json.dumps({"raw": "wake up [20] (6:45am)\nretro [30]\n"}).encode(),
    )
    assert status == 200
    tasks = [t for tg in json.loads(data)["taskgroups"] for t in tg["tasks"]]
    retro_uuid = next(t["uuid"] for t in tasks if t["name"] == "retro")

    status, _, _ = _http_request(
        app,
        "POST",
        "/api/v1/days/2026-12-31/diff",
        headers=auth,
        body=json.dumps(
            {"uuid": retro_uuid, "field": "end_diff", "delta": 10}
        ).encode(),
    )
    assert status == 200

    status, _, data = _http_request(
        app,
        "POST",
        "/api/v1/days/2026-12-31/note",
        headers=auth,
        body=json.dumps({"uuid": retro_uuid, "note": "1) Solid day."}).encode(),
    )
    assert status == 200
    retro = next(
        t
        for tg in json.loads(data)["taskgroups"]
        for t in tg["tasks"]
        if t["uuid"] == retro_uuid
    )
    assert retro["notes"] == ["1) Solid day."]

    # Step 1: Plan calendar push -> returns single-use plan_id + SHA-256 digest (S32)
    status, _, data = _http_request(
        app, "POST", "/api/v1/days/2026-12-31/calendar/plan", headers=auth, body=b"{}"
    )
    assert status == 200
    plan = json.loads(data)
    assert plan["task_count"] == 2
    assert len(plan["digest"]) == 64
    assert len(stack["pushed_calendar_calls"]) == 0

    # Altered digest MUST be rejected (403) and consume plan
    status, _, _ = _http_request(
        app,
        "POST",
        "/api/v1/days/2026-12-31/calendar/commit",
        headers=auth,
        body=json.dumps({"plan_id": plan["plan_id"], "digest": "0" * 64}).encode(),
    )
    assert status == 403
    assert len(stack["pushed_calendar_calls"]) == 0

    # Plan again and commit with exact matching digest -> succeeds
    status, _, data = _http_request(
        app, "POST", "/api/v1/days/2026-12-31/calendar/plan", headers=auth, body=b"{}"
    )
    plan2 = json.loads(data)
    status, _, data = _http_request(
        app,
        "POST",
        "/api/v1/days/2026-12-31/calendar/commit",
        headers=auth,
        body=json.dumps(
            {"plan_id": plan2["plan_id"], "digest": plan2["digest"]}
        ).encode(),
    )
    assert status == 200
    assert json.loads(data)["synced_count"] == 2
    assert len(stack["pushed_calendar_calls"]) == 1

    # Replay of same plan_id -> 409 (single-use approval, S32)
    status, _, _ = _http_request(
        app,
        "POST",
        "/api/v1/days/2026-12-31/calendar/commit",
        headers=auth,
        body=json.dumps(
            {"plan_id": plan2["plan_id"], "digest": plan2["digest"]}
        ).encode(),
    )
    assert status == 409

    # Broker audit log contains digest & decision, NEVER raw tokens (S10 / S06)
    audit_text = stack["brk_audit_path"].read_text(encoding="utf-8")
    assert plan2["digest"][:16] in audit_text
    for secret in (AUTH_TOKEN, ADMIN_TOKEN, SESSION_SECRET, BROKER_TOKEN):
        assert secret not in audit_text


def test_writable_token_dir_and_non_interactive_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    ro_dir = tmp_path / "ro_host"
    rw_dir = tmp_path / "rw_broker"
    ro_dir.mkdir()
    seed = ro_dir / "token.json"
    seed.write_text('{"token":"initial","refresh_token":"r1"}', encoding="utf-8")

    monkeypatch.setenv("PLEX_TOKEN_DIR", str(rw_dir))
    resolved = Path(_resolve_writable_token_path(str(seed), "token.json"))
    resolved.write_text('{"token":"refreshed","refresh_token":"r1"}', encoding="utf-8")
    assert '"initial"' in seed.read_text(encoding="utf-8")

    from plex.tasks_api import get_task_service

    get_task_service.cache_clear()
    monkeypatch.setenv("PLEX_NON_INTERACTIVE", "1")
    monkeypatch.setattr(
        "plex.tasks_api.get_token_json_path", lambda: str(tmp_path / "missing.json")
    )
    with pytest.raises(PermissionError, match="non-interactive"):
        get_task_service()
    get_task_service.cache_clear()


def test_proxy_user_requires_explicit_audience_allowlist(tmp_path: Path):
    """S15: In proxy auth mode (Tailscale Serve / OAuth2 Proxy), missing headers
    (tagged devices), non-allowlisted users (external device shares), and empty
    allowlists MUST fail closed.
    """
    app = AppServer(
        ("127.0.0.1", 0),
        daily_dir=tmp_path / "daily",
        auth_token=AUTH_TOKEN,
        session_secret=SESSION_SECRET,
        allowed_origins={"https://plex.tail.ts.net"},
        trust_proxy_user=True,
        allowed_users={"owner@example.com"},
        require_https=True,
    )
    port = app.server_address[1]
    t = threading.Thread(
        target=app.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    t.start()
    try:
        # Allowed owner succeeds
        status, _, data = _http_request(
            port,
            "GET",
            "/api/v1/days",
            headers={"X-Plex-Verified-User": "OWNER@example.com"},
        )
        assert status == 200

        # External device-share user denied (401)
        status, _, _ = _http_request(
            port,
            "GET",
            "/api/v1/days",
            headers={"X-Plex-Verified-User": "shared@example.com"},
        )
        assert status == 401

        # Missing header (tagged device) denied (401)
        status, _, _ = _http_request(port, "GET", "/api/v1/days")
        assert status == 401

        # Empty allowlist fails closed even for valid-looking header
        app.allowed_users = set()
        status, _, _ = _http_request(
            port,
            "GET",
            "/api/v1/days",
            headers={"X-Plex-Verified-User": "owner@example.com"},
        )
        assert status == 401
    finally:
        app.shutdown()
        app.server_close()
