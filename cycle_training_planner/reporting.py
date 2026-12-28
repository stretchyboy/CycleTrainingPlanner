import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import timedelta
from math import isfinite
from pathlib import Path


@dataclass(frozen=True)
class Bike:
    source_id: int
    name: str
    weight_kg: float | None


def bikes_from_backup(path):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        session_columns = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
        bike_columns = {row[1] for row in db.execute("PRAGMA table_info(bikes)")}
        if "used_bike" not in session_columns or not {"_id", "name", "weight"} <= bike_columns:
            return None
        rows = db.execute(
            "SELECT s._id, b._id, b.name, b.weight FROM sessions s "
            "LEFT JOIN bikes b ON s.used_bike = b._id"
        ).fetchall()
    result = {}
    for session_id, bike_id, name, weight in rows:
        if session_id in result:
            raise ValueError(f"BikeComputer session #{session_id} has multiple matching bikes.")
        if bike_id is None:
            result[session_id] = None
            continue
        if type(bike_id) is not int or bike_id < 0:
            raise ValueError(f"BikeComputer session #{session_id} has an invalid bike ID.")
        valid_weight = (
            float(weight) if isinstance(weight, (int, float)) and isfinite(weight) and weight > 0 else None
        )
        result[session_id] = Bike(bike_id, (name or "").strip() or f"Bike #{bike_id}", valid_weight)
    return result


def weekly_history(rides, first, last):
    if first > last:
        raise ValueError("The first report date must not be after the last date.")
    first_week = first - timedelta(days=first.weekday())
    last_week = last - timedelta(days=last.weekday())
    groups = {}
    current = first_week
    while current <= last_week:
        groups[current] = []
        current += timedelta(days=7)
    for ride in rides:
        if ride.start is None or not first <= ride.start.date() <= last:
            continue
        day = ride.start.date()
        groups[day - timedelta(days=day.weekday())].append(ride)

    weeks = []
    for start, members in groups.items():
        distances = [ride.distance_km for ride in members]
        ascents = [ride.ascent_m for ride in members]
        distance = sum(value for value in distances if value is not None) if all(value is not None for value in distances) else None
        ascent = sum(value for value in ascents if value is not None) if all(value is not None for value in ascents) else None
        partial = start < first or start + timedelta(days=6) > last
        previous = weeks[-3:]
        rolling = None
        if not partial and distance is not None and len(previous) == 3:
            if all(not item["partial"] and item["distance_km"] is not None for item in previous):
                rolling = (sum(item["distance_km"] for item in previous if item["distance_km"] is not None) + distance) / 4
        weeks.append({
            "start": start, "rides": len(members), "distance_km": distance,
            "ascent_m": ascent, "partial": partial, "rolling_km": rolling,
        })
    return weeks
