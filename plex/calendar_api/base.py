import functools
import os
import random
from datetime import datetime, timedelta

from gcsa.event import Event
from gcsa.google_calendar import GoogleCalendar

from plex.config import get_calendar_email, get_credentials_path, get_token_pickle_path

EVENT_ID_ENCODING = "0123456789abcdefghijklmnopqrstuv"
# added to the start of the uuid. Chars must be a part of EVENT_ID_ENCODING
CALENDAR_EVENT_IDENTIFIER = "ple88ple88ple88ple88ple88ple88"
GENERATED_EVENT_ID_LENGTH = 888


def validate_event_id(event_id: str):
    assert len(event_id) < 1024
    for char in event_id:
        assert (
            char in EVENT_ID_ENCODING
        ), f"Char in '{event_id}' is '{char}' but must be one of {EVENT_ID_ENCODING}"


@functools.cache
def get_calendar():
    email = get_calendar_email()
    creds_path = get_credentials_path()
    token_path = get_token_pickle_path()
    non_interactive = os.environ.get("PLEX_NON_INTERACTIVE", "").lower() in {
        "1",
        "true",
        "yes",
    }
    if non_interactive:
        import pickle

        from google.auth.transport.requests import Request

        if not os.path.exists(token_path):
            raise PermissionError(
                "Google Calendar OAuth token not found in non-interactive mode. "
                "Run 'plex --authenticate' on the host."
            )
        with open(token_path, "rb") as f:
            creds = pickle.load(f)
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
                try:
                    os.makedirs(os.path.dirname(token_path), exist_ok=True)
                    with open(token_path, "wb") as f:
                        pickle.dump(creds, f)
                except OSError as err:
                    print(f"Warning: Could not persist refreshed Calendar token: {err}")
            else:
                raise PermissionError(
                    "Google Calendar OAuth token expired and cannot be refreshed. "
                    "Run 'plex --authenticate' on the host."
                )
        return GoogleCalendar(
            default_calendar=email, credentials=creds, save_token=False
        )

    if not os.path.exists(token_path) and not os.path.exists(creds_path):
        raise FileNotFoundError(
            "Google Calendar credentials not found. Run 'plex setup' to configure Google Calendar sync, "
            "or use '--is_skip_calendar' for local offline planning."
        )
    return GoogleCalendar(
        default_calendar=email, credentials_path=creds_path, token_path=token_path
    )


def generate_event_id(additional_id: str = "") -> str:
    event_id = (
        CALENDAR_EVENT_IDENTIFIER
        + additional_id
        + "".join(
            [random.choice(EVENT_ID_ENCODING) for _ in range(GENERATED_EVENT_ID_LENGTH)]
        )
    )
    validate_event_id(event_id)
    return event_id


def is_event_is_plex_generated_event(event: Event, additional_id: str = "") -> bool:
    return event.id.startswith(CALENDAR_EVENT_IDENTIFIER + additional_id)


def create_calendar_event(
    summary: str, start: datetime, end: datetime, notes: str = "", date_id: str = ""
) -> str:
    event_id = generate_event_id(date_id)
    event = Event(
        summary=summary,
        start=start,
        end=end,
        event_id=event_id,
        minutes_before_popup_reminder=0,
        description=notes,
    )
    get_calendar().add_event(event)
    return event_id


def update_calendar_event(
    event_id: str,
    summary: str,
    start: datetime,
    end: datetime,
    notes: str = "",
    date_id: str = "",
) -> None:
    event = Event(
        summary=summary,
        start=start,
        end=end,
        event_id=event_id,
        minutes_before_popup_reminder=0,
        description=notes,
    )
    get_calendar().update_event(event)


def get_all_plex_calendar_events(min_date: datetime, date_id: str = "") -> list[Event]:
    events = [
        i
        for i in get_calendar().get_events(time_min=min_date)
        if is_event_is_plex_generated_event(i, date_id)
    ]
    return events


def get_event(event_id: str) -> Event:
    return get_calendar().get_event(event_id)


def delete_calendar_event(
    event: Event = None,
) -> None:
    get_calendar().delete_event(event)
