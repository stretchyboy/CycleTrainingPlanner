import sqlite3
from calendar import monthrange
from collections import defaultdict
from contextlib import closing
from datetime import date, timedelta
from math import asin, cos, isfinite, radians, sin, sqrt
from pathlib import Path
from statistics import median


BANDS = tuple((low, low + 2) for low in range(-20, 20, 2))
ANALYSIS_VERSION = 2
SECTION_METRES = 200
MAX_GAP_MS = 30000
MAX_POINT_SPEED_KPH = 100


def gradient_band(gradient):
    return next(
        (f"{low}% to <{high}%" for low, high in BANDS if low <= gradient < high),
        None,
    )


def _distance_metres(first, second):
    lat1, lon1 = (radians(value / 1_000_000) for value in first)
    lat2, lon2 = (radians(value / 1_000_000) for value in second)
    a = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 12_742_000 * asin(sqrt(min(1.0, a)))


def climb_sections(path, session_ids):
    if not session_ids:
        return []
    if len(session_ids) > 800:
        return [
            section
            for index in range(0, len(session_ids), 800)
            for section in climb_sections(path, session_ids[index:index + 800])
        ]
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(tracks)")}
        if not {"_id", "session_id", "lat", "lon", "elev", "time"} <= columns:
            raise ValueError("This backup does not contain the track fields needed for climbing analysis.")
        placeholders = ",".join("?" for _ in session_ids)
        cursor = db.execute(
            "SELECT session_id, lat, lon, elev, time FROM tracks "
            f"WHERE session_id IN ({placeholders}) ORDER BY session_id, _id",
            tuple(session_ids),
        )
        results = []
        current_id = None
        previous = None
        start = None
        distance = 0.0
        for session_id, lat, lon, elevation, timestamp in cursor:
            if session_id != current_id:
                current_id, previous, start, distance = session_id, None, None, 0.0
            valid = (
                all(isinstance(value, (int, float)) and isfinite(value) for value in (lat, lon, elevation, timestamp))
                and -90_000_000 <= lat <= 90_000_000 and -180_000_000 <= lon <= 180_000_000
                and (lat != 0 or lon != 0)
                and timestamp > 0
            )
            if not valid:
                previous, start, distance = None, None, 0.0
                continue
            point = (lat, lon, elevation, timestamp)
            if previous is None:
                previous = start = point
                continue
            step_ms = timestamp - previous[3]
            step_m = _distance_metres(previous[:2], point[:2])
            if step_ms <= 0 or step_ms > MAX_GAP_MS or step_m * 3600 / step_ms > MAX_POINT_SPEED_KPH:
                previous = start = point
                distance = 0.0
                continue
            distance += step_m
            previous = point
            if distance < SECTION_METRES:
                continue
            duration_ms = timestamp - start[3]
            gradient = 100 * (elevation - start[2]) / distance
            speed = distance * 3600 / duration_ms
            band = gradient_band(gradient)
            max_speed = 80 if gradient < 0 else 40
            if band and 0 < speed <= max_speed:
                results.append((session_id, band, speed))
            start = point
            distance = 0.0
    return results


def comparison_periods(today, days, earliest):
    periods = {}
    for offset, label in enumerate(("Recent", "Previous", "2 periods ago", "3 periods ago")):
        end = today - timedelta(days=offset * days)
        periods[label] = (end - timedelta(days=days - 1), end)
    for year in range(today.year - 1, earliest.year - 1, -1):
        day = min(today.day, monthrange(year, today.month)[1])
        end = today.replace(year=year, day=day)
        periods[f"Same time {year}"] = (end - timedelta(days=days - 1), end)
    for year in range(today.year, earliest.year - 1, -1):
        start = date(year, 7, 1) - timedelta(days=days // 2)
        periods[f"Summer {year}"] = (start, start + timedelta(days=days - 1))
    return periods


def compare_climbing(sections, periods):
    memberships = defaultdict(list)
    for period, session_ids in periods.items():
        for session_id in set(session_ids):
            memberships[session_id].append(period)
    grouped = defaultdict(lambda: defaultdict(list))
    for session_id, band, speed in sections:
        for period in memberships[session_id]:
            grouped[period, band][session_id].append(speed)
    rows = []
    for low, high in BANDS:
        band = f"{low}% to <{high}%"
        row = {"Gradient": band}
        for period in periods:
            per_ride = grouped[period, band]
            ride_medians = [median(speeds) for speeds in per_ride.values()]
            row[f"{period} rides"] = len(ride_medians)
            row[f"{period} sections"] = sum(len(speeds) for speeds in per_ride.values())
            row[f"{period} speed (km/h)"] = round(median(ride_medians), 1) if ride_medians else None
        rows.append(row)
    return rows


def climbing_chart_rows(comparison, periods):
    rows = []
    for period in periods:
        run = 0
        for (low, high), row in zip(BANDS, comparison):
            if row[f"{period} rides"] < 3:
                run += 1
                continue
            rows.append({
                "Gradient": row["Gradient"],
                "Gradient midpoint (%)": (low + high) / 2,
                "Period": period,
                "Speed (km/h)": row[f"{period} speed (km/h)"],
                "Rides": row[f"{period} rides"],
                "Sections": row[f"{period} sections"],
                "Run": f"{period}:{run}",
            })
    return rows
