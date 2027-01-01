"""Native gRPC server for Plex (`plex.v1.PlexService`) with Pydantic schema validation.

Runs inside `plex-app` on internal port :50051 (`gateway_apps`, zero host ports) alongside
the HTTP UI (:8081), sharing `AppServer`'s file lock, schedule engine, kill switch, and
fail-closed authentication (`x-plex-verified-user` from gateway or `authorization: Bearer`).
"""

from __future__ import annotations

import hashlib
import secrets
import time
from concurrent import futures
from typing import TYPE_CHECKING, Any, Iterator, Optional

import grpc
from pydantic import ValidationError

from plex.daily.tasks import flatten_taskgroups_into_tasks
from plex.daily.tasks.config import read_taskgroups
from plex.daily.tasks.logic import calculate_times_in_taskgroup_list
from plex.server.schemas import (
    AddNoteRequest,
    CalendarCommitResponse,
    CalendarPlanResponse,
    CommitCalendarRequest,
    DayEventResponse,
    DayListResponse,
    DayResponse,
    DiffTaskRequest,
    EmptyRequest,
    GetDayRequest,
    GoogleTasksResponse,
    HealthResponse,
    PlanCalendarRequest,
    SaveDayRequest,
    WatchDayRequest,
    dump_json_bytes,
    load_dict,
    load_json_bytes,
)
from plex.server.security import (
    DATE_RE,
    SecurityError,
    constant_time_equals,
    extract_bearer_token,
    resolve_daily_path,
)

if TYPE_CHECKING:
    from plex.server.app import AppServer

GRPC_SERVICE_NAME = "plex.v1.PlexService"

_HTTP_TO_GRPC_STATUS: dict[int, grpc.StatusCode] = {
    400: grpc.StatusCode.INVALID_ARGUMENT,
    401: grpc.StatusCode.UNAUTHENTICATED,
    403: grpc.StatusCode.PERMISSION_DENIED,
    404: grpc.StatusCode.NOT_FOUND,
    409: grpc.StatusCode.ALREADY_EXISTS,
    429: grpc.StatusCode.RESOURCE_EXHAUSTED,
    502: grpc.StatusCode.UNAVAILABLE,
    503: grpc.StatusCode.UNAVAILABLE,
}


def _meta_dict(context: grpc.ServicerContext) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in context.invocation_metadata() or ():
        if isinstance(v, str):
            out[k.lower()] = v
    return out


class PlexGrpcServicer:
    """Implements all `/plex.v1.PlexService/*` RPCs backed by `AppServer`."""

    def __init__(self, app_server: "AppServer") -> None:
        self.app = app_server

    def _is_killed(self) -> bool:
        return bool(self.app.kill_switch_file and self.app.kill_switch_file.exists())

    def _authenticate(self, context: grpc.ServicerContext) -> tuple[str, str]:
        if self._is_killed():
            context.abort(
                grpc.StatusCode.UNAVAILABLE,
                "Service temporarily disabled by operator kill switch.",
            )
        meta = _meta_dict(context)
        req_id = meta.get("x-request-id") or secrets.token_hex(8)

        # 1. Gateway-verified tailnet identity (injected by platform-control:8092)
        if self.app.trust_proxy_user:
            proxy_user = (
                (meta.get("x-plex-verified-user") or meta.get("x-platform-user") or "")
                .strip()
                .lower()
            )
            if proxy_user and proxy_user in self.app.allowed_users:
                return f"proxy:{proxy_user}", req_id

        # 2. Direct bearer token authentication (CLI / local testing)
        bearer = extract_bearer_token(meta.get("authorization"))
        if constant_time_equals(bearer, self.app.auth_token):
            return "bearer-operator", req_id

        context.abort(
            grpc.StatusCode.UNAUTHENTICATED,
            "Valid Tailscale gateway identity or bearer token required.",
        )
        raise AssertionError("unreachable")

    def _parse(
        self, model_cls: Any, payload: bytes, context: grpc.ServicerContext
    ) -> Any:
        try:
            return load_json_bytes(model_cls, payload)
        except (ValidationError, ValueError, UnicodeDecodeError) as err:
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT, f"Schema validation failed: {err}"
            )

    def _abort_security_error(
        self, err: SecurityError, context: grpc.ServicerContext
    ) -> None:
        code = _HTTP_TO_GRPC_STATUS.get(err.status, grpc.StatusCode.INTERNAL)
        context.abort(code, f"{err.code}: {err.message}")

    def Health(self, payload: bytes, context: grpc.ServicerContext) -> bytes:
        self._parse(EmptyRequest, payload, context)
        resp = HealthResponse(
            status="disabled" if self._is_killed() else "ok",
            service="plex-app",
            kill_switch=self._is_killed(),
            grpc_enabled=True,
        )
        return dump_json_bytes(resp)

    def ListDays(self, payload: bytes, context: grpc.ServicerContext) -> bytes:
        self._authenticate(context)
        self._parse(EmptyRequest, payload, context)
        days = sorted(
            (
                p.stem
                for p in self.app.daily_dir.glob("*.ans")
                if not p.is_symlink() and DATE_RE.fullmatch(p.stem)
            ),
            reverse=True,
        )
        return dump_json_bytes(DayListResponse(days=days))

    def GetDay(self, payload: bytes, context: grpc.ServicerContext) -> bytes:
        self._authenticate(context)
        req: GetDayRequest = self._parse(GetDayRequest, payload, context)
        try:
            data = self.app.load_day(req.datestr)
        except SecurityError as err:
            self._abort_security_error(err, context)
        return dump_json_bytes(load_dict(DayResponse, data))

    def SaveDay(self, payload: bytes, context: grpc.ServicerContext) -> bytes:
        self._authenticate(context)
        req: SaveDayRequest = self._parse(SaveDayRequest, payload, context)
        try:
            data = self.app.save_day(req.datestr, req.raw, should_process=req.process)
        except SecurityError as err:
            self._abort_security_error(err, context)
        return dump_json_bytes(load_dict(DayResponse, data))

    def DiffTask(self, payload: bytes, context: grpc.ServicerContext) -> bytes:
        self._authenticate(context)
        req: DiffTaskRequest = self._parse(DiffTaskRequest, payload, context)
        if req.field not in ("start_diff", "end_diff"):
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                "Field must be 'start_diff' or 'end_diff'.",
            )

        def _build_diff(task: Any) -> dict[str, Any]:
            cur = getattr(task, req.field) or 0
            updated = cur + req.delta
            return {req.field: None if updated == 0 else updated}

        try:
            data = self.app.mutate_task(req.datestr, req.uuid.strip(), _build_diff)
        except SecurityError as err:
            self._abort_security_error(err, context)
        return dump_json_bytes(load_dict(DayResponse, data))

    def AddNote(self, payload: bytes, context: grpc.ServicerContext) -> bytes:
        self._authenticate(context)
        req: AddNoteRequest = self._parse(AddNoteRequest, payload, context)
        if req.mode not in ("replace", "append"):
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                "Mode must be 'replace' or 'append'.",
            )
        cleaned_lines = [
            line.rstrip("\r") + "\n" for line in req.note.splitlines() if line.strip()
        ]

        def _build_note(task: Any) -> dict[str, Any]:
            if req.mode == "append":
                return {"notes": list(task.notes) + cleaned_lines}
            return {"notes": cleaned_lines}

        try:
            data = self.app.mutate_task(req.datestr, req.uuid.strip(), _build_note)
        except SecurityError as err:
            self._abort_security_error(err, context)
        return dump_json_bytes(load_dict(DayResponse, data))

    def ListGoogleTasks(self, payload: bytes, context: grpc.ServicerContext) -> bytes:
        principal, req_id = self._authenticate(context)
        self._parse(EmptyRequest, payload, context)
        try:
            status, body = self.app.call_broker(
                "GET",
                "/broker/v1/tasks/plex",
                principal=principal,
                request_id=req_id,
            )
        except SecurityError as err:
            self._abort_security_error(err, context)
        if status >= 400:
            code = _HTTP_TO_GRPC_STATUS.get(status, grpc.StatusCode.INTERNAL)
            context.abort(code, str(body.get("error", body)))
        return dump_json_bytes(GoogleTasksResponse(tasks=body.get("tasks", [])))

    def PlanCalendarPush(self, payload: bytes, context: grpc.ServicerContext) -> bytes:
        principal, req_id = self._authenticate(context)
        req: PlanCalendarRequest = self._parse(PlanCalendarRequest, payload, context)
        from plex.server.app import _date_for_str

        try:
            path_file = resolve_daily_path(self.app.daily_dir, req.datestr)
            with self.app.file_lock:
                if not path_file.exists():
                    raise SecurityError(
                        404,
                        "day_not_found",
                        f"Daily file {req.datestr} does not exist.",
                    )
                date = _date_for_str(req.datestr)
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
            status, broker_body = self.app.call_broker(
                "POST",
                "/broker/v1/calendar/plan",
                principal=principal,
                request_id=req_id,
                payload={"datestr": req.datestr, "tasks": payload_tasks},
            )
        except SecurityError as err:
            self._abort_security_error(err, context)
        if status >= 400:
            code = _HTTP_TO_GRPC_STATUS.get(status, grpc.StatusCode.INTERNAL)
            context.abort(code, str(broker_body.get("error", broker_body)))
        resp = CalendarPlanResponse(
            plan_id=str(broker_body.get("plan_id", "")),
            digest=str(broker_body.get("digest", "")),
            datestr=req.datestr,
            summary=broker_body.get("summary", {})
            if isinstance(broker_body.get("summary"), dict)
            else {},
            raw=broker_body,
        )
        return dump_json_bytes(resp)

    def CommitCalendarPush(
        self, payload: bytes, context: grpc.ServicerContext
    ) -> bytes:
        principal, req_id = self._authenticate(context)
        req: CommitCalendarRequest = self._parse(
            CommitCalendarRequest, payload, context
        )
        try:
            status, broker_body = self.app.call_broker(
                "POST",
                "/broker/v1/calendar/commit",
                principal=principal,
                request_id=req_id,
                payload={"plan_id": req.plan_id, "digest": req.digest},
            )
        except SecurityError as err:
            self._abort_security_error(err, context)
        if status >= 400:
            code = _HTTP_TO_GRPC_STATUS.get(status, grpc.StatusCode.INTERNAL)
            context.abort(code, str(broker_body.get("error", broker_body)))
        return dump_json_bytes(
            CalendarCommitResponse(
                status=str(broker_body.get("status", "committed")),
                raw=broker_body,
            )
        )

    def WatchDay(
        self, payload: bytes, context: grpc.ServicerContext
    ) -> Iterator[bytes]:
        """Server-streaming RPC: emits an initial snapshot, then pushes updates whenever the day changes."""
        self._authenticate(context)
        req: WatchDayRequest = self._parse(WatchDayRequest, payload, context)
        last_digest: Optional[str] = None
        first = True
        while context.is_active():
            if self._is_killed():
                context.abort(
                    grpc.StatusCode.UNAVAILABLE,
                    "Service disabled by operator kill switch.",
                )
            try:
                data = self.app.load_day(req.datestr)
            except SecurityError as err:
                self._abort_security_error(err, context)
            digest = hashlib.sha256(data["raw"].encode("utf-8")).hexdigest()
            if first or digest != last_digest:
                ev = DayEventResponse(
                    event="snapshot" if first else "updated",
                    sha256=digest,
                    day=load_dict(DayResponse, data),
                )
                yield dump_json_bytes(ev)
                last_digest = digest
                first = False
            time.sleep(req.poll_interval_seconds)


class PlexGrpcServer:
    """Hosts `plex.v1.PlexService` on an internal h2c gRPC port."""

    def __init__(
        self,
        bind_addr: str,
        app_server: "AppServer",
        *,
        max_workers: int = 8,
    ) -> None:
        self.servicer = PlexGrpcServicer(app_server)
        self._server = grpc.server(
            futures.ThreadPoolExecutor(max_workers=max_workers),
            options=[
                ("grpc.max_send_message_length", 16 * 1024 * 1024),
                ("grpc.max_receive_message_length", 16 * 1024 * 1024),
            ],
        )
        handlers = {
            "Health": grpc.unary_unary_rpc_method_handler(self.servicer.Health),
            "ListDays": grpc.unary_unary_rpc_method_handler(self.servicer.ListDays),
            "GetDay": grpc.unary_unary_rpc_method_handler(self.servicer.GetDay),
            "SaveDay": grpc.unary_unary_rpc_method_handler(self.servicer.SaveDay),
            "DiffTask": grpc.unary_unary_rpc_method_handler(self.servicer.DiffTask),
            "AddNote": grpc.unary_unary_rpc_method_handler(self.servicer.AddNote),
            "ListGoogleTasks": grpc.unary_unary_rpc_method_handler(
                self.servicer.ListGoogleTasks
            ),
            "PlanCalendarPush": grpc.unary_unary_rpc_method_handler(
                self.servicer.PlanCalendarPush
            ),
            "CommitCalendarPush": grpc.unary_unary_rpc_method_handler(
                self.servicer.CommitCalendarPush
            ),
            "WatchDay": grpc.unary_stream_rpc_method_handler(self.servicer.WatchDay),
        }
        self._server.add_generic_rpc_handlers(
            (grpc.method_handlers_generic_handler(GRPC_SERVICE_NAME, handlers),)
        )
        self.bound_port = self._server.add_insecure_port(bind_addr)
        if self.bound_port == 0:
            raise RuntimeError(f"Failed to bind Plex gRPC server on {bind_addr}")

    def start(self) -> None:
        self._server.start()

    def stop(self, grace: float = 1.0) -> None:
        self._server.stop(grace).wait()
