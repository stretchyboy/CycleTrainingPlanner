import json
from datetime import date, datetime, time
from pathlib import Path

from googleapiclient.errors import HttpError

from .progress import overlapping_rides, ride_contribution
from .sync_state import save_private_json


def _read_state(path):
    if not path.exists():
        return {"version": 1, "calendars": {}}
    with path.open(encoding="utf-8") as source:
        state = json.load(source)
    if not isinstance(state, dict) or state.get("version") != 1 or not isinstance(state.get("calendars"), dict):
        raise ValueError("Google Calendar sync state is invalid; restore it before syncing.")
    return state


def calendar_start_date(data_dir, calendar_id):
    state = _read_state(Path(data_dir) / "calendar-sync.json")
    dates = state.get("first_dates", {})
    if not isinstance(dates, dict):
        raise ValueError("Google Calendar sync state is invalid; restore it before syncing.")
    value = dates.get(calendar_id)
    return date.fromisoformat(value) if value else date.today()


def last_calendar_id(data_dir):
    state = _read_state(Path(data_dir) / "calendar-sync.json")
    if "last_calendar_id" in state:
        value = state["last_calendar_id"]
    else:
        value = next(reversed(state["calendars"]), "primary")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Google Calendar sync state has an invalid last calendar ID.")
    return value


def _get_event(service, calendar_id, event_id):
    try:
        return service.events().get(calendarId=calendar_id, eventId=event_id).execute()
    except HttpError as exc:
        if exc.resp.status != 404:
            raise
        return None


def _check_event(event, ride):
    fields = event.get("extendedProperties", {}).get("private", {})
    if (fields.get("cyclePlannerRide") != str(ride.source_id)
            or fields.get("cyclePlannerStartMs") != str(round(ride.start.timestamp() * 1000))):
        raise ValueError(f"Calendar event for ride #{ride.source_id} has conflicting identity; review it before syncing.")
    if event.get("status") == "cancelled":
        raise ValueError(f"Calendar event for ride #{ride.source_id} was deleted; review it before syncing.")


def sync_ride_events(service, data_dir, calendar_id, rides, progress, since, today=None):
    now = datetime.combine(today, time.max).astimezone() if today is not None else datetime.now().astimezone()
    today = today or now.date()
    if not calendar_id.strip():
        raise ValueError("Enter a Google Calendar ID.")
    if since > today:
        raise ValueError("The first ride date cannot be in the future.")
    candidates = [ride for ride in rides if ride.start is not None and since <= ride.start.date() <= today]
    for ride in candidates:
        if ride.distance_km is None or ride.elapsed_ms is None:
            raise ValueError(f"Ride #{ride.source_id} has missing distance or duration; review it before syncing.")
        if ride.start.timestamp() + ride.elapsed_ms / 1000 > now.timestamp():
            raise ValueError(f"Ride #{ride.source_id} has not ended; sync it after it finishes.")
    candidate_ids = {ride.source_id for ride in candidates}
    for first, second in overlapping_rides(rides):
        if first.source_id in candidate_ids or second.source_id in candidate_ids:
            raise ValueError(f"Rides #{first.source_id} and #{second.source_id} overlap; review them before syncing.")
    path = Path(data_dir) / "calendar-sync.json"
    state = _read_state(path)
    entries = state["calendars"].setdefault(calendar_id, {})
    if not isinstance(entries, dict):
        raise ValueError("Google Calendar sync state is invalid; restore it before syncing.")
    dates = state.setdefault("first_dates", {})
    if not isinstance(dates, dict):
        raise ValueError("Google Calendar sync state is invalid; restore it before syncing.")
    dates[calendar_id] = since.isoformat()
    state["last_calendar_id"] = calendar_id
    save_private_json(path, state)
    created = skipped = 0
    for ride in candidates:
        event_id = f"ctpride{ride.source_id:x}"
        key = str(ride.source_id)
        if key in entries and entries[key] != event_id:
            raise ValueError(f"Calendar mapping for ride #{ride.source_id} conflicts with its ID.")
        event = _get_event(service, calendar_id, event_id)
        if event is not None:
            _check_event(event, ride)
            skipped += 1
        else:
            if key in entries:
                raise ValueError(f"Calendar event for ride #{ride.source_id} is missing; review it before syncing.")
            description = [
                f"Category: {ride.category}",
                f"Distance: {ride.distance_km:g} km",
                f"Ascent: {ride.ascent_m:g} m" if ride.ascent_m is not None else "Ascent: unavailable",
                *ride_contribution(ride, progress),
            ]
            end = datetime.fromtimestamp(ride.start.timestamp() + ride.elapsed_ms / 1000).astimezone()
            body = {
                "id": event_id,
                "summary": f"Cycling: {ride.title}",
                "description": "\n".join(description),
                "start": {"dateTime": ride.start.isoformat()},
                "end": {"dateTime": end.isoformat()},
                "visibility": "private",
                "transparency": "transparent",
                "extendedProperties": {"private": {
                    "cyclePlannerRide": key,
                    "cyclePlannerStartMs": str(round(ride.start.timestamp() * 1000)),
                }},
            }
            try:
                service.events().insert(calendarId=calendar_id, body=body).execute()
                created += 1
            except HttpError as exc:
                if exc.resp.status != 409:
                    raise
                event = _get_event(service, calendar_id, event_id)
                if event is None:
                    raise
                _check_event(event, ride)
                skipped += 1
        entries[key] = event_id
        save_private_json(path, state)
    return created, skipped
