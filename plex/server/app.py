"""Credential-free Plex application server (UI + schedule engine).

Runs inside the isolated `plex-app` container behind upstream Caddy (+ optional OAuth2 Proxy)
on `internal: true` networks only (`app_net`, `broker_net`):
- Zero internet egress (S04/S05)
- Zero Google/Notion credentials (S06/I6)
- All server secrets loaded from mounted 0400 files (/run/secrets/*), never env vars
- Strict YYYY-MM-DD containment to daily/ (S03)
- Python routine subprocess execution disabled (S25)
- High-impact calendar pushes require two-step digest approval via `plex-broker` (S32)
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from plex.daily.base import TaskSource, process_daily_lines
from plex.daily.tasks import DEFAULT_START_TIME, flatten_taskgroups_into_tasks
from plex.daily.tasks.base import TaskGroup, update_taskgroups_with_changes
from plex.daily.tasks.config import convert_taskgroups_to_lines, read_taskgroups
from plex.daily.tasks.logic import calculate_times_in_taskgroup_list
from plex.daily.timing.read import split_lines_across_splitter
from plex.server.security import (
    DATE_RE,
    SECURITY_HEADERS,
    SESSION_COOKIE_NAME,
    SecurityError,
    SessionManager,
    SlidingWindowRateLimiter,
    atomic_write_text,
    constant_time_equals,
    extract_bearer_token,
    parse_cookie,
    read_json_body,
    read_secret_file,
    resolve_daily_path,
    send_error_json,
    send_json,
    validate_datestr,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_FILES: dict[str, str] = {
    "index.html": "text/html; charset=utf-8",
    "styles.css": "text/css; charset=utf-8",
    "app.js": "application/javascript; charset=utf-8",
    "manifest.webmanifest": "application/manifest+json; charset=utf-8",
}

DAY_PATH_RE = re.compile(r"^/api/v1/days/([^/]+)$")
DAY_DIFF_RE = re.compile(r"^/api/v1/days/([^/]+)/diff$")
DAY_NOTE_RE = re.compile(r"^/api/v1/days/([^/]+)/note$")
DAY_CAL_PLAN_RE = re.compile(r"^/api/v1/days/([^/]+)/calendar/plan$")
DAY_CAL_COMMIT_RE = re.compile(r"^/api/v1/days/([^/]+)/calendar/commit$")


def _serialize_task(task: Any) -> dict[str, Any]:
    return {
        "name": task.name,
        "uuid": task.uuid,
        "time": task.time,
        "start": task.start.isoformat() if task.start else None,
        "end": task.end.isoformat() if task.end else None,
        "start_diff": task.start_diff,
        "end_diff": task.end_diff,
        "notes": [str(n).rstrip("\n") for n in task.notes],
        "indentation_level": task.indentation_level,
        "subtaskgroups": [_serialize_taskgroup(sg) for sg in task.subtaskgroups],
    }


def _serialize_taskgroup(tg: TaskGroup) -> dict[str, Any]:
    return {
        "start": tg.start.isoformat() if tg.tasks and tg.start else None,
        "end": tg.end.isoformat() if tg.tasks and tg.end else None,
        "user_specified_start": (
            tg.user_specified_start.isoformat() if tg.user_specified_start else None
        ),
        "user_specified_end": (
            tg.user_specified_end.isoformat() if tg.user_specified_end else None
        ),
        "notes": [str(n).rstrip("\n") for n in tg.notes],
        "tasks": [_serialize_task(t) for t in tg.tasks],
    }


def _find_task_by_uuid(taskgroups: list[TaskGroup], target_uuid: str) -> Any:
    for task in flatten_taskgroups_into_tasks(taskgroups):
        if task.uuid == target_uuid:
            return task
    return None


def _date_for_str(datestr: str) -> datetime:
    return (
        datetime.strptime(datestr, "%Y-%m-%d")
        .astimezone()
        .replace(**DEFAULT_START_TIME)
    )


class AppServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        daily_dir: Path,
        auth_token: str,
        session_secret: str,
        allowed_origins: set[str],
        broker_url: Optional[str] = None,
        broker_token: Optional[str] = None,
        routines_dir: Optional[Path] = None,
        trust_proxy_user: bool = False,
        allowed_users: Optional[set[str]] = None,
        require_https: bool = False,
        kill_switch_file: Optional[Path] = None,
        login_rate_limit: int = 10,
        login_rate_window: float = 60.0,
    ):
        if len(auth_token) < 16:
            raise ValueError("auth_token must be at least 16 characters.")
        self.daily_dir = daily_dir.resolve()
        self.daily_dir.mkdir(parents=True, exist_ok=True)
        self.auth_token = auth_token
        self.sessions = SessionManager(session_secret)
        self.allowed_origins = {o.lower().strip() for o in allowed_origins if o.strip()}
        self.broker_url = broker_url.rstrip("/") if broker_url else None
        self.broker_token = broker_token
        self.routines_dir = routines_dir.resolve() if routines_dir else None
        self.trust_proxy_user = trust_proxy_user
        self.allowed_users = {
            u.lower().strip() for u in (allowed_users or set()) if u.strip()
        }
        self.require_https = require_https
        self.kill_switch_file = kill_switch_file
        self.login_limiter = SlidingWindowRateLimiter(
            login_rate_limit, login_rate_window
        )
        self.file_lock = threading.Lock()
        # Hard guarantee (S25): never execute .py routines via subprocess in server mode.
        os.environ["PLEX_DISABLE_PY_ROUTINES"] = "1"
        if self.routines_dir is not None:
            os.environ["PLEX_ROUTINES_DIR"] = str(self.routines_dir)
        super().__init__(server_address, AppRequestHandler)

    def load_day(self, datestr: str) -> dict[str, Any]:
        path = resolve_daily_path(self.daily_dir, datestr)
        with self.file_lock:
            if not path.exists():
                return {
                    "datestr": datestr,
                    "exists": False,
                    "raw": "",
                    "taskgroups": [],
                }
            raw = path.read_text(encoding="utf-8")
            date = _date_for_str(datestr)
            tgs = calculate_times_in_taskgroup_list(
                read_taskgroups(str(path), date), date
            )
            return {
                "datestr": datestr,
                "exists": True,
                "raw": raw,
                "taskgroups": [_serialize_taskgroup(tg) for tg in tgs],
            }

    def save_day(
        self, datestr: str, raw: str, should_process: bool = True
    ) -> dict[str, Any]:
        path = resolve_daily_path(self.daily_dir, datestr)
        if not isinstance(raw, str):
            raise SecurityError(400, "invalid_raw", "Field 'raw' must be a string.")
        lines = raw.splitlines(keepends=True)
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        with self.file_lock:
            if should_process and lines:
                try:
                    new_lines = process_daily_lines(datestr, lines, TaskSource.FILE)
                except PermissionError as err:
                    raise SecurityError(403, "routine_forbidden", str(err)) from err
                except Exception as err:
                    raise SecurityError(
                        400, "parse_error", f"Failed to process schedule: {err}"
                    ) from err
                content = "".join(new_lines)
            else:
                content = "".join(lines)
            atomic_write_text(path, content)
            date = _date_for_str(datestr)
            tgs = calculate_times_in_taskgroup_list(
                read_taskgroups(str(path), date), date
            )
            return {
                "datestr": datestr,
                "exists": True,
                "raw": content,
                "taskgroups": [_serialize_taskgroup(tg) for tg in tgs],
            }

    def mutate_task(
        self, datestr: str, task_uuid: str, change_builder: Any
    ) -> dict[str, Any]:
        path = resolve_daily_path(self.daily_dir, datestr)
        with self.file_lock:
            if not path.exists():
                raise SecurityError(
                    404, "day_not_found", f"Daily file {datestr} does not exist."
                )
            date = _date_for_str(datestr)
            raw_lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
            tgs = calculate_times_in_taskgroup_list(
                read_taskgroups(str(path), date), date
            )
            target = _find_task_by_uuid(tgs, task_uuid)
            if target is None:
                raise SecurityError(
                    404, "task_not_found", f"Task '{task_uuid}' not found."
                )
            changes = change_builder(target)
            updated_tgs = update_taskgroups_with_changes(tgs, {task_uuid: changes})
            updated_tgs = calculate_times_in_taskgroup_list(updated_tgs, date)
            timing_lines, splitter_line, _ = split_lines_across_splitter(
                raw_lines, is_separate_splitter=True
            )
            new_lines = convert_taskgroups_to_lines(
                updated_tgs, timing_lines + splitter_line, is_skip_transform=True
            )
            content = "".join(new_lines)
            atomic_write_text(path, content)
            return {
                "datestr": datestr,
                "exists": True,
                "raw": content,
                "taskgroups": [_serialize_taskgroup(tg) for tg in updated_tgs],
            }

    def call_broker(
        self,
        method: str,
        path: str,
        *,
        principal: str,
        request_id: str,
        payload: Optional[dict[str, Any]] = None,
    ) -> tuple[int, dict[str, Any]]:
        if not self.broker_url or not self.broker_token:
            raise SecurityError(
                503, "broker_unconfigured", "Credential broker is not configured."
            )
        url = f"{self.broker_url}{path}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Authorization": f"Bearer {self.broker_token}",
            "X-Plex-Principal": principal,
            "X-Request-Id": request_id,
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                return resp.status, body
        except urllib.error.HTTPError as err:
            try:
                err_body = json.loads(err.read().decode("utf-8"))
            except Exception:
                err_body = {
                    "error": {
                        "code": "broker_error",
                        "message": "Broker rejected request.",
                    }
                }
            return err.code, err_body
        except Exception as err:
            raise SecurityError(
                503, "broker_unavailable", "Credential broker is unreachable."
            ) from err


class AppRequestHandler(BaseHTTPRequestHandler):
    server: AppServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _cookie_header(self, value: str, max_age: int) -> str:
        attrs = [
            f"{SESSION_COOKIE_NAME}={value}",
            "Path=/",
            "HttpOnly",
            "SameSite=Strict",
            f"Max-Age={max_age}",
        ]
        if self.server.require_https:
            attrs.append("Secure")
        return "; ".join(attrs)

    def _check_kill_switch(self, request_id: str) -> bool:
        ks = self.server.kill_switch_file
        if ks is not None and ks.exists():
            send_error_json(
                self,
                503,
                "service_disabled",
                "Service kill switch is active.",
                request_id,
            )
            return False
        return True

    def _check_origin_and_csrf(self, request_id: str, *, used_cookie: bool) -> bool:
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and origin not in self.server.allowed_origins:
            send_error_json(
                self, 403, "invalid_origin", "Origin header is not allowed.", request_id
            )
            return False
        if used_cookie and self.command in ("POST", "PUT", "DELETE", "PATCH"):
            if self.headers.get("X-Plex-CSRF") != "1":
                send_error_json(
                    self,
                    403,
                    "csrf_required",
                    "Missing X-Plex-CSRF header for cookie-authenticated mutation.",
                    request_id,
                )
                return False
        return True

    def _authenticate(self) -> tuple[Optional[str], bool]:
        """Returns (principal, used_cookie).
        In OAuth2 Proxy / Tailscale Serve mode (`trust_proxy_user=True`), trusts
        X-Plex-Verified-User injected exclusively by upstream Caddy after stripping
        client headers, AND enforces explicit audience allowlist membership (S15).
        """
        if self.server.trust_proxy_user:
            verified_user = (
                (self.headers.get("X-Plex-Verified-User") or "").strip().lower()
            )
            if verified_user:
                if (
                    not self.server.allowed_users
                    or verified_user not in self.server.allowed_users
                ):
                    return None, False
                return verified_user[:128], True

        bearer = extract_bearer_token(self.headers.get("Authorization"))
        if bearer is not None:
            if constant_time_equals(bearer, self.server.auth_token):
                return "owner", False
            return None, False

        cookie_val = parse_cookie(self.headers.get("Cookie"), SESSION_COOKIE_NAME)
        if cookie_val:
            session = self.server.sessions.verify(cookie_val)
            if session:
                return str(session["sub"]), True
        return None, False

    def _serve_static(self, filename: str) -> None:
        if filename not in STATIC_FILES:
            send_error_json(self, 404, "not_found", "Static asset not found.")
            return
        asset = STATIC_DIR / filename
        if not asset.is_file():
            send_error_json(self, 404, "not_found", "Static asset missing.")
            return
        data = asset.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", STATIC_FILES[filename])
        self.send_header("Content-Length", str(len(data)))
        for k, v in SECURITY_HEADERS.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        request_id = self.headers.get("X-Request-Id") or secrets.token_hex(8)
        path = urlparse(self.path).path

        if path == "/health":
            send_json(self, 200, {"status": "ok", "service": "plex-app"})
            return

        if not self._check_kill_switch(request_id):
            return

        if path in ("/", "/index.html"):
            self._serve_static("index.html")
            return

        if path.startswith("/static/"):
            self._serve_static(path[len("/static/") :])
            return

        if path == "/auth/status":
            principal, _ = self._authenticate()
            send_json(
                self,
                200,
                {
                    "authenticated": principal is not None,
                    "principal": principal,
                    "proxy_auth": self.server.trust_proxy_user,
                },
            )
            return

        principal, _ = self._authenticate()
        if principal is None:
            send_error_json(
                self, 401, "unauthorized", "Authentication required.", request_id
            )
            return

        try:
            if path == "/api/v1/days":
                dates = sorted(
                    [
                        p.stem
                        for p in self.server.daily_dir.glob("*.ans")
                        if not p.is_symlink() and DATE_RE.fullmatch(p.stem)
                    ],
                    reverse=True,
                )
                send_json(self, 200, {"days": dates})
                return

            if m := DAY_PATH_RE.match(path):
                datestr = validate_datestr(m.group(1))
                send_json(self, 200, self.server.load_day(datestr))
                return

            if path == "/api/v1/tasks/google":
                status, body = self.server.call_broker(
                    "GET",
                    "/broker/v1/tasks/plex",
                    principal=principal,
                    request_id=request_id,
                )
                send_json(self, status, body)
                return

            send_error_json(self, 404, "not_found", "Unknown endpoint.", request_id)
        except SecurityError as err:
            send_error_json(self, err.status, err.code, err.message, request_id)

    def do_PUT(self) -> None:
        request_id = self.headers.get("X-Request-Id") or secrets.token_hex(8)
        path = urlparse(self.path).path
        if not self._check_kill_switch(request_id):
            return
        principal, used_cookie = self._authenticate()
        if principal is None:
            send_error_json(
                self, 401, "unauthorized", "Authentication required.", request_id
            )
            return
        if not self._check_origin_and_csrf(request_id, used_cookie=used_cookie):
            return

        try:
            if m := DAY_PATH_RE.match(path):
                datestr = validate_datestr(m.group(1))
                body = read_json_body(self)
                raw = body.get("raw")
                should_process = bool(body.get("process", True))
                result = self.server.save_day(
                    datestr, raw, should_process=should_process
                )
                send_json(self, 200, result)
                return
            send_error_json(self, 404, "not_found", "Unknown endpoint.", request_id)
        except SecurityError as err:
            send_error_json(self, err.status, err.code, err.message, request_id)

    def do_POST(self) -> None:
        request_id = self.headers.get("X-Request-Id") or secrets.token_hex(8)
        path = urlparse(self.path).path
        if not self._check_kill_switch(request_id):
            return

        if path == "/auth/login":
            if not self._check_origin_and_csrf(request_id, used_cookie=False):
                return
            client_ip = self.client_address[0] if self.client_address else "unknown"
            if not self.server.login_limiter.allow(client_ip):
                send_error_json(
                    self,
                    429,
                    "rate_limited",
                    "Too many login attempts. Try later.",
                    request_id,
                )
                return
            try:
                body = read_json_body(self)
            except SecurityError as err:
                send_error_json(self, err.status, err.code, err.message, request_id)
                return
            supplied = body.get("token")
            if not isinstance(supplied, str) or not constant_time_equals(
                supplied, self.server.auth_token
            ):
                send_error_json(
                    self,
                    401,
                    "invalid_credentials",
                    "Invalid access token.",
                    request_id,
                )
                return
            session_token, exp = self.server.sessions.issue("owner")
            send_json(
                self,
                200,
                {"authenticated": True, "principal": "owner", "expires_at": exp},
                extra_headers={
                    "Set-Cookie": self._cookie_header(session_token, 12 * 3600)
                },
            )
            return

        if path == "/auth/logout":
            _, used_cookie = self._authenticate()
            if not self._check_origin_and_csrf(request_id, used_cookie=used_cookie):
                return
            cookie_val = parse_cookie(self.headers.get("Cookie"), SESSION_COOKIE_NAME)
            if cookie_val:
                self.server.sessions.revoke(cookie_val)
            send_json(
                self,
                200,
                {"authenticated": False},
                extra_headers={"Set-Cookie": self._cookie_header("", 0)},
            )
            return

        principal, used_cookie = self._authenticate()
        if principal is None:
            send_error_json(
                self, 401, "unauthorized", "Authentication required.", request_id
            )
            return
        if not self._check_origin_and_csrf(request_id, used_cookie=used_cookie):
            return

        try:
            if m := DAY_DIFF_RE.match(path):
                datestr = validate_datestr(m.group(1))
                body = read_json_body(self)
                task_uuid = body.get("uuid")
                field = body.get("field", "end_diff")
                delta = body.get("delta")
                if not isinstance(task_uuid, str) or not task_uuid.strip():
                    raise SecurityError(400, "invalid_uuid", "Task 'uuid' is required.")
                if field not in ("start_diff", "end_diff"):
                    raise SecurityError(
                        400,
                        "invalid_field",
                        "Field must be 'start_diff' or 'end_diff'.",
                    )
                if not isinstance(delta, int) or delta < -240 or delta > 240:
                    raise SecurityError(
                        400,
                        "invalid_delta",
                        "Delta must be integer minutes in [-240, 240].",
                    )

                def _build_diff(task: Any) -> dict[str, Any]:
                    cur = getattr(task, field) or 0
                    updated = cur + delta
                    return {field: None if updated == 0 else updated}

                result = self.server.mutate_task(
                    datestr, task_uuid.strip(), _build_diff
                )
                send_json(self, 200, result)
                return

            if m := DAY_NOTE_RE.match(path):
                datestr = validate_datestr(m.group(1))
                body = read_json_body(self)
                task_uuid = body.get("uuid")
                note_text = body.get("note")
                mode = body.get("mode", "replace")
                if not isinstance(task_uuid, str) or not task_uuid.strip():
                    raise SecurityError(400, "invalid_uuid", "Task 'uuid' is required.")
                if not isinstance(note_text, str) or len(note_text) > 4000:
                    raise SecurityError(
                        400, "invalid_note", "Note must be a string up to 4000 chars."
                    )
                if mode not in ("replace", "append"):
                    raise SecurityError(
                        400, "invalid_mode", "Mode must be 'replace' or 'append'."
                    )

                cleaned_lines = [
                    line.rstrip("\r") + "\n"
                    for line in note_text.splitlines()
                    if line.strip()
                ]

                def _build_note(task: Any) -> dict[str, Any]:
                    if mode == "append":
                        return {"notes": list(task.notes) + cleaned_lines}
                    return {"notes": cleaned_lines}

                result = self.server.mutate_task(
                    datestr, task_uuid.strip(), _build_note
                )
                send_json(self, 200, result)
                return

            if m := DAY_CAL_PLAN_RE.match(path):
                datestr = validate_datestr(m.group(1))
                path_file = resolve_daily_path(self.server.daily_dir, datestr)
                with self.server.file_lock:
                    if not path_file.exists():
                        raise SecurityError(
                            404,
                            "day_not_found",
                            f"Daily file {datestr} does not exist.",
                        )
                    date = _date_for_str(datestr)
                    tgs = calculate_times_in_taskgroup_list(
                        read_taskgroups(str(path_file), date), date
                    )
                    tasks = flatten_taskgroups_into_tasks(tgs)
                payload_tasks = [
                    {
                        "name": t.name,
                        "uuid": t.uuid,
                        "time": t.time,
                        "start": t.start.isoformat(),
                        "end": t.end.isoformat(),
                        "notes": [str(n) for n in t.notes],
                    }
                    for t in tasks
                    if t.start and t.end
                ]
                status, broker_body = self.server.call_broker(
                    "POST",
                    "/broker/v1/calendar/plan",
                    principal=principal,
                    request_id=request_id,
                    payload={"datestr": datestr, "tasks": payload_tasks},
                )
                send_json(self, status, broker_body)
                return

            if m := DAY_CAL_COMMIT_RE.match(path):
                validate_datestr(m.group(1))
                body = read_json_body(self)
                plan_id = body.get("plan_id")
                digest = body.get("digest")
                if not isinstance(plan_id, str) or not isinstance(digest, str):
                    raise SecurityError(
                        400,
                        "invalid_approval",
                        "Fields 'plan_id' and 'digest' are required.",
                    )
                status, broker_body = self.server.call_broker(
                    "POST",
                    "/broker/v1/calendar/commit",
                    principal=principal,
                    request_id=request_id,
                    payload={"plan_id": plan_id, "digest": digest},
                )
                send_json(self, status, broker_body)
                return

            send_error_json(self, 404, "not_found", "Unknown endpoint.", request_id)
        except SecurityError as err:
            send_error_json(self, err.status, err.code, err.message, request_id)


def main() -> None:
    bind_host = os.environ.get("PLEX_APP_HOST", "0.0.0.0")
    bind_port = int(os.environ.get("PLEX_APP_PORT", "8081"))
    daily_dir = Path(os.environ.get("PLEX_DAILY_DIR", "/data/daily"))
    routines_dir_env = os.environ.get("PLEX_ROUTINES_DIR")
    auth_token = read_secret_file("PLEX_AUTH_TOKEN_FILE", "PLEX_AUTH_TOKEN")
    session_secret = read_secret_file("PLEX_SESSION_SECRET_FILE", "PLEX_SESSION_SECRET")
    broker_url = os.environ.get("PLEX_BROKER_URL")
    broker_token = (
        read_secret_file("PLEX_BROKER_TOKEN_FILE", "PLEX_BROKER_TOKEN")
        if broker_url
        else None
    )
    allowed_origins_raw = os.environ.get(
        "PLEX_ALLOWED_ORIGINS", "http://127.0.0.1:8443,http://localhost:8443"
    )
    allowed_origins = {o.strip() for o in allowed_origins_raw.split(",") if o.strip()}
    trust_proxy_user = os.environ.get("PLEX_TRUST_PROXY_USER", "0").lower() in {
        "1",
        "true",
        "yes",
    }
    allowed_users: set[str] = set()
    allowed_users_file = os.environ.get("PLEX_ALLOWED_USERS_FILE")
    if allowed_users_file and Path(allowed_users_file).is_file():
        for line in Path(allowed_users_file).read_text(encoding="utf-8").splitlines():
            item = line.strip().lower()
            if item and not item.startswith("#"):
                allowed_users.add(item)
    for item in os.environ.get("PLEX_ALLOWED_USERS", "").split(","):
        if item.strip():
            allowed_users.add(item.strip().lower())
    require_https = os.environ.get("PLEX_REQUIRE_HTTPS", "0").lower() in {
        "1",
        "true",
        "yes",
    }
    ks_env = os.environ.get("PLEX_KILL_SWITCH_FILE")

    server = AppServer(
        (bind_host, bind_port),
        daily_dir=daily_dir,
        auth_token=auth_token,
        session_secret=session_secret,
        allowed_origins=allowed_origins,
        broker_url=broker_url,
        broker_token=broker_token,
        routines_dir=Path(routines_dir_env) if routines_dir_env else None,
        trust_proxy_user=trust_proxy_user,
        allowed_users=allowed_users,
        require_https=require_https,
        kill_switch_file=Path(ks_env) if ks_env else None,
    )
    grpc_port = int(os.environ.get("PLEX_GRPC_PORT", "50051"))
    grpc_server = None
    if grpc_port > 0:
        from plex.server.grpc_server import PlexGrpcServer

        grpc_server = PlexGrpcServer(f"{bind_host}:{grpc_port}", server)
        grpc_server.start()
        print(
            f"plex-app gRPC server listening on {bind_host}:{grpc_server.bound_port}",
            flush=True,
        )

    print(f"plex-app listening on {bind_host}:{bind_port}", flush=True)
    try:
        server.serve_forever()
    finally:
        if grpc_server is not None:
            grpc_server.stop(1.0)


if __name__ == "__main__":
    main()
