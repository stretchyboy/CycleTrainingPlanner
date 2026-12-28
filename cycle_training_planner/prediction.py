from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import floor, isfinite, log1p

from .progress import overlapping_rides


RECENT_DAYS = 90
DEFAULT_LUNCH_STOP_MINUTES = 30
LATER_MEAL_STOP_MINUTES = 30
SLOWDOWN_START_KM = 100
DEFAULT_SLOWDOWN_PERCENT = 1.5
MAX_SLOWDOWN_PERCENT = 20


def _moving_hours(distance_km, speed_kph, slowdown_percent):
    rate = slowdown_percent / 1000  # fraction of speed lost per km
    if rate == 0 or distance_km <= SLOWDOWN_START_KM:
        return distance_km / speed_kph
    maximum = MAX_SLOWDOWN_PERCENT / 100
    ramp_km = min(distance_km - SLOWDOWN_START_KM, maximum / rate)
    steady_km = distance_km - SLOWDOWN_START_KM - ramp_km
    return (
        SLOWDOWN_START_KM
        - log1p(-rate * ramp_km) / rate
        + steady_km / (1 - maximum)
    ) / speed_kph


@dataclass(frozen=True)
class FinishTimePrediction:
    moving_hours: float
    stop_hours: float
    elapsed_hours: float
    moving_speed_kph: float
    speed_basis: str
    speed_ride_count: int
    stop_basis: str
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


def _route_matched_ids(candidate_ids, rides_by_id, distance_km, ascent_m):
    if ascent_m is None:
        return []
    distance_tolerance = distance_km * 0.05
    ascent_tolerance = max(50, ascent_m * 0.10)
    return [
        session_id for session_id in candidate_ids
        if rides_by_id[session_id].distance_km is not None
        and rides_by_id[session_id].ascent_m is not None
        and abs(rides_by_id[session_id].distance_km - distance_km) <= distance_tolerance
        and abs(rides_by_id[session_id].ascent_m - ascent_m) <= ascent_tolerance
    ]


def _planned_stop_allowance(
    distance_km,
    moving_hours,
    moving_speed_kph,
    elapsed_speed_includes_stops,
    lunch_stop_minutes,
    slowdown_percent,
):
    meal_stops = []
    if distance_km >= 100 and lunch_stop_minutes:
        meal_stops.append((80, lunch_stop_minutes, "lunch"))
    if distance_km >= 200:
        meal_stops.append((160, LATER_MEAL_STOP_MINUTES, "meal"))

    meal_hours = sum(minutes for _, minutes, _ in meal_stops) / 60
    short_break_count = 0
    if not elapsed_speed_includes_stops:
        final_break_hour = floor(moving_hours - 0.25)
        meal_windows = [
            (
                arrival - 0.5,
                arrival + minutes / 60,
            )
            for arrival, minutes in (
                (_moving_hours(distance, moving_speed_kph, slowdown_percent), minutes)
                for distance, minutes, _ in meal_stops
            )
        ]
        short_break_count = sum(
            not any(start <= hour <= end for start, end in meal_windows)
            for hour in range(1, max(0, final_break_hour) + 1)
        )

    stop_hours = meal_hours + short_break_count * 5 / 60
    if not elapsed_speed_includes_stops:
        short_basis = (
            f"{short_break_count} discrete 5-minute short break(s), skipping the final "
            "15 minutes and breaks shortly before or during a meal"
        )
    else:
        short_basis = "routine stops are included in the elapsed-speed fallback"
    if meal_stops:
        meal_basis = ", ".join(
            f"{minutes}-minute {kind} stop around {distance} km"
            for distance, minutes, kind in meal_stops
        )
    else:
        meal_basis = "no planned meal stop"
    return stop_hours, f"{short_basis}; {meal_basis}."


def predict_elapsed_time(
    route,
    rides,
    sections,
    today=None,
    now=None,
    excluded_session_ids=(),
    lunch_stop_minutes=DEFAULT_LUNCH_STOP_MINUTES,
    slowdown_percent=DEFAULT_SLOWDOWN_PERCENT,
    profile_speed_kph=None,
):
    distance_km = route.get("distance_km")
    ascent_m = route.get("ascent_m")
    if not isinstance(distance_km, (int, float)) or not isfinite(distance_km) or distance_km <= 0:
        raise ValueError("The route needs a positive, valid distance to estimate its finish time.")
    if ascent_m is not None and (
        not isinstance(ascent_m, (int, float)) or not isfinite(ascent_m) or ascent_m < 0
    ):
        raise ValueError("The route ascent must be a non-negative number or unavailable.")
    if type(lunch_stop_minutes) is not int or lunch_stop_minutes < 0:
        raise ValueError("The lunch stop length must be a non-negative whole number of minutes.")
    if not isfinite(slowdown_percent) or slowdown_percent < 0:
        raise ValueError("The long-ride slowdown must be a non-negative percentage.")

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
    notes = [
        "This estimate uses only the route's distance and total ascent, not where the hills are. "
        "Training rides are matched by distance and ascent when close, otherwise by total "
        "ascent per kilometre."
    ]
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
            notes.append(
                "No recent ride speeds are available; a slower historical elapsed pace is used."
            )

    route_matches = _route_matched_ids(
        speed_candidates, valid_rides, distance_km, ascent_m
    )
    if route_matches:
        speed_candidates = route_matches
        matched_route_difficulty = True
        speed_basis = f"{speed_basis}; similar distance and ascent prioritized"
    else:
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
    if profile_speed_kph and section_ids:
        # Riding the actual hills replaces matching whole rides by total ascent.
        moving_speed = profile_speed_kph
        matched_route_difficulty = True
        speed_candidates = recent_section_ids or all_section_ids
        pace = (
            f"your upper-quartile gradient speeds from the last {RECENT_DAYS} days"
            if used_recent_sections else "cautious gradient speeds from older rides"
        )
        speed_basis = f"hill by hill along the route at {pace}"
        notes = [] if used_recent_sections else [
            "No usable gradient sections were recorded in the last 90 days; a slower historical pace is used."
        ]

    moving_hours = _moving_hours(distance_km, moving_speed, slowdown_percent)
    if slowdown_percent and distance_km > SLOWDOWN_START_KM:
        extra_minutes = round((moving_hours - distance_km / moving_speed) * 60)
        notes.append(
            f"Includes about {extra_minutes} minutes for slowing down: {slowdown_percent:g}% "
            f"per 10 km after {SLOWDOWN_START_KM} km, up to {MAX_SLOWDOWN_PERCENT}%. This is "
            "an adjustable cautious allowance, not a measured rate."
        )
    stop_hours, stop_basis = _planned_stop_allowance(
        distance_km,
        moving_hours,
        moving_speed,
        not bool(section_ids),
        lunch_stop_minutes,
        slowdown_percent,
    )
    if not section_ids:
        notes.append(
            "Elapsed-speed fallback already includes routine stops; no additional short-break "
            "time is added."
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
        confidence=confidence,
        notes=tuple(notes),
    )
