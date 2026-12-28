import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from math import isfinite
from pathlib import Path


@dataclass(frozen=True)
class Ride:
    source_id: int
    title: str
    category: str
    start: datetime | None
    elapsed_ms: int | None
    distance_km: float | None
    ascent_m: float | None
    max_speed_kph: float | None = None
    average_heart_rate_bpm: float | None = None
    max_heart_rate_bpm: float | None = None


def _source_metric(value, minimum, maximum):
    if not isinstance(value, (int, float)) or not isfinite(value) or not minimum <= value <= maximum:
        return None
    return float(value)


def rides_from_backup(path):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        tabs = db.execute("SELECT tab_index, title FROM tabs").fetchall()
        categories = {}
        for index, title in tabs:
            if index in categories:
                raise ValueError(f"BikeComputer category index {index} is duplicated.")
            categories[index] = (title or "").strip()
        session_columns = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
        optional_metrics = ("topspeed", "heartavg", "heartmax")
        metric_columns = ", ".join(
            column if column in session_columns else f"NULL AS {column}"
            for column in optional_metrics
        )
        rows = db.execute(
            f"SELECT _id, title, cat, starttime, overalltime, distance, meters, {metric_columns} "
            "FROM sessions ORDER BY starttime DESC, _id DESC"
        ).fetchall()

    rides = []
    for source_id, title, category, start, elapsed, distance, ascent, top_speed, heart_average, heart_max in rows:
        if type(source_id) is not int or source_id < 0:
            raise ValueError("A BikeComputer session has an invalid ID.")
        start_time = datetime.fromtimestamp(start / 1000).astimezone() if start and start > 0 else None
        distance_km = float(distance) / 1000 if distance is not None and isfinite(distance) and distance > 0 else None
        ascent_m = float(ascent) if ascent is not None and isfinite(ascent) and ascent > 0 else None
        average_heart_rate = _source_metric(heart_average, 20, 250)
        max_heart_rate = _source_metric(heart_max, 20, 260)
        if average_heart_rate is not None and max_heart_rate is not None and average_heart_rate > max_heart_rate:
            average_heart_rate = None
        rides.append(Ride(
            source_id, title or f"Ride {source_id}",
            categories.get(category) or f"Other (category {category})",
            start_time, int(elapsed) if elapsed and elapsed > 0 else None,
            distance_km, ascent_m,
            _source_metric(top_speed, 0.1, 200),
            average_heart_rate,
            max_heart_rate,
        ))
    return rides


def overlapping_rides(rides):
    ordered = sorted(
        (ride for ride in rides if ride.start is not None and ride.elapsed_ms is not None),
        key=lambda ride: ride.start,
    )
    overlaps = []
    for index, ride in enumerate(ordered):
        for other in ordered[index + 1:]:
            if other.start.timestamp() * 1000 >= ride.start.timestamp() * 1000 + ride.elapsed_ms:
                break
            overlaps.append((ride, other))
    return overlaps


def is_long_commute(ride, week):
    target = Decimal(str(week["long_commute_km"]))
    return target > 0 and Decimal(str(ride.distance_km)) > Decimal("0.8") * target


def week_progress(weeks, rides, today=None):
    now = datetime.combine(today, time.max).astimezone() if today is not None else datetime.now().astimezone()
    today = today or now.date()
    unplaced = [ride for ride in rides if ride.start is None]
    all_overlaps = overlapping_rides([ride for ride in rides if ride.start is not None and ride.start.date() <= today])
    results = []
    for week in weeks:
        first = date.fromisoformat(week["start"])
        last = date.fromisoformat(week["end"])
        members = [
            ride for ride in rides
            if ride.start is not None and first <= ride.start.date() <= last and ride.start.date() <= today
        ]
        incomplete = [
            ride for ride in members
            if ride.distance_km is None or ride.elapsed_ms is None
            or ride.start.timestamp() + ride.elapsed_ms / 1000 > now.timestamp()
        ]
        overlaps = [(first, second) for first, second in all_overlaps if first in members or second in members]

        commutes = [ride for ride in members if ride.category.casefold() == "commuting" and ride.distance_km is not None]
        long_commutes = [ride for ride in commutes if is_long_commute(ride, week)]
        normal_commutes = [ride for ride in commutes if ride not in long_commutes]
        long_rides = [ride for ride in members if ride.category.casefold() in ("long ride", "event") and ride.distance_km is not None]
        training = [ride for ride in members if ride.category.casefold() == "training" and ride.distance_km is not None]
        total = sum((Decimal(str(ride.distance_km)) for ride in members if ride.distance_km is not None), Decimal(0))
        climbing_rides = [ride for ride in members if ride.category.casefold() != "commuting"]
        total_ascent = sum(
            (Decimal(str(ride.ascent_m)) for ride in climbing_rides if ride.ascent_m is not None),
            Decimal(0),
        )
        commute_total = sum((Decimal(str(ride.distance_km)) for ride in commutes), Decimal(0))
        longest = max((ride.distance_km for ride in long_rides), default=0.0)
        longest_ascent = max(long_rides, key=lambda ride: ride.distance_km).ascent_m if long_rides else None
        second = max((ride.distance_km for ride in training), default=0.0)
        reliable = not (unplaced or incomplete or overlaps)
        met = set()
        if reliable:
            if week["distance_km"] > 0 and total >= Decimal(str(week["distance_km"])):
                met.add("weekly")
            if week["long_ride_km"] > 0 and longest >= week["long_ride_km"]:
                met.add("long")
            if week["second_ride_km"] > 0 and second >= week["second_ride_km"]:
                met.add("second")
            if (week["commute_km"] > 0 and commute_total >= Decimal(str(week["commute_km"]))
                    and len(normal_commutes) >= week["standard_commute_count"]
                    and len(long_commutes) >= week["long_commute_count"]):
                met.add("commute")
            weekly_ascent_target = week.get("weekly_ascent_target_m")
            hill_repeat_ascent = week.get("hill_repeat_ascent_m")
            if (
                weekly_ascent_target is not None
                and hill_repeat_ascent is not None
                and hill_repeat_ascent > 0
                and total_ascent >= Decimal(str(weekly_ascent_target))
            ):
                met.add("hill_repeat")
        results.append({
            "week": week, "rides": members, "total_km": float(total), "commute_km": float(commute_total),
            "total_ascent_m": float(total_ascent),
            "known_ascent_rides": sum(ride.ascent_m is not None for ride in climbing_rides),
            "climb_eligible_rides": len(climbing_rides),
            "normal_commutes": len(normal_commutes), "long_commutes": len(long_commutes),
            "long_ride_km": longest, "long_ride_ascent_m": longest_ascent, "second_ride_km": second, "met": met,
            "incomplete": incomplete, "overlaps": overlaps, "unplaced": unplaced,
        })
    return results


def completed_target_keys(plan_id, progress):
    return {
        f"{plan_id}|{item['week']['start']}|{kind}"
        for item in progress for kind in item["met"]
    }


def ride_contribution(ride, progress):
    for item in progress:
        if ride not in item["rides"]:
            continue
        week = item["week"]
        parts = [f"Week {week['week']} total: {ride.distance_km:g} of {week['distance_km']:g} km"]
        category = ride.category.casefold()
        if category == "commuting":
            is_long = is_long_commute(ride, week)
            parts.append(f"{'Long' if is_long else 'Normal'} commute: {ride.distance_km:g} of {week['commute_km']:g} km")
        elif category in ("long ride", "event") and week["long_ride_km"] > 0:
            parts.append(f"Long ride: {ride.distance_km:g} of {week['long_ride_km']:g} km")
        elif category == "training" and week["second_ride_km"] > 0:
            parts.append(f"Second ride: {ride.distance_km:g} of {week['second_ride_km']:g} km")
        return parts
    return []
