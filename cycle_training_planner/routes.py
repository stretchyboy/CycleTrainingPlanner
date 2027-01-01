import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from math import isfinite
from pathlib import Path
from typing import Optional

import gpxpy
from gpxpy.geo import calculate_uphill_downhill

from .route_geometry import simplify_track


@dataclass(frozen=True)
class Route:
    name: str
    distance_km: float
    ascent_m: Optional[float]
    source: str
    source_id: Optional[str] = None


@dataclass(frozen=True)
class Session(Route):
    start_ms: Optional[int] = None
    elapsed_ms: Optional[int] = None


def routes_from_backup(path):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        rows = db.execute(
            "SELECT _id, title, distance, elevation FROM routes "
            "WHERE distance > 0 ORDER BY title COLLATE NOCASE, _id"
        ).fetchall()
    return [
        Route(
            name=title or f"Route {route_id}",
            distance_km=float(distance),
            ascent_m=float(elevation) if elevation is not None and elevation > 0 else None,
            source="BikeComputer routes backup",
            source_id=str(route_id),
        )
        for route_id, title, distance, elevation in rows
    ]


def waypoints_from_backup(path, route_id, distance_km):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        route = db.execute(
            "SELECT distance FROM routes WHERE _id = ?", (int(route_id),)
        ).fetchone()
        points = db.execute(
            "SELECT lat, lon FROM item_points WHERE route_id = ? ORDER BY _id", (int(route_id),)
        ).fetchall()
        parts = [
            row[0] for row in db.execute(
                "SELECT part_distance FROM route_partdistances WHERE route_id = ? ORDER BY _id",
                (int(route_id),),
            )
        ]
    if not route or not route[0] or abs(route[0] - distance_km) > distance_km * 0.05:
        raise ValueError("The route in the backup no longer matches the plan's distance.")
    if not points:
        return []
    if (len(parts) != len(points) - 1
            or any(not isinstance(part, (int, float)) or not isfinite(part) or part < 0 for part in parts)
            or not parts or sum(parts) <= 0
            or abs(sum(parts) - route[0]) > route[0] * 0.05):
        raise ValueError("The route's waypoint distances are incomplete or do not match the route.")
    if any(
        not all(isinstance(value, (int, float)) and isfinite(value) for value in point)
        or not (-90_000_000 <= point[0] <= 90_000_000 and -180_000_000 <= point[1] <= 180_000_000)
        or point == (0, 0)
        for point in points
    ):
        raise ValueError("The route contains an invalid waypoint location.")
    total = sum(parts)
    remaining = total
    waypoints = []
    for index, (lat, lon) in enumerate(points):
        if index:
            remaining -= parts[index - 1]
        waypoints.append({
            "lat": lat / 1_000_000, "lon": lon / 1_000_000,
            "distance_remaining_km": max(0.0, remaining) * distance_km / total,
        })
    return waypoints


def sessions_from_backup(path):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        rows = db.execute(
            "SELECT _id, title, distance, meters, starttime, overalltime, "
            "strftime('%Y-%m-%d', starttime / 1000, 'unixepoch', 'localtime') "
            "FROM sessions WHERE distance > 0 ORDER BY starttime DESC, _id DESC"
        ).fetchall()
    return [
        Session(
            name=f"{title or 'Session'} ({session_date or 'date unavailable'})",
            distance_km=float(distance) / 1000,
            ascent_m=float(ascent) if ascent is not None and ascent > 0 else None,
            source="BikeComputer sessions backup",
            source_id=str(session_id),
            start_ms=int(start) if start is not None and start > 0 else None,
            elapsed_ms=int(elapsed) if elapsed is not None and elapsed > 0 else None,
        )
        for session_id, title, distance, ascent, start, elapsed, session_date in rows
    ]


def combine_sessions(sessions):
    if not sessions:
        raise ValueError("Choose at least one session.")
    if len({session.source_id for session in sessions}) != len(sessions):
        raise ValueError("A session cannot be included more than once.")
    route = asdict(Route(
        name=sessions[0].name if len(sessions) == 1 else f"{len(sessions)} combined sessions",
        distance_km=sum(session.distance_km for session in sessions),
        ascent_m=(
            sum(session.ascent_m for session in sessions if session.ascent_m is not None)
            if all(session.ascent_m is not None for session in sessions)
            else None
        ),
        source="BikeComputer sessions backup",
        source_id=sessions[0].source_id if len(sessions) == 1 else None,
    ))
    route["sessions"] = [asdict(session) for session in sessions]
    return route


def overlapping_sessions(sessions):
    overlaps = []
    for index, first in enumerate(sessions):
        if first.start_ms is None or first.elapsed_ms is None:
            continue
        for second in sessions[index + 1:]:
            if second.start_ms is None or second.elapsed_ms is None:
                continue
            if (first.start_ms < second.start_ms + second.elapsed_ms
                    and second.start_ms < first.start_ms + first.elapsed_ms):
                overlaps.append((first, second))
    return overlaps


def route_and_track_from_gpx(file, name):
    gpx = gpxpy.parse(file)
    track_segments = [
        segment.points
        for track in gpx.tracks
        for segment in track.segments
        if len(segment.points) >= 2
    ]
    segments = track_segments or [route.points for route in gpx.routes if len(route.points) >= 2]
    if not segments:
        raise ValueError("The GPX file must contain at least two route or track points.")
    distance = sum(
        first.distance_2d(second)
        for segment in segments
        for first, second in zip(segment, segment[1:])
    ) / 1000
    if distance <= 0:
        raise ValueError("The GPX route has no measurable distance.")
    ascent = (
        sum(calculate_uphill_downhill([point.elevation for point in segment])[0] for segment in segments)
        if all(point.elevation is not None for segment in segments for point in segment)
        else None
    )
    points = [
        (point.latitude, point.longitude, point.elevation)
        for segment in segments for point in segment
    ]
    continuous = all(
        first[-1].distance_2d(second[0]) <= 100
        for first, second in zip(segments, segments[1:])
    )
    track = simplify_track(points, distance) if continuous else []
    return Route(gpx.name or name, distance, ascent, "GPX upload"), track


def route_from_gpx(file, name):
    return route_and_track_from_gpx(file, name)[0]
