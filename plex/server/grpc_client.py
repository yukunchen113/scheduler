"""Typed Pydantic gRPC client & CLI for Plex (works over TLS through Tailscale Gateway).

Usage as Python SDK:
    from plex.server.grpc_client import PlexGrpcClient

    with PlexGrpcClient("plex-ingress.<tailnet>.ts.net:443", tls=True) as client:
        print(client.health())
        days = client.list_days()
        day = client.get_day("2026-12-30")
        for event in client.watch_day("2026-12-30"):
            print(event.event, event.sha256)

Usage as CLI:
    python3 -m plex.server.grpc_client --target plex-ingress.<tailnet>.ts.net:443 health
    python3 -m plex.server.grpc_client --target plex-ingress.<tailnet>.ts.net:443 days
    python3 -m plex.server.grpc_client --target plex-ingress.<tailnet>.ts.net:443 get-day 2026-12-30
    python3 -m plex.server.grpc_client --target plex-ingress.<tailnet>.ts.net:443 google-tasks
    python3 -m plex.server.grpc_client --target plex-ingress.<tailnet>.ts.net:443 watch-day 2026-12-30
"""

from __future__ import annotations

import argparse
import json
from typing import Iterator, Optional, Type, TypeVar

import grpc
from pydantic import BaseModel

from plex.server.grpc_server import GRPC_SERVICE_NAME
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
    dump_dict,
    dump_json_bytes,
    load_json_bytes,
)

TResp = TypeVar("TResp", bound=BaseModel)


class PlexGrpcClient:
    """Typed Pydantic gRPC client for `/plex.v1.PlexService/*`."""

    def __init__(
        self,
        target: str,
        *,
        tls: bool = True,
        app_id: str = "plex",
        bearer_token: Optional[str] = None,
        extra_metadata: Optional[list[tuple[str, str]]] = None,
        timeout: float = 15.0,
    ) -> None:
        self.target = target
        self.timeout = timeout
        opts = [
            ("grpc.max_send_message_length", 16 * 1024 * 1024),
            ("grpc.max_receive_message_length", 16 * 1024 * 1024),
        ]
        if tls:
            self._channel = grpc.secure_channel(
                target, grpc.ssl_channel_credentials(), options=opts
            )
        else:
            self._channel = grpc.insecure_channel(target, options=opts)

        self._base_md: list[tuple[str, str]] = []
        if app_id:
            self._base_md.append(("x-platform-app", app_id))
        if bearer_token:
            self._base_md.append(("authorization", f"Bearer {bearer_token.strip()}"))
        if extra_metadata:
            self._base_md.extend(extra_metadata)

    def close(self) -> None:
        self._channel.close()

    def __enter__(self) -> "PlexGrpcClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _unary(
        self,
        method: str,
        request: BaseModel,
        resp_cls: Type[TResp],
        *,
        timeout: Optional[float] = None,
    ) -> TResp:
        full_method = f"/{GRPC_SERVICE_NAME}/{method}"
        rpc = self._channel.unary_unary(
            full_method,
            request_serializer=dump_json_bytes,
            response_deserializer=lambda b: load_json_bytes(resp_cls, b),
        )
        return rpc(
            request,
            metadata=self._base_md,
            timeout=timeout if timeout is not None else self.timeout,
        )

    def health(self) -> HealthResponse:
        return self._unary("Health", EmptyRequest(), HealthResponse)

    def list_days(self) -> DayListResponse:
        return self._unary("ListDays", EmptyRequest(), DayListResponse)

    def get_day(self, datestr: str) -> DayResponse:
        return self._unary("GetDay", GetDayRequest(datestr=datestr), DayResponse)

    def save_day(self, datestr: str, raw: str, *, process: bool = True) -> DayResponse:
        return self._unary(
            "SaveDay",
            SaveDayRequest(datestr=datestr, raw=raw, process=process),
            DayResponse,
        )

    def diff_task(
        self,
        datestr: str,
        uuid: str,
        delta: int,
        *,
        field: str = "end_diff",
    ) -> DayResponse:
        return self._unary(
            "DiffTask",
            DiffTaskRequest(datestr=datestr, uuid=uuid, field=field, delta=delta),
            DayResponse,
        )

    def add_note(
        self,
        datestr: str,
        uuid: str,
        note: str,
        *,
        mode: str = "replace",
    ) -> DayResponse:
        return self._unary(
            "AddNote",
            AddNoteRequest(datestr=datestr, uuid=uuid, note=note, mode=mode),
            DayResponse,
        )

    def list_google_tasks(self) -> GoogleTasksResponse:
        return self._unary("ListGoogleTasks", EmptyRequest(), GoogleTasksResponse)

    def plan_calendar_push(self, datestr: str) -> CalendarPlanResponse:
        return self._unary(
            "PlanCalendarPush",
            PlanCalendarRequest(datestr=datestr),
            CalendarPlanResponse,
        )

    def commit_calendar_push(
        self, datestr: str, plan_id: str, digest: str
    ) -> CalendarCommitResponse:
        return self._unary(
            "CommitCalendarPush",
            CommitCalendarRequest(datestr=datestr, plan_id=plan_id, digest=digest),
            CalendarCommitResponse,
        )

    def watch_day(
        self,
        datestr: str,
        *,
        poll_interval_seconds: float = 0.25,
        timeout: Optional[float] = None,
    ) -> Iterator[DayEventResponse]:
        full_method = f"/{GRPC_SERVICE_NAME}/WatchDay"
        rpc = self._channel.unary_stream(
            full_method,
            request_serializer=dump_json_bytes,
            response_deserializer=lambda b: load_json_bytes(DayEventResponse, b),
        )
        req = WatchDayRequest(
            datestr=datestr, poll_interval_seconds=poll_interval_seconds
        )
        yield from rpc(req, metadata=self._base_md, timeout=timeout)


def main() -> None:
    parser = argparse.ArgumentParser(description="Plex gRPC CLI (Pydantic-validated)")
    parser.add_argument(
        "--target",
        required=True,
        help="Gateway gRPC host:port (e.g. plex-ingress.<tailnet>.ts.net:443)",
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="Use plaintext h2c channel (local tests only)",
    )
    parser.add_argument("--app-id", default="plex")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("health")
    sub.add_parser("days")
    sub.add_parser("google-tasks")

    gd = sub.add_parser("get-day")
    gd.add_argument("datestr")

    wd = sub.add_parser("watch-day")
    wd.add_argument("datestr")
    wd.add_argument(
        "--limit", type=int, default=0, help="Stop after N events (0=forever)"
    )

    args = parser.parse_args()
    with PlexGrpcClient(args.target, tls=not args.insecure, app_id=args.app_id) as cli:
        if args.cmd == "health":
            print(json.dumps(dump_dict(cli.health()), indent=2))
        elif args.cmd == "days":
            print(json.dumps(dump_dict(cli.list_days()), indent=2))
        elif args.cmd == "google-tasks":
            print(json.dumps(dump_dict(cli.list_google_tasks()), indent=2))
        elif args.cmd == "get-day":
            print(json.dumps(dump_dict(cli.get_day(args.datestr)), indent=2))
        elif args.cmd == "watch-day":
            count = 0
            for ev in cli.watch_day(args.datestr):
                print(json.dumps(dump_dict(ev)))
                count += 1
                if args.limit and count >= args.limit:
                    break


if __name__ == "__main__":
    main()
