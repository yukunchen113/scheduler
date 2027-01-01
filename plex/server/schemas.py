"""Pydantic request/response schemas for Plex gRPC & HTTP APIs (Pydantic v1 & v2 compatible)."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, List, Optional, Type, TypeVar

from pydantic import BaseModel, Field

try:
    from pydantic import field_validator as _v2_field_validator

    _PYDANTIC_V2 = True
except ImportError:  # pragma: no cover - Pydantic v1 compatibility
    from pydantic import validator as _v1_validator

    _PYDANTIC_V2 = False

TModel = TypeVar("TModel", bound=BaseModel)

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_RAW_DAY_BYTES = 200_000
MAX_NOTE_CHARS = 4_000


def _validate_datestr_value(v: str) -> str:
    if not isinstance(v, str) or not DATE_RE.match(v):
        raise ValueError("Date must match YYYY-MM-DD.")
    datetime.strptime(v, "%Y-%m-%d")
    return v


def _datestr_validator(*fields: str) -> Any:
    if _PYDANTIC_V2:
        return _v2_field_validator(*fields)(
            classmethod(lambda cls, v: _validate_datestr_value(v))
        )
    return _v1_validator(*fields, allow_reuse=True)(
        lambda cls, v: _validate_datestr_value(v)
    )


def dump_json_bytes(model: BaseModel) -> bytes:
    """Serialize any Pydantic model to UTF-8 JSON bytes for gRPC wire framing."""
    if _PYDANTIC_V2:
        return model.model_dump_json().encode("utf-8")
    return model.json().encode("utf-8")


def load_json_bytes(model_cls: Type[TModel], payload: bytes) -> TModel:
    """Validate and deserialize UTF-8 JSON bytes from gRPC wire framing into `model_cls`."""
    raw = payload.decode("utf-8") if payload else "{}"
    if _PYDANTIC_V2:
        return model_cls.model_validate_json(raw)
    return model_cls.parse_raw(raw)


def load_dict(model_cls: Type[TModel], data: dict[str, Any]) -> TModel:
    if _PYDANTIC_V2:
        return model_cls.model_validate(data)
    return model_cls.parse_obj(data)


def dump_dict(model: BaseModel) -> dict[str, Any]:
    if _PYDANTIC_V2:
        return model.model_dump()
    return model.dict()


class EmptyRequest(BaseModel):
    pass


class HealthResponse(BaseModel):
    status: str = "ok"
    service: str = "plex-app"
    kill_switch: bool = False
    grpc_enabled: bool = True


class DayListResponse(BaseModel):
    days: List[str] = Field(default_factory=list)


class TaskModel(BaseModel):
    name: str
    uuid: Optional[str] = None
    time: Optional[int] = None
    start: Optional[str] = None
    end: Optional[str] = None
    start_diff: Optional[int] = None
    end_diff: Optional[int] = None
    notes: List[str] = Field(default_factory=list)
    indentation_level: int = 0
    subtaskgroups: List["TaskGroupModel"] = Field(default_factory=list)


class TaskGroupModel(BaseModel):
    start: Optional[str] = None
    end: Optional[str] = None
    user_specified_start: Optional[str] = None
    user_specified_end: Optional[str] = None
    notes: List[str] = Field(default_factory=list)
    tasks: List[TaskModel] = Field(default_factory=list)


if _PYDANTIC_V2:
    TaskModel.model_rebuild()
    TaskGroupModel.model_rebuild()
else:  # pragma: no cover - Pydantic v1
    TaskModel.update_forward_refs(TaskGroupModel=TaskGroupModel)
    TaskGroupModel.update_forward_refs(TaskModel=TaskModel)


class GetDayRequest(BaseModel):
    datestr: str

    _check_date = _datestr_validator("datestr")


class DayResponse(BaseModel):
    datestr: str
    exists: bool
    raw: str = ""
    taskgroups: List[TaskGroupModel] = Field(default_factory=list)


class SaveDayRequest(BaseModel):
    datestr: str
    raw: str = Field(..., max_length=MAX_RAW_DAY_BYTES)
    process: bool = True

    _check_date = _datestr_validator("datestr")


class DiffTaskRequest(BaseModel):
    datestr: str
    uuid: str = Field(..., min_length=1, max_length=128)
    field: str = Field(default="end_diff")
    delta: int = Field(..., ge=-240, le=240)

    _check_date = _datestr_validator("datestr")


class AddNoteRequest(BaseModel):
    datestr: str
    uuid: str = Field(..., min_length=1, max_length=128)
    note: str = Field(..., max_length=MAX_NOTE_CHARS)
    mode: str = Field(default="replace")

    _check_date = _datestr_validator("datestr")


class GoogleTaskItem(BaseModel):
    title: str
    notes: Optional[str] = None
    due: Optional[str] = None
    status: Optional[str] = None
    id: Optional[str] = None


class GoogleTasksResponse(BaseModel):
    tasks: List[dict[str, Any]] = Field(default_factory=list)


class PlanCalendarRequest(BaseModel):
    datestr: str

    _check_date = _datestr_validator("datestr")


class CalendarPlanResponse(BaseModel):
    plan_id: str
    digest: str
    datestr: str
    summary: dict[str, Any] = Field(default_factory=dict)
    raw: dict[str, Any] = Field(default_factory=dict)


class CommitCalendarRequest(BaseModel):
    datestr: str
    plan_id: str = Field(..., min_length=1, max_length=128)
    digest: str = Field(..., min_length=16, max_length=128)

    _check_date = _datestr_validator("datestr")


class CalendarCommitResponse(BaseModel):
    status: str = "committed"
    raw: dict[str, Any] = Field(default_factory=dict)


class WatchDayRequest(BaseModel):
    datestr: str
    poll_interval_seconds: float = Field(default=0.25, ge=0.05, le=10.0)

    _check_date = _datestr_validator("datestr")


class DayEventResponse(BaseModel):
    event: str  # "snapshot" | "updated"
    sha256: str
    day: DayResponse
