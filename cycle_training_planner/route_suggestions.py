import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date, timedelta
from math import asin, cos, isfinite, radians, sin, sqrt
from pathlib import Path

from .routes import Route


@dataclass(frozen=True)
class StartArea:
    label: str
    latitude: float
    longitude: float
    ride_count: int
    sample_count: int
    last_used: date


@dataclass(frozen=True)
class RouteSuggestion:
    route: Route
    start_distance_km: float
    distance_delta_km: float
    ascent_delta_m: float | None


def _coordinates(latitude, longitude):
    if not isinstance(latitude, (int, float)) or not isinstance(longitude, (int, float)):
        return None
    if not isfinite(latitude) or not isfinite(longitude):
        return None
    if abs(latitude) > 90_000_000 or abs(longitude) > 180_000_000:
        return None
    if latitude == 0 and longitude == 0:
        return None
    return float(latitude) / 1_000_000, float(longitude) / 1_000_000


def _distance_km(first, second):
    latitude_1, longitude_1 = (radians(value) for value in first)
    latitude_2, longitude_2 = (radians(value) for value in second)
    latitude_delta = latitude_2 - latitude_1
    longitude_delta = longitude_2 - longitude_1
    haversine = (
        sin(latitude_delta / 2) ** 2
        + cos(latitude_1) * cos(latitude_2) * sin(longitude_delta / 2) ** 2
    )
    return 12_742 * asin(sqrt(min(1, haversine)))


def _frequent_area(label, points, cluster_radius_km):
    if not points:
        return None

    best_center = None
    best_members = []
    for candidate in points:
        members = [
            point for point in points
            if _distance_km(candidate[:2], point[:2]) <= cluster_radius_km
        ]
        if (
            best_center is None
            or len(members) > len(best_members)
            or (
                len(members) == len(best_members)
                and max(point[2] for point in members) > max(point[2] for point in best_members)
            )
        ):
            best_center = candidate
            best_members = members

    return StartArea(
        label,
        best_center[0],
        best_center[1],
        len(best_members),
        len(points),
        max(point[2] for point in best_members),
    )


def infer_start_areas(path, rides, today, recent_days=180, cluster_radius_km=2.0):
    if recent_days < 1 or cluster_radius_km <= 0:
        raise ValueError("The recent-start window and cluster radius must be positive.")
    cutoff = today - timedelta(days=recent_days - 1)
    recent_rides = {
        ride.source_id: ride
        for ride in rides
        if ride.start is not None
        and cutoff <= ride.start.date() <= today
    }
    non_commute_ids = {
        source_id for source_id, ride in recent_rides.items()
        if ride.category.casefold() != "commuting"
    }
    morning_commute_ids = {
        source_id for source_id, ride in recent_rides.items()
        if ride.category.casefold() == "commuting" and ride.start.hour < 12
    }
    session_ids = list(non_commute_ids | morning_commute_ids)
    if not session_ids:
        return []

    uri = Path(path).resolve().as_uri() + "?mode=ro"
    track_points = {}
    with closing(sqlite3.connect(uri, uri=True)) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(tracks)")}
        if not {"_id", "session_id", "lat", "lon", "time"} <= columns:
            raise ValueError("The sessions backup does not contain GPS track points for start-area detection.")
        for offset in range(0, len(session_ids), 800):
            batch = session_ids[offset:offset + 800]
            placeholders = ",".join("?" for _ in batch)
            rows = db.execute(
                "SELECT t.session_id, t._id, t.lat, t.lon, bounds.first_id, bounds.last_id "
                "FROM tracks AS t "
                "JOIN ("
                "SELECT session_id, MIN(_id) AS first_id, MAX(_id) AS last_id FROM tracks "
                f"WHERE session_id IN ({placeholders}) "
                "AND lat BETWEEN -90000000 AND 90000000 "
                "AND lon BETWEEN -180000000 AND 180000000 "
                "AND (lat != 0 OR lon != 0) AND time > 0 "
                "GROUP BY session_id"
                ") AS bounds ON bounds.session_id = t.session_id "
                "AND t._id IN (bounds.first_id, bounds.last_id) "
                "ORDER BY t.session_id, t._id",
                batch,
            ).fetchall()
            for session_id, track_id, latitude, longitude, first_id, last_id in rows:
                coordinates = _coordinates(latitude, longitude)
                if coordinates is not None:
                    bounds = track_points.setdefault(session_id, [None, None])
                    if track_id == first_id:
                        bounds[0] = coordinates
                    if track_id == last_id:
                        bounds[1] = coordinates

    non_commute_starts = []
    morning_commute_starts = []
    morning_commute_ends = []
    for source_id, ride in recent_rides.items():
        bounds = track_points.get(source_id)
        if bounds is None:
            continue
        started = (*bounds[0], ride.start.date()) if bounds[0] is not None else None
        ended = (*bounds[1], ride.start.date()) if bounds[1] is not None else None
        if source_id in non_commute_ids and started is not None:
            non_commute_starts.append(started)
        elif source_id in morning_commute_ids:
            if started is not None:
                morning_commute_starts.append(started)
            if ended is not None:
                morning_commute_ends.append(ended)

    candidates = (
        _frequent_area("Frequent non-commute start", non_commute_starts, cluster_radius_km),
        _frequent_area("Morning commute start", morning_commute_starts, cluster_radius_km),
        _frequent_area("Morning commute end", morning_commute_ends, cluster_radius_km),
    )
    return [candidate for candidate in candidates if candidate is not None]


def infer_frequent_start_area(path, rides, today, recent_days=180, cluster_radius_km=2.0):
    return next(
        (
            area for area in infer_start_areas(
                path, rides, today, recent_days, cluster_radius_km
            )
            if area.label == "Frequent non-commute start"
        ),
        None,
    )


def _start_points_from_backup(path, table, owner_column, require_time):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        required_columns = {"_id", owner_column, "lat", "lon"}
        if require_time:
            required_columns.add("time")
        if not required_columns <= columns:
            raise ValueError(f"The {table} backup does not contain GPS points.")
        time_filter = "AND time > 0 " if require_time else ""
        rows = db.execute(
            f"SELECT points.{owner_column}, points.lat, points.lon FROM {table} AS points "
            "JOIN ("
            f"SELECT {owner_column}, MIN(_id) AS first_id FROM {table} "
            "WHERE lat BETWEEN -90000000 AND 90000000 "
            "AND lon BETWEEN -180000000 AND 180000000 "
            f"AND (lat != 0 OR lon != 0) {time_filter}"
            f"GROUP BY {owner_column}"
            f") AS first_points ON first_points.first_id = points._id"
        ).fetchall()

    result = {}
    for owner_id, latitude, longitude in rows:
        coordinates = _coordinates(latitude, longitude)
        if coordinates is not None:
            result[str(owner_id)] = coordinates
    return result


def route_start_points_from_backup(path):
    return _start_points_from_backup(path, "route_points", "route_id", False)


def session_start_points_from_backup(path):
    return _start_points_from_backup(path, "tracks", "session_id", True)


def suggest_routes(routes, start_points, home_area, target_distance_km, target_ascent_m, radius_km, limit=5):
    if not isfinite(target_distance_km) or target_distance_km <= 0:
        raise ValueError("The target distance must be greater than zero.")
    if not isfinite(radius_km) or radius_km <= 0:
        raise ValueError("The nearby-start radius must be greater than zero.")
    if limit < 1:
        raise ValueError("At least one route suggestion must be requested.")

    ranked = []
    for route in routes:
        start = start_points.get(route.source_id)
        if start is None:
            continue
        start_distance = _distance_km(
            (home_area.latitude, home_area.longitude), start
        )
        if start_distance > radius_km:
            continue

        distance_delta = route.distance_km - target_distance_km
        ascent_delta = (
            route.ascent_m - target_ascent_m
            if route.ascent_m is not None and target_ascent_m is not None
            else None
        )
        score = abs(distance_delta) / target_distance_km
        if target_ascent_m is not None and target_ascent_m > 0:
            score += (
                abs(ascent_delta) / max(target_ascent_m, 100)
                if ascent_delta is not None else 1
            )
        home_title = (
            route.source == "BikeComputer routes backup"
            and route.name.casefold().startswith("home")
        )
        if home_title:
            score = max(0, score - 0.05)
        suggestion = RouteSuggestion(route, start_distance, distance_delta, ascent_delta)
        ranked.append((
            score,
            not home_title,
            start_distance,
            route.name.casefold(),
            route.source_id or "",
            suggestion,
        ))
    ranked.sort(key=lambda item: item[:5])
    return [item[5] for item in ranked[:limit]]


def next_riding_target(weeks, today, completed=()):
    completed_targets = set(completed)
    target_kinds = (
        ("long", "Long Ride", "long_ride_km", "long_ride_ascent_m"),
        ("second", "Second Ride", "second_ride_km", "second_ride_ascent_m"),
    )
    for week in sorted(weeks, key=lambda item: item["start"]):
        if date.fromisoformat(week["end"]) < today:
            continue
        for kind, label, distance_key, ascent_key in target_kinds:
            if (week["start"], kind) in completed_targets:
                continue
            distance = week[distance_key]
            if distance > 0:
                return {
                    "week": week["week"],
                    "start": week["start"],
                    "end": week["end"],
                    "kind": kind,
                    "label": label,
                    "distance_km": distance,
                    "ascent_m": week.get(ascent_key),
                }
    return None
