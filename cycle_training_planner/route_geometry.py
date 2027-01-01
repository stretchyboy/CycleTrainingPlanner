"""Compact route geometry and distance-based interpolation for exports."""

from bisect import bisect_right
from math import isfinite

from .climbing import _distance_metres


TRACK_SPACING_KM = 0.15
MAX_TRACK_POINTS = 1800


def simplify_track(points, distance_km=None, check_distance=False):
    """Sample (latitude, longitude, elevation) points using the original cumulative distance."""
    points = list(points)
    if len(points) < 2:
        return []
    distances = [0.0]
    for point in points:
        lat, lon, ele = point
        if (not all(isinstance(value, (int, float)) and isfinite(value) for value in (lat, lon))
                or not -90 <= lat <= 90 or not -180 <= lon <= 180
                or (ele is not None and (not isinstance(ele, (int, float)) or not isfinite(ele)))):
            raise ValueError("The route contains an invalid trackpoint.")
    for first, second in zip(points, points[1:]):
        distances.append(distances[-1] + _distance_metres(
            (first[0] * 1_000_000, first[1] * 1_000_000),
            (second[0] * 1_000_000, second[1] * 1_000_000),
        ) / 1000)
    if distances[-1] <= 0:
        return []
    if check_distance and distance_km is not None and abs(distances[-1] - distance_km) > distance_km * 0.05:
        raise ValueError("The route geometry no longer matches the plan's distance.")
    scale = distance_km / distances[-1] if distance_km is not None else 1
    samples = [(distance * scale, *point) for distance, point in zip(distances, points)]
    return simplify_distances(samples)


def simplify_distances(points):
    """Sample ordered (km, latitude, longitude, elevation) points."""
    if len(points) < 2:
        return []
    spacing = max(TRACK_SPACING_KM, (points[-1][0] - points[0][0]) / (MAX_TRACK_POINTS - 1))
    indices = [0]
    next_km = points[0][0] + spacing
    for index in range(1, len(points) - 1):
        if points[index][0] >= next_km:
            indices.append(index)
            next_km = points[index][0] + spacing
    indices.append(len(points) - 1)
    track = []
    for index in indices:
        km, lat, lon, ele = points[index]
        point = {"km": round(km, 3), "lat": round(lat, 5), "lon": round(lon, 5)}
        if ele is not None:
            point["ele"] = round(ele, 1)
        track.append(point)
    return track


def point_at_km(track, km):
    """Interpolate a position along a distance-ordered track."""
    if not track:
        return None
    index = bisect_right([point["km"] for point in track], km)
    if index == 0:
        return track[0]["lat"], track[0]["lon"]
    if index == len(track):
        return track[-1]["lat"], track[-1]["lon"]
    first, second = track[index - 1], track[index]
    fraction = (km - first["km"]) / (second["km"] - first["km"])
    return tuple(round(first[key] + fraction * (second[key] - first[key]), 5) for key in ("lat", "lon"))
