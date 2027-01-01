"""Isolated credential broker for Plex external operations (R4 / S06 / S21 / S32).

Runs in `plex-broker` on `internal: true` networks only (`broker_net` + `broker_egress_net`),
routing all outbound HTTPS through the Squid egress allowlist proxy (`HTTPS_PROXY`).
Secrets are read from mounted 0400 files (/run/secrets/*), never env vars.

Exposes two strictly separated credential realms:
1. App-to-broker (`broker_token`):
   - GET  /broker/v1/tasks/plex        (sanitized Google Tasks list)
   - POST /broker/v1/calendar/plan     (dry-run + canonical SHA-256 approval digest, S32)
   - POST /broker/v1/calendar/commit   (single-use commit matching exact plan_id + digest, S32)
2. Operator Admin Origin (`admin_token`, exposed ONLY on separate Caddy origin :8444, S29):
   - GET  /admin/v1/audit              (read-only sanitized audit log)
   - GET  /admin/v1/oauth/status       (sanitized token presence/refreshability only)
"""

from __future__ import annotations

import hashlib
import json
import os
import pickle
import secrets
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from plex.daily.tasks.base import Task
from plex.server.security import (
    AuditLogger,
    SecurityError,
    constant_time_equals,
    extract_bearer_token,
    read_json_body,
    read_secret_file,
    send_error_json,
    send_json,
    validate_datestr,
)

TasksProvider = Callable[[str], list[dict[str, Any]]]
CalendarPusher = Callable[[list[Task], str], dict[str, Task]]

PLAN_TTL_SECONDS = 120
MAX_PENDING_PLANS = 32


def _default_tasks_provider(tasklist_name: str) -> list[dict[str, Any]]:
    from plex.tasks_api import get_tasks

    return get_tasks(tasklist_name)


def _default_calendar_pusher(tasks: list[Task], datestr: str) -> dict[str, Task]:
    from plex.daily.calendar import update_calendar_with_tasks

    return update_calendar_with_tasks(tasks, datestr)


def _parse_task_payload(raw_tasks: Any) -> list[Task]:
    if not isinstance(raw_tasks, list) or len(raw_tasks) > 200:
        raise SecurityError(
            400, "invalid_tasks", "Field 'tasks' must be a list of at most 200 items."
        )
    tasks: list[Task] = []
    for item in raw_tasks:
        if not isinstance(item, dict):
            raise SecurityError(400, "invalid_task", "Each task must be an object.")
        name = item.get("name")
        uuid_val = item.get("uuid")
        start_raw = item.get("start")
        end_raw = item.get("end")
        duration = item.get("time", 0)
        notes = item.get("notes", [])
        if not isinstance(name, str) or not name.strip() or len(name) > 500:
            raise SecurityError(
                400, "invalid_task", "Task 'name' must be a non-empty string."
            )
        if not isinstance(uuid_val, str) or not uuid_val.strip() or len(uuid_val) > 128:
            raise SecurityError(
                400, "invalid_task", "Task 'uuid' must be a non-empty string."
            )
        if not isinstance(start_raw, str) or not isinstance(end_raw, str):
            raise SecurityError(
                400, "invalid_task", "Task 'start' and 'end' must be ISO datetimes."
            )
        try:
            start_dt = datetime.fromisoformat(start_raw)
            end_dt = datetime.fromisoformat(end_raw)
        except ValueError as err:
            raise SecurityError(
                400, "invalid_task", "Invalid ISO datetime on task."
            ) from err
        if end_dt < start_dt:
            raise SecurityError(
                400, "invalid_task", "Task 'end' must not precede 'start'."
            )
        if not isinstance(duration, int) or duration < 0 or duration > 24 * 60:
            raise SecurityError(
                400, "invalid_task", "Task 'time' must be integer minutes."
            )
        if not isinstance(notes, list) or not all(isinstance(n, str) for n in notes):
            raise SecurityError(
                400, "invalid_task", "Task 'notes' must be a list of strings."
            )
        tasks.append(
            Task(
                name=name.strip(),
                time=duration,
                start=start_dt,
                end=end_dt,
                uuid=uuid_val.strip(),
                notes=[n[:2000] for n in notes[:50]],
            )
        )
    return tasks


def compute_calendar_plan_digest(datestr: str, tasks: list[Task]) -> str:
    """Canonical SHA-256 digest of exact calendar push arguments (S32)."""
    canonical = {
        "datestr": datestr,
        "tasks": [
            {
                "uuid": t.uuid,
                "name": t.name,
                "start": t.start.isoformat() if t.start else "",
                "end": t.end.isoformat() if t.end else "",
                "time": t.time,
                "notes": list(t.notes),
            }
            for t in tasks
        ],
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class BrokerServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        broker_token: str,
        admin_token: str,
        audit_logger: Optional[AuditLogger] = None,
        tasks_provider: Optional[TasksProvider] = None,
        calendar_pusher: Optional[CalendarPusher] = None,
        plan_ttl_seconds: int = PLAN_TTL_SECONDS,
        kill_switch_file: Optional[Path] = None,
    ):
        if len(broker_token) < 16:
            raise ValueError("broker_token must be at least 16 characters.")
        if len(admin_token) < 16:
            raise ValueError("admin_token must be at least 16 characters.")
        if constant_time_equals(broker_token, admin_token):
            raise ValueError("admin_token and broker_token must be distinct (S07).")
        self.broker_token = broker_token
        self.admin_token = admin_token
        self.audit = audit_logger or AuditLogger(component="plex-broker")
        self.tasks_provider = tasks_provider or _default_tasks_provider
        self.calendar_pusher = calendar_pusher or _default_calendar_pusher
        self.plan_ttl_seconds = plan_ttl_seconds
        self.kill_switch_file = kill_switch_file
        self._plans_lock = threading.Lock()
        self._pending_plans: dict[str, dict[str, Any]] = {}
        super().__init__(server_address, BrokerRequestHandler)

    def is_killed(self) -> bool:
        return bool(self.kill_switch_file and self.kill_switch_file.exists())

    def create_calendar_plan(
        self, *, datestr: str, tasks: list[Task], principal: str
    ) -> dict[str, Any]:
        digest = compute_calendar_plan_digest(datestr, tasks)
        plan_id = secrets.token_urlsafe(18)
        now = time.time()
        exp = now + self.plan_ttl_seconds
        with self._plans_lock:
            expired = [k for k, v in self._pending_plans.items() if v["exp"] <= now]
            for k in expired:
                del self._pending_plans[k]
            while len(self._pending_plans) >= MAX_PENDING_PLANS:
                oldest = next(iter(self._pending_plans))
                del self._pending_plans[oldest]
            self._pending_plans[plan_id] = {
                "digest": digest,
                "datestr": datestr,
                "tasks": tasks,
                "principal": principal,
                "exp": exp,
            }
        return {
            "plan_id": plan_id,
            "digest": digest,
            "datestr": datestr,
            "task_count": len(tasks),
            "expires_at": int(exp),
            "preview": [
                {
                    "name": t.name,
                    "start": t.start.isoformat() if t.start else None,
                    "end": t.end.isoformat() if t.end else None,
                }
                for t in tasks[:25]
            ],
        }

    def consume_calendar_plan(
        self, *, plan_id: str, digest: str, principal: str
    ) -> tuple[str, list[Task]]:
        now = time.time()
        with self._plans_lock:
            plan = self._pending_plans.pop(plan_id, None)
        if plan is None or plan["exp"] <= now:
            raise SecurityError(
                409,
                "plan_expired_or_used",
                "Approval plan is unknown, expired, or already consumed.",
            )
        if not constant_time_equals(plan["digest"], digest):
            raise SecurityError(
                403,
                "digest_mismatch",
                "Approval digest does not match planned calendar push.",
            )
        if plan["principal"] != principal:
            raise SecurityError(
                403,
                "principal_mismatch",
                "Approval plan belongs to a different principal.",
            )
        return plan["datestr"], plan["tasks"]


class BrokerRequestHandler(BaseHTTPRequestHandler):
    server: BrokerServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _authenticate_broker(
        self, request_id: str, action: str, resource: str
    ) -> Optional[str]:
        if self.server.is_killed():
            self.server.audit.record(
                request_id=request_id,
                principal="killed",
                action=action,
                resource=resource,
                decision="deny",
                status_code=503,
                detail="kill_switch_active",
            )
            send_error_json(
                self,
                503,
                "service_disabled",
                "Broker disabled by operator kill switch.",
                request_id,
            )
            return None
        token = extract_bearer_token(self.headers.get("Authorization"))
        if not constant_time_equals(token, self.server.broker_token):
            self.server.audit.record(
                request_id=request_id,
                principal="unauthenticated",
                action=action,
                resource=resource,
                decision="deny",
                status_code=401,
                detail="invalid_broker_token",
            )
            send_error_json(
                self, 401, "unauthorized", "Broker authentication required.", request_id
            )
            return None
        return (
            self.headers.get("X-Plex-Principal", "plex-app").strip()[:128] or "plex-app"
        )

    def _authenticate_admin(
        self, request_id: str, action: str, resource: str
    ) -> Optional[str]:
        token = extract_bearer_token(self.headers.get("Authorization"))
        if not constant_time_equals(token, self.server.admin_token):
            self.server.audit.record(
                request_id=request_id,
                principal="unauthenticated",
                action=action,
                resource=resource,
                decision="deny",
                status_code=401,
                detail="invalid_admin_token",
            )
            send_error_json(
                self, 401, "unauthorized", "Operator admin token required.", request_id
            )
            return None
        return "operator-admin"

    def _oauth_status(self) -> dict[str, Any]:
        from plex.config import get_token_json_path, get_token_pickle_path

        tasks_path = get_token_json_path()
        cal_path = get_token_pickle_path()
        tasks_ok = os.path.exists(tasks_path)
        cal_ok = os.path.exists(cal_path)
        tasks_refresh = False
        cal_refresh = False
        if tasks_ok:
            try:
                data = json.loads(Path(tasks_path).read_text(encoding="utf-8"))
                tasks_refresh = bool(data.get("refresh_token"))
            except Exception:
                tasks_ok = False
        if cal_ok:
            try:
                with open(cal_path, "rb") as f:
                    creds = pickle.load(f)
                cal_refresh = bool(getattr(creds, "refresh_token", None))
            except Exception:
                cal_ok = False
        return {
            "google_calendar": {"token_present": cal_ok, "refreshable": cal_refresh},
            "google_tasks": {"token_present": tasks_ok, "refreshable": tasks_refresh},
        }

    def do_GET(self) -> None:
        request_id = self.headers.get("X-Request-Id") or secrets.token_hex(8)
        path = urlparse(self.path).path

        if path == "/broker/health":
            send_json(self, 200, {"status": "ok", "service": "plex-broker"})
            return

        # Separate Admin Origin routes (require admin_token, never broker_token)
        if path == "/admin/v1/audit":
            principal = self._authenticate_admin(
                request_id, "admin.audit.read", "/admin/v1/audit"
            )
            if principal is None:
                return
            send_json(self, 200, {"events": self.server.audit.recent(100)})
            return

        if path == "/admin/v1/oauth/status":
            principal = self._authenticate_admin(
                request_id, "admin.oauth.status", "/admin/v1/oauth/status"
            )
            if principal is None:
                return
            status_obj = self._oauth_status()
            self.server.audit.record(
                request_id=request_id,
                principal=principal,
                action="admin.oauth.status",
                resource="google-oauth",
                decision="allow",
                status_code=200,
            )
            send_json(self, 200, status_obj)
            return

        if path == "/broker/v1/tasks/plex":
            principal = self._authenticate_broker(
                request_id, "tasks.list", "google-tasks:plex"
            )
            if principal is None:
                return
            try:
                raw_tasks = self.server.tasks_provider("plex")
                sanitized = [
                    {
                        "title": str(t.get("title", "")).strip(),
                        "due": t.get("due"),
                    }
                    for t in raw_tasks
                    if isinstance(t, dict) and str(t.get("title", "")).strip()
                ]
            except Exception as err:
                self.server.audit.record(
                    request_id=request_id,
                    principal=principal,
                    action="tasks.list",
                    resource="google-tasks:plex",
                    decision="error",
                    status_code=502,
                    detail=type(err).__name__,
                )
                send_error_json(
                    self,
                    502,
                    "upstream_error",
                    "Failed to retrieve tasks from Google Tasks.",
                    request_id,
                )
                return

            self.server.audit.record(
                request_id=request_id,
                principal=principal,
                action="tasks.list",
                resource="google-tasks:plex",
                decision="allow",
                status_code=200,
                detail=f"count={len(sanitized)}",
            )
            send_json(self, 200, {"tasks": sanitized, "request_id": request_id})
            return

        send_error_json(self, 404, "not_found", "Unknown broker endpoint.", request_id)

    def do_POST(self) -> None:
        request_id = self.headers.get("X-Request-Id") or secrets.token_hex(8)
        path = urlparse(self.path).path

        if path == "/broker/v1/calendar/plan":
            principal = self._authenticate_broker(
                request_id, "calendar.plan", "google-calendar"
            )
            if principal is None:
                return
            try:
                body = read_json_body(self)
                datestr = validate_datestr(body.get("datestr", ""))
                tasks = _parse_task_payload(body.get("tasks"))
            except SecurityError as err:
                self.server.audit.record(
                    request_id=request_id,
                    principal=principal,
                    action="calendar.plan",
                    resource="google-calendar",
                    decision="deny",
                    status_code=err.status,
                    detail=err.code,
                )
                send_error_json(self, err.status, err.code, err.message, request_id)
                return

            plan = self.server.create_calendar_plan(
                datestr=datestr, tasks=tasks, principal=principal
            )
            self.server.audit.record(
                request_id=request_id,
                principal=principal,
                action="calendar.plan",
                resource=f"google-calendar:{datestr}",
                decision="allow",
                status_code=200,
                detail=f"digest={plan['digest'][:16]} count={len(tasks)}",
            )
            send_json(self, 200, {**plan, "request_id": request_id})
            return

        if path == "/broker/v1/calendar/commit":
            principal = self._authenticate_broker(
                request_id, "calendar.commit", "google-calendar"
            )
            if principal is None:
                return
            try:
                body = read_json_body(self)
                plan_id = body.get("plan_id")
                digest = body.get("digest")
                if not isinstance(plan_id, str) or not isinstance(digest, str):
                    raise SecurityError(
                        400,
                        "invalid_approval",
                        "Fields 'plan_id' and 'digest' are required.",
                    )
                datestr, tasks = self.server.consume_calendar_plan(
                    plan_id=plan_id, digest=digest, principal=principal
                )
            except SecurityError as err:
                self.server.audit.record(
                    request_id=request_id,
                    principal=principal,
                    action="calendar.commit",
                    resource="google-calendar",
                    decision="deny",
                    status_code=err.status,
                    detail=err.code,
                )
                send_error_json(self, err.status, err.code, err.message, request_id)
                return

            try:
                mapping = self.server.calendar_pusher(tasks, datestr)
            except Exception as err:
                self.server.audit.record(
                    request_id=request_id,
                    principal=principal,
                    action="calendar.commit",
                    resource=f"google-calendar:{datestr}",
                    decision="error",
                    status_code=502,
                    detail=type(err).__name__,
                )
                send_error_json(
                    self,
                    502,
                    "upstream_error",
                    "Failed to sync events to Google Calendar.",
                    request_id,
                )
                return

            self.server.audit.record(
                request_id=request_id,
                principal=principal,
                action="calendar.commit",
                resource=f"google-calendar:{datestr}",
                decision="allow",
                status_code=200,
                detail=f"digest={digest[:16]} synced={len(mapping)}",
            )
            send_json(
                self,
                200,
                {
                    "status": "ok",
                    "datestr": datestr,
                    "digest": digest,
                    "synced_count": len(mapping),
                    "request_id": request_id,
                },
            )
            return

        send_error_json(self, 404, "not_found", "Unknown broker endpoint.", request_id)


def main() -> None:
    bind_host = os.environ.get("PLEX_BROKER_HOST", "0.0.0.0")
    bind_port = int(os.environ.get("PLEX_BROKER_PORT", "8082"))
    broker_token = read_secret_file("PLEX_BROKER_TOKEN_FILE", "PLEX_BROKER_TOKEN")
    admin_token = read_secret_file("PLEX_ADMIN_TOKEN_FILE", "PLEX_ADMIN_TOKEN")
    audit_path_str = os.environ.get("PLEX_BROKER_AUDIT_LOG")
    audit_logger = AuditLogger(
        Path(audit_path_str) if audit_path_str else None, component="plex-broker"
    )
    kill_switch_str = os.environ.get("PLEX_KILL_SWITCH_FILE")
    kill_switch_file = Path(kill_switch_str) if kill_switch_str else None
    server = BrokerServer(
        (bind_host, bind_port),
        broker_token=broker_token,
        admin_token=admin_token,
        audit_logger=audit_logger,
        kill_switch_file=kill_switch_file,
    )
    print(f"plex-broker listening on {bind_host}:{bind_port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
