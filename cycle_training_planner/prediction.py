from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import isfinite

from .progress import overlapping_rides


RECENT_DAYS = 90
SECTION_DISTANCE_KM = 0.2
MIN_EVENT_STOP_SAMPLES = 3
MIN_EVENT_TRACK_COVERAGE = 0.5


@dataclass(frozen=True)
class FinishTimePrediction:
    moving_hours: float
    stop_hours: float
    elapsed_hours: float
    moving_speed_kph: float
    speed_basis: str
    speed_ride_count: int
    stop_basis: str
    event_stop_ride_count: int
    confidence: str
    notes: tuple


def _quantile(values, quantile):
    ordered = sorted(values)
    if not ordered:
        return None
    position = (len(ordered) - 1) * quantile
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    fraction = position - low
    return ordered[low] + (ordered[high] - ordered[low]) * fraction


def _section_speeds_by_ride(sections):
    speeds = defaultdict(list)
    for session_id, _, speed in sections:
        if isinstance(speed, (int, float)) and isfinite(speed) and speed > 0:
            speeds[session_id].append(float(speed))
    return {
        session_id: (len(values) / sum(1 / speed for speed in values), len(values))
        for session_id, values in speeds.items()
    }


def _route_comparable_ids(candidate_ids, rides_by_id, route_ascent_per_km):
    if route_ascent_per_km is None:
        return candidate_ids, False
    comparable = [
        session_id for session_id in candidate_ids
        if rides_by_id[session_id].ascent_m is not None
        and rides_by_id[session_id].distance_km is not None
        and rides_by_id[session_id].ascent_m / rides_by_id[session_id].distance_km >= route_ascent_per_km
    ]
    return (comparable, True) if comparable else (candidate_ids, False)


def predict_elapsed_time(route, rides, sections, today=None, now=None, excluded_session_ids=()):
    distance_km = route.get("distance_km")
    ascent_m = route.get("ascent_m")
    if not isinstance(distance_km, (int, float)) or not isfinite(distance_km) or distance_km <= 0:
        raise ValueError("The route needs a positive, valid distance to estimate its finish time.")
    if ascent_m is not None and (
        not isinstance(ascent_m, (int, float)) or not isfinite(ascent_m) or ascent_m < 0
    ):
        raise ValueError("The route ascent must be a non-negative number or unavailable.")

    today = today or date.today()
    now = now or datetime.now().astimezone()
    excluded = set(excluded_session_ids)
    overlap_ids = {
        ride.source_id
        for first, second in overlapping_rides(rides)
        for ride in (first, second)
    }
    valid_rides = {}
    for ride in rides:
        if (
            ride.source_id in excluded or ride.source_id in overlap_ids
            or ride.start is None or ride.start.date() > today
            or ride.distance_km is None or ride.distance_km <= 0
            or ride.elapsed_ms is None or ride.elapsed_ms <= 0
        ):
            continue
        end = ride.start + timedelta(milliseconds=ride.elapsed_ms)
        compare_now = now if end.tzinfo is not None else now.replace(tzinfo=None)
        if end <= compare_now:
            valid_rides[ride.source_id] = ride
    if not valid_rides:
        return None

    section_stats = _section_speeds_by_ride(sections)
    section_speeds = {session_id: speed for session_id, (speed, _) in section_stats.items()}
    section_ids = set(section_speeds) & valid_rides.keys()
    cutoff = today - timedelta(days=RECENT_DAYS - 1)
    recent_section_ids = [
        session_id for session_id in section_ids
        if valid_rides[session_id].start.date() >= cutoff
    ]
    all_section_ids = list(section_ids)
    recent_ride_ids = [
        session_id for session_id, ride in valid_rides.items()
        if ride.start.date() >= cutoff
    ]
    route_ascent_per_km = ascent_m / distance_km if ascent_m is not None else None
    notes = ["No route grade profile is available; route difficulty is matched using total ascent per kilometre."]
    used_recent_sections = bool(recent_section_ids)

    if recent_section_ids:
        speed_candidates = recent_section_ids
        speed_quantile = 0.25
        speed_basis = f"lower-quartile gradient-section speed from the last {RECENT_DAYS} days"
    elif all_section_ids:
        speed_candidates = all_section_ids
        speed_quantile = 0.10
        speed_basis = "lower-decile historical gradient-section speed"
        notes.append("No usable gradient sections were recorded in the last 90 days; a slower historical pace is used.")
    else:
        elapsed_speeds = {
            session_id: ride.distance_km * 3_600_000 / ride.elapsed_ms
            for session_id, ride in valid_rides.items()
        }
        recent_elapsed_ids = [
            session_id for session_id in recent_ride_ids if elapsed_speeds[session_id] > 0
        ]
        if recent_elapsed_ids:
            speed_candidates = recent_elapsed_ids
            speed_quantile = 0.10
            speed_basis = "lower-decile recent elapsed speed; GPS gradient sections are unavailable"
            notes.append("No recent GPS gradient sections are available; the cautious speed fallback includes recorded stops.")
        else:
            speed_candidates = [
                session_id for session_id, speed in elapsed_speeds.items() if speed > 0
            ]
            speed_quantile = 0.10
            speed_basis = "lower-decile historical elapsed speed; GPS gradient sections are unavailable"
            notes.append("No recent ride speeds are available; a slower historical elapsed pace is used.")

    speed_candidates, matched_route_difficulty = _route_comparable_ids(
        speed_candidates, valid_rides, route_ascent_per_km
    )
    if not matched_route_difficulty:
        if route_ascent_per_km is None:
            notes.append("Route ascent is unavailable, so the estimate cannot match rides by climbing difficulty.")
        else:
            notes.append("No recorded ride matched or exceeded this route's ascent per kilometre; a cautious lower-tail pace is used.")

    if section_ids:
        candidate_speeds = [section_speeds[session_id] for session_id in speed_candidates]
    else:
        candidate_speeds = [
            valid_rides[session_id].distance_km * 3_600_000 / valid_rides[session_id].elapsed_ms
            for session_id in speed_candidates
        ]
    moving_speed = _quantile(candidate_speeds, speed_quantile)
    if moving_speed is None or moving_speed <= 0:
        return None

    moving_hours = distance_km / moving_speed
    planned_stops = moving_hours * 5 / 60
    if distance_km >= 100:
        planned_stops += 0.5
    if distance_km >= 200:
        planned_stops += 0.5

    event_stop_rates = []
    for session_id, ride in valid_rides.items():
        if (
            ride.category.strip().casefold() != "event"
            or session_id not in section_speeds
            or session_id not in section_ids
        ):
            continue
        coverage = min(
            1.0, section_stats[session_id][1] * SECTION_DISTANCE_KM / ride.distance_km
        )
        if coverage < MIN_EVENT_TRACK_COVERAGE:
            continue
        ride_moving_hours = ride.distance_km / section_speeds[session_id]
        ride_elapsed_hours = ride.elapsed_ms / 3_600_000
        if ride_moving_hours > 0 and ride_elapsed_hours > ride_moving_hours:
            event_stop_rates.append((ride_elapsed_hours - ride_moving_hours) / ride_moving_hours * 60)

    if len(event_stop_rates) >= MIN_EVENT_STOP_SAMPLES:
        event_stop_rate = _quantile(event_stop_rates, 0.75)
        event_stops = moving_hours * event_stop_rate / 60
        stop_hours = max(planned_stops, event_stops)
        stop_basis = "the larger of the planned breaks and the upper-quartile Event-record stop rate"
        stop_ride_count = len(event_stop_rates)
    else:
        stop_hours = planned_stops
        stop_basis = "5 minutes per moving hour, plus lunch and tea stops"
        stop_ride_count = len(event_stop_rates)
        notes.append(
            "Fewer than three Event rides had enough GPS data to estimate stop time; "
            "the planned break allowance is used."
        )

    if not used_recent_sections or len(speed_candidates) < 3 or not matched_route_difficulty or not section_ids:
        confidence = "Low"
    else:
        confidence = "Moderate"

    return FinishTimePrediction(
        moving_hours=moving_hours,
        stop_hours=stop_hours,
        elapsed_hours=moving_hours + stop_hours,
        moving_speed_kph=moving_speed,
        speed_basis=speed_basis,
        speed_ride_count=len(speed_candidates),
        stop_basis=stop_basis,
        event_stop_ride_count=stop_ride_count,
        confidence=confidence,
        notes=tuple(notes),
    )
