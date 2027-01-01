import sqlite3
from bisect import bisect_left, bisect_right
from contextlib import closing
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from statistics import median

from .climbing import MAX_GAP_MS, MAX_POINT_SPEED_KPH, _distance_metres


SAMPLE_METRES = 25
MATCH_METRES = 75
MIN_CLIMB_METRES = 250
MIN_CLIMB_GAIN = 15
MIN_CLIMB_GRADIENT = 3
DESCENT_TOLERANCE_METRES = 8
FLAT_TOLERANCE_METRES = 400
PLATEAU_METRES = 300
PLATEAU_ELEVATION_RANGE_METRES = 3
SIMILAR_LENGTH_FRACTION = 0.25
SIMILAR_GRADIENT_POINTS = 2


def climb_category(distance_m, gain_m):
    """Return a Strava-style category from unrounded net elevation gain."""
    if distance_m <= 0:
        return "Uncat"
    score = gain_m * 100
    for threshold, category in ((80000, "HC"), (64000, "Cat 1"), (32000, "Cat 2"),
                                (16000, "Cat 3"), (8000, "Cat 4")):
        if score > threshold:
            return category
    return "Uncat"


@dataclass(frozen=True)
class TrackPoint:
    latitude: float
    longitude: float
    elevation: float
    time_ms: int
    distance_m: float


@dataclass(frozen=True)
class Climb:
    session_id: int
    points: tuple[TrackPoint, ...]

    @property
    def distance_m(self):
        return self.points[-1].distance_m - self.points[0].distance_m

    @property
    def gain_m(self):
        return self.points[-1].elevation - self.points[0].elevation

    @property
    def duration_ms(self):
        return self.points[-1].time_ms - self.points[0].time_ms


def _point_distance(first, second):
    return _distance_metres(
        (first.latitude, first.longitude), (second.latitude, second.longitude)
    )


def recorded_tracks(path, session_ids):
    if not session_ids:
        return {}
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    tracks = {}
    with closing(sqlite3.connect(uri, uri=True)) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(tracks)")}
        if not {"_id", "session_id", "lat", "lon", "elev", "time"} <= columns:
            raise ValueError("This backup does not contain the track fields needed for climbing analysis.")
        for offset in range(0, len(session_ids), 800):
            batch = session_ids[offset:offset + 800]
            placeholders = ",".join("?" for _ in batch)
            cursor = db.execute(
                "SELECT session_id, lat, lon, elev, time FROM tracks "
                f"WHERE session_id IN ({placeholders}) ORDER BY session_id, _id",
                tuple(batch),
            )
            current_id = None
            previous = None
            chunk = []
            distance = 0.0

            def finish_chunk():
                if chunk:
                    if previous is not None and previous != chunk[-1]:
                        chunk.append(previous)
                    tracks.setdefault(current_id, []).append(tuple(chunk))

            for session_id, lat, lon, elevation, timestamp in cursor:
                if session_id != current_id:
                    finish_chunk()
                    current_id, previous, chunk, distance = session_id, None, [], 0.0
                valid = (
                    all(isinstance(value, (int, float)) and isfinite(value)
                        for value in (lat, lon, elevation, timestamp))
                    and -90_000_000 <= lat <= 90_000_000
                    and -180_000_000 <= lon <= 180_000_000
                    and (lat != 0 or lon != 0)
                    and timestamp > 0
                )
                if not valid:
                    finish_chunk()
                    previous, chunk = None, []
                    continue
                point = TrackPoint(lat, lon, elevation, int(timestamp), distance)
                if previous is not None:
                    step_ms = point.time_ms - previous.time_ms
                    step_m = _point_distance(previous, point)
                    if step_ms <= 0 or step_ms > MAX_GAP_MS or step_m * 3600 / step_ms > MAX_POINT_SPEED_KPH:
                        finish_chunk()
                        previous, chunk = None, []
                    else:
                        distance += step_m
                        point = TrackPoint(lat, lon, elevation, int(timestamp), distance)
                if not chunk or distance - chunk[-1].distance_m >= SAMPLE_METRES:
                    chunk.append(point)
                previous = point
            finish_chunk()
    return tracks


def detect_climbs(session_id, chunks):
    climbs = []
    for points in chunks:
        if len(points) < 3:
            continue
        elevations = [
            median(point.elevation for point in points[max(0, index - 1):index + 2])
            for index in range(len(points))
        ]
        distances = [point.distance_m for point in points]
        start = peak = 0

        def is_climb(first, last):
            length = points[last].distance_m - points[first].distance_m
            gain = elevations[last] - elevations[first]
            return (length >= MIN_CLIMB_METRES and gain >= MIN_CLIMB_GAIN
                    and gain * 100 / length >= MIN_CLIMB_GRADIENT)

        def append_climb(first, last):
            if is_climb(first, last):
                climbs.append(Climb(session_id, tuple(points[first:last + 1])))

        for index in range(1, len(points)):
            if elevations[index] < elevations[start] and peak == start:
                start = peak = index
            elif elevations[index] > elevations[peak]:
                peak = index
            elif (
                elevations[peak] - elevations[index] >= DESCENT_TOLERANCE_METRES
                or points[index].distance_m - points[peak].distance_m >= FLAT_TOLERANCE_METRES
            ):
                append_climb(start, peak)
                start = peak = index
            window_start = bisect_right(distances, distances[index] - PLATEAU_METRES, 0, index) - 1
            if window_start > start and is_climb(start, peak):
                window = elevations[window_start:index + 1]
                if max(window) - min(window) <= PLATEAU_ELEVATION_RANGE_METRES:
                    append_climb(start, peak)
                    start = min(range(peak, index + 1), key=elevations.__getitem__)
                    peak = max(range(start, index + 1), key=elevations.__getitem__)
        append_climb(start, peak)
    return climbs


def matching_efforts(reference, tracks, *, start_tolerance=MATCH_METRES):
    reference_points = reference.points
    reference_length = reference.distance_m
    if reference_length <= 0:
        return []
    ref_distances = [point.distance_m for point in reference_points]
    checkpoints = [
        reference_points[min(
            bisect_left(ref_distances, ref_distances[0] + reference_length * fraction),
            len(reference_points) - 1,
        )]
        for fraction in (0.25, 0.5, 0.75, 1)
    ]
    results = []
    for session_id, chunks in tracks.items():
        for points in chunks:
            distances = [point.distance_m for point in points]
            index = 0
            while index < len(points):
                if _point_distance(points[index], reference_points[0]) > start_tolerance:
                    index += 1
                    continue
                start = index
                while index + 1 < len(points) and _point_distance(
                    points[index + 1], reference_points[0]
                ) <= start_tolerance:
                    index += 1
                    if _point_distance(points[index], reference_points[0]) < _point_distance(
                        points[start], reference_points[0]
                    ):
                        start = index
                last = start
                for fraction, checkpoint in zip((0.25, 0.5, 0.75, 1), checkpoints):
                    target = distances[start] + reference_length * fraction
                    tolerance = max(60, reference_length * 0.2)
                    low = max(last + 1, bisect_left(distances, target - tolerance))
                    high = bisect_right(distances, target + tolerance)
                    choices = range(low, high)
                    nearest = min(choices, key=lambda candidate: _point_distance(points[candidate], checkpoint), default=None)
                    if nearest is None or _point_distance(points[nearest], checkpoint) > MATCH_METRES:
                        break
                    last = nearest
                else:
                    effort = Climb(session_id, tuple(points[start:last + 1]))
                    if effort.duration_ms > 0:
                        results.append(effort)
                        index = last
                index += 1
    return results


def rolling_medians(values, window=5, minimum=3):
    return [
        median(values[max(0, index - window + 1):index + 1]) if index + 1 >= minimum else None
        for index in range(len(values))
    ]


def latest_standing(values):
    """Summarise the last of some chronologically ordered speeds against the rest."""
    if not values:
        return None
    latest = values[-1]
    return {
        "latest": latest,
        "earlier_typical": median(values[:-1]) if len(values) > 1 else None,
        "rank": 1 + sum(value > latest for value in values),
        "best_index": max(range(len(values)), key=values.__getitem__),
    }


def similar_climbs(reference, tracks, matched_efforts):
    if reference.distance_m <= 0:
        return []
    reference_gradient = reference.gain_m * 100 / reference.distance_m
    matched_by_session = {}
    for effort in matched_efforts:
        matched_by_session.setdefault(effort.session_id, []).append(effort)

    similar = []
    for session_id, chunks in tracks.items():
        for climb in detect_climbs(session_id, chunks):
            if climb.duration_ms <= 0:
                continue
            length_difference = abs(climb.distance_m / reference.distance_m - 1)
            gradient_difference = abs(climb.gain_m * 100 / climb.distance_m - reference_gradient)
            if (length_difference > SIMILAR_LENGTH_FRACTION
                    or gradient_difference > SIMILAR_GRADIENT_POINTS):
                continue
            overlaps_match = any(
                2 * max(
                    0,
                    min(climb.points[-1].time_ms, effort.points[-1].time_ms)
                    - max(climb.points[0].time_ms, effort.points[0].time_ms),
                ) >= min(climb.duration_ms, effort.duration_ms)
                for effort in matched_by_session.get(session_id, ())
            )
            if not overlaps_match:
                score = length_difference / SIMILAR_LENGTH_FRACTION + gradient_difference / SIMILAR_GRADIENT_POINTS
                similar.append((score, climb))
    return [climb for _, climb in sorted(
        similar, key=lambda item: (item[0], -item[1].points[0].time_ms)
    )]
