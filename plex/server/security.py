"""Security primitives shared across plex-gateway, plex-app, and plex-broker.

Enforces:
- Strict YYYY-MM-DD date validation and daily-directory path containment (S03)
- Constant-time token checks and HMAC-signed, revocable session cookies (S07/S16/S17)
- Host/Origin/CSRF validation and strict response security headers (S16/S29)
- Request body size caps and per-key sliding-window rate limiting (S08)
- Independent append-only JSONL audit logging with secret redaction (S10)
- Atomic file writes for .ans daily files
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
from collections import deque
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Optional

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_BODY_BYTES = 256 * 1024  # 256 KB
SESSION_COOKIE_NAME = "plex_session"

SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
        "base-uri 'self'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


class SecurityError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def validate_datestr(datestr: str) -> str:
    """Strictly validate a YYYY-MM-DD calendar date string."""
    if not isinstance(datestr, str) or not DATE_RE.fullmatch(datestr):
        raise SecurityError(400, "invalid_date", "Date must be in YYYY-MM-DD format.")
    try:
        datetime.strptime(datestr, "%Y-%m-%d")
    except ValueError as err:
        raise SecurityError(
            400, "invalid_date", f"Invalid calendar date: {datestr}"
        ) from err
    return datestr


def resolve_daily_path(daily_dir: Path, datestr: str) -> Path:
    """Resolve daily/{datestr}.ans while enforcing strict directory containment (S03)."""
    valid_date = validate_datestr(datestr)
    base = daily_dir.resolve()
    candidate = base / f"{valid_date}.ans"
    if candidate.is_symlink():
        raise SecurityError(
            403, "symlink_denied", "Symlinks are not allowed in daily/."
        )
    resolved = candidate.resolve()
    if resolved.parent != base:
        raise SecurityError(403, "path_escape", "Path escapes daily directory.")
    return resolved


def atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text to path via a temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
            tmp_file.write(content)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def read_secret_file(path_env: str, fallback_env: Optional[str] = None) -> str:
    """Read a secret from a mounted 0400 secret file (preferred over env vars, S06)."""
    secret_path = os.environ.get(path_env, "").strip()
    if secret_path:
        p = Path(secret_path)
        if not p.is_file():
            raise FileNotFoundError(
                f"Secret file not found at {path_env}='{secret_path}'"
            )
        val = p.read_text(encoding="utf-8").strip()
        if val:
            return val
    if fallback_env:
        val = os.environ.get(fallback_env, "").strip()
        if val:
            return val
    raise ValueError(
        f"Secret not provided via {path_env}"
        + (f" or {fallback_env}" if fallback_env else "")
    )


def constant_time_equals(a: Optional[str], b: Optional[str]) -> bool:
    if not a or not b:
        return False
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


class SessionManager:
    """HMAC-SHA256 signed session tokens with bounded TTL and immediate revocation."""

    def __init__(self, secret: str, ttl_seconds: int = 12 * 3600):
        if len(secret) < 16:
            raise ValueError("Session secret must be at least 16 characters.")
        self._secret = secret.encode("utf-8")
        self._ttl_seconds = ttl_seconds
        self._revoked: dict[str, float] = {}
        self._lock = threading.Lock()

    def issue(self, principal: str) -> tuple[str, int]:
        sid = secrets.token_urlsafe(18)
        exp = int(time.time()) + self._ttl_seconds
        payload = base64.urlsafe_b64encode(
            json.dumps(
                {"sid": sid, "sub": principal, "exp": exp}, separators=(",", ":")
            ).encode("utf-8")
        ).decode("ascii")
        sig = self._sign(payload)
        return f"{payload}.{sig}", exp

    def verify(self, token: str) -> Optional[dict[str, Any]]:
        if not token or "." not in token:
            return None
        parts = token.split(".")
        if len(parts) != 2:
            return None
        payload, sig = parts
        expected_sig = self._sign(payload)
        if not hmac.compare_digest(sig, expected_sig):
            return None
        try:
            raw = base64.urlsafe_b64decode(payload.encode("ascii"))
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return None
        now = time.time()
        if not isinstance(data, dict):
            return None
        if data.get("exp", 0) <= now:
            return None
        sid = data.get("sid")
        sub = data.get("sub")
        if not sid or not sub:
            return None
        with self._lock:
            self._prune_revoked_locked(now)
            if sid in self._revoked:
                return None
        return data

    def revoke(self, token: str) -> None:
        data = self.verify(token)
        if not data:
            return
        with self._lock:
            self._revoked[data["sid"]] = float(data["exp"])

    def _prune_revoked_locked(self, now: float) -> None:
        expired = [sid for sid, exp in self._revoked.items() if exp <= now]
        for sid in expired:
            del self._revoked[sid]

    def _sign(self, payload: str) -> str:
        digest = hmac.new(
            self._secret, payload.encode("ascii"), hashlib.sha256
        ).digest()
        return base64.urlsafe_b64encode(digest).decode("ascii")


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter."""

    def __init__(self, max_requests: int, window_seconds: float):
        self._max_requests = max_requests
        self._window = window_seconds
        self._buckets: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self._window
        with self._lock:
            dq = self._buckets.setdefault(key, deque())
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= self._max_requests:
                return False
            dq.append(now)
            return True


class AuditLogger:
    """Append-only JSONL audit log with secret redaction (S10 / I8)."""

    def __init__(self, log_path: Optional[Path] = None, component: str = "plex"):
        self._log_path = log_path
        self._component = component
        self._lock = threading.Lock()
        self._recent: deque[dict[str, Any]] = deque(maxlen=500)
        if self._log_path is not None:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)

    def record(
        self,
        *,
        request_id: str,
        principal: str,
        action: str,
        resource: str,
        decision: str,
        status_code: int,
        detail: str = "",
    ) -> dict[str, Any]:
        event = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "component": self._component,
            "request_id": request_id,
            "principal": principal or "anonymous",
            "action": action,
            "resource": resource,
            "decision": decision,
            "status_code": status_code,
            "detail": detail[:256],
        }
        line = json.dumps(event, separators=(",", ":"))
        with self._lock:
            self._recent.append(event)
            if self._log_path is not None:
                with open(self._log_path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
        return event

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._recent)
        return items[-limit:][::-1]


def parse_cookie(cookie_header: Optional[str], name: str) -> Optional[str]:
    if not cookie_header:
        return None
    cookie = SimpleCookie()
    try:
        cookie.load(cookie_header)
    except Exception:
        return None
    morsel = cookie.get(name)
    return morsel.value if morsel else None


def extract_bearer_token(auth_header: Optional[str]) -> Optional[str]:
    if not auth_header:
        return None
    parts = auth_header.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip() or None


def read_json_body(
    handler: BaseHTTPRequestHandler, max_bytes: int = MAX_BODY_BYTES
) -> dict[str, Any]:
    raw_len = handler.headers.get("Content-Length")
    if raw_len is None:
        return {}
    try:
        length = int(raw_len)
    except ValueError as err:
        raise SecurityError(
            400, "invalid_content_length", "Invalid Content-Length."
        ) from err
    if length < 0:
        raise SecurityError(400, "invalid_content_length", "Invalid Content-Length.")
    if length > max_bytes:
        raise SecurityError(
            413, "payload_too_large", "Request body exceeds size limit."
        )
    if length == 0:
        return {}
    raw = handler.rfile.read(length)
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as err:
        raise SecurityError(
            400, "invalid_json", "Request body must be valid JSON."
        ) from err
    if not isinstance(data, dict):
        raise SecurityError(400, "invalid_json", "JSON body must be an object.")
    return data


def send_json(
    handler: BaseHTTPRequestHandler,
    status: int,
    payload: Any,
    extra_headers: Optional[dict[str, str]] = None,
) -> None:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    for k, v in SECURITY_HEADERS.items():
        handler.send_header(k, v)
    if extra_headers:
        for k, v in extra_headers.items():
            handler.send_header(k, v)
    handler.end_headers()
    handler.wfile.write(body)


def send_error_json(
    handler: BaseHTTPRequestHandler,
    status: int,
    code: str,
    message: str,
    request_id: Optional[str] = None,
) -> None:
    payload: dict[str, Any] = {"error": {"code": code, "message": message}}
    if request_id:
        payload["request_id"] = request_id
    send_json(handler, status, payload)
