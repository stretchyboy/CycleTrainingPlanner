"""Elevation profile for a planned route, using downloaded SRTM terrain height tiles."""

import gzip
import sqlite3
import urllib.request
from collections import defaultdict
from contextlib import closing
from math import floor, isqrt
from pathlib import Path
from statistics import median

from .climbing import BANDS, SECTION_METRES, _distance_metres, gradient_band
from .prediction import _quantile
from .recurring_climbs import TrackPoint, detect_climbs


TILE_URL = "https://s3.amazonaws.com/elevation-tiles-prod/skadi/{folder}/{name}.hgt.gz"
STEP_METRES = 50
ASCENT_THRESHOLD_METRES = 3
MEDIAN_HALF_WIDTH = 4
MEAN_HALF_WIDTH = 3
VOID_HEIGHT = -32768
MIN_PROFILE_CLIMB_GAIN = 25


def route_points(path, route_id):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        rows = db.execute(
            "SELECT lat, lon FROM route_points WHERE route_id = ? ORDER BY _id", (int(route_id),)
        ).fetchall()
    return [(lat, lon) for lat, lon in rows if lat or lon]


def densify(points):
    """Add points so that none are further apart than the step; returns (point, metres)."""
    if not points:
        return []
    dense = [(points[0], 0.0)]
    for first, second in zip(points, points[1:]):
        length = _distance_metres(first, second)
        if length == 0:
            continue
        count = int(length // STEP_METRES) + 1
        start = dense[-1][1]
        dense.extend(
            (
                tuple(a + (b - a) * index / count for a, b in zip(first, second)),
                start + length * index / count,
            )
            for index in range(1, count + 1)
        )
    return dense


def _tile_name(lat, lon):
    south, west = floor(lat / 1_000_000), floor(lon / 1_000_000)
    return f"{'N' if south >= 0 else 'S'}{abs(south):02d}{'E' if west >= 0 else 'W'}{abs(west):03d}"


def needed_tiles(points):
    return sorted({_tile_name(*point) for point, _ in densify(points)})


def download_tiles(names, directory):
    """Fetch whole one-degree squares, so the route itself is never sent anywhere."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        with urllib.request.urlopen(TILE_URL.format(folder=name[:3], name=name), timeout=120) as response:
            data = response.read()
        partial = directory / f"{name}.part"
        partial.write_bytes(data)
        partial.replace(directory / f"{name}.hgt.gz")


def terrain_heights(points, directory):
    tiles = {}
    heights = []
    for lat, lon in points:
        name = _tile_name(lat, lon)
        if name not in tiles:
            raw = gzip.decompress((Path(directory) / f"{name}.hgt.gz").read_bytes())
            tiles[name] = raw, isqrt(len(raw) // 2)
        raw, size = tiles[name]
        y = (floor(lat / 1_000_000) + 1 - lat / 1_000_000) * (size - 1)
        x = (lon / 1_000_000 - floor(lon / 1_000_000)) * (size - 1)
        row, column = min(int(y), size - 2), min(int(x), size - 2)
        total = weight_sum = 0.0
        for down, across in ((0, 0), (0, 1), (1, 0), (1, 1)):
            offset = 2 * ((row + down) * size + column + across)
            value = int.from_bytes(raw[offset:offset + 2], "big", signed=True)
            weight = (
                ((y - row) if down else 1 - (y - row))
                * ((x - column) if across else 1 - (x - column))
            )
            if value != VOID_HEIGHT:
                total += value * weight
                weight_sum += weight
        heights.append(total / weight_sum if weight_sum else (heights[-1] if heights else 0.0))
    return heights


def total_ascent(heights):
    ascent, reference = 0.0, heights[0] if heights else 0.0
    for height in heights:
        if height - reference >= ASCENT_THRESHOLD_METRES:
            ascent += height - reference
            reference = height
        elif reference - height >= ASCENT_THRESHOLD_METRES:
            reference = height
    return ascent


def smooth(heights):
    """Remove spikes from trees and buildings without flattening the real hills."""
    def window(values, half, combine):
        return [combine(values[max(0, i - half):i + half + 1]) for i in range(len(values))]

    despiked = window(heights, MEDIAN_HALF_WIDTH, median)
    return window(despiked, MEAN_HALF_WIDTH, lambda part: sum(part) / len(part))


def build_profile(points, directory):
    """List of (metres along the route, height in metres, (lat, lon))."""
    dense = densify(points)
    heights = smooth(terrain_heights([point for point, _ in dense], directory))
    return [(metres, height, point) for (point, metres), height in zip(dense, heights)]


def profile_climbs(profile, distance_km):
    if not profile or profile[-1][0] <= 0:
        return []
    scale = distance_km * 1000 / profile[-1][0]
    points = tuple(
        TrackPoint(point[0], point[1], height, 0, metres * scale)
        for metres, height, point in profile
    )
    return [
        {
            "km": climb.points[0].distance_m / 1000,
            "length_km": climb.distance_m / 1000,
            "gain_m": climb.gain_m,
            "gradient": climb.gain_m * 100 / climb.distance_m,
            "elevation_start": climb.points[0].elevation,
            "elevation_end": climb.points[-1].elevation,
            "reference": climb,
        }
        for climb in detect_climbs(0, [points])
        if climb.gain_m >= MIN_PROFILE_CLIMB_GAIN
    ]


def _without_outliers(values):
    low, high = _quantile(values, 0.25), _quantile(values, 0.75)
    fence = 1.5 * (high - low)
    return [value for value in values if low - fence <= value <= high + fence]


def band_speeds(sections, quantile=0.75):
    """Speed for each gradient band with at least three rides, ignoring utter outliers."""
    speeds = defaultdict(lambda: defaultdict(list))
    for session_id, band, speed in sections:
        speeds[band][session_id].append(speed)
    return {
        band: _quantile(_without_outliers([median(values) for values in rides.values()]), quantile)
        for band, rides in speeds.items() if len(rides) >= 3
    }


def speed_for_gradient(gradient, speeds):
    if not speeds:
        return None
    midpoints = {f"{low}% to <{high}%": (low + high) / 2 for low, high in BANDS}
    gradient = max(BANDS[0][0], min(BANDS[-1][1] - 0.01, gradient))
    speed = speeds.get(gradient_band(gradient))
    if speed is None:
        speed = speeds[min(speeds, key=lambda band: abs(midpoints[band] - gradient))]
    return speed


def hilly_speed_kph(profile, speeds):
    """Average moving speed over the profile, riding each section at its gradient's speed."""
    if not profile or not speeds:
        return None
    hours, start = 0.0, 0
    for index in range(1, len(profile)):
        length = profile[index][0] - profile[start][0]
        if length < SECTION_METRES and index < len(profile) - 1:
            continue
        if length > 0:
            gradient = 100 * (profile[index][1] - profile[start][1]) / length
            speed = speed_for_gradient(gradient, speeds)
            hours += length / 1000 / speed
        start = index
    return profile[-1][0] / 1000 / hours if hours else None
