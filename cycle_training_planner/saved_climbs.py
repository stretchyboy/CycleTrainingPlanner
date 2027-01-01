"""Named climbs, stored with their GPS line so they survive changes to the source ride."""

from dataclasses import astuple, replace
import json
from pathlib import Path
import urllib.parse
import urllib.request

import yaml

from .climbing import _distance_metres
from .recurring_climbs import Climb, TrackPoint, matching_efforts
from .storage import _read_yaml, _write_yaml


ROUTE_NAME_START_TOLERANCE_METRES = 125
ROUTE_NAME_MIN_COVERAGE = 0.8


def load_saved_climbs(path):
    path = Path(path)
    if not path.exists():
        return {}
    try:
        return {
            name: Climb(entry["session_id"], tuple(TrackPoint(*point) for point in entry["points"]))
            for name, entry in _read_yaml(path)["climbs"].items()
        }
    except (yaml.YAMLError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"{path.name} is not a valid saved climbs file.") from exc


def _write_climbs(path, climbs):
    _write_yaml(Path(path), {"climbs": {
        name: {"session_id": climb.session_id, "points": [list(astuple(point)) for point in climb.points]}
        for name, climb in climbs.items()
    }})


def save_climb(path, name, climb):
    name = name.strip()
    if not name:
        raise ValueError("Give the climb a name.")
    climbs = load_saved_climbs(path)
    if name.casefold() in (existing.casefold() for existing in climbs):
        raise ValueError(f"A climb called {name!r} is already saved. Remove it first or use another name.")
    _write_climbs(path, {**climbs, name: climb})
    return name


def remove_climb(path, name):
    climbs = load_saved_climbs(path)
    climbs.pop(name, None)
    _write_climbs(path, climbs)


def rename_climb(path, old_name, new_name):
    new_name = new_name.strip()
    if not new_name:
        raise ValueError("Give the climb a name.")
    climbs = load_saved_climbs(path)
    if old_name not in climbs:
        raise ValueError("This climb no longer exists.")
    if any(name != old_name and name.casefold() == new_name.casefold() for name in climbs):
        raise ValueError(f"A climb called {new_name!r} is already saved.")
    _write_climbs(path, {new_name if name == old_name else name: climb for name, climb in climbs.items()})


def named_route_climbs(climbs, saved):
    result = []
    for climb in climbs:
        item = dict(climb)
        reference = item.get("reference")
        if reference:
            track = tuple(replace(point, time_ms=index + 1) for index, point in enumerate(reference.points))
            for name, existing in saved.items():
                matches = matching_efforts(
                    existing, {0: [track]}, start_tolerance=ROUTE_NAME_START_TOLERANCE_METRES,
                )
                if any(match.distance_m >= reference.distance_m * ROUTE_NAME_MIN_COVERAGE for match in matches):
                    item["name"] = name
                    break
        result.append(item)
    return result


def suggest_climb_name(climb):
    top = climb.points[-1]
    lat, lon = top.latitude / 1_000_000, top.longitude / 1_000_000
    query = (
        f'[out:json][timeout:20];(nwr["name"]["natural"~"^(peak|saddle)$"](around:1000,{lat},{lon});'
        f'nwr["name"]["place"~"^(locality|hamlet|village)$"](around:1000,{lat},{lon});'
        f'way["name"]["highway"](around:100,{lat},{lon}););out center;'
    )
    request = urllib.request.Request(
        "https://overpass-api.de/api/interpreter",
        data=urllib.parse.urlencode({"data": query}).encode(),
        headers={"User-Agent": "CycleTrainingPlanner/1.0"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        data = json.load(response)
    if not isinstance(data, dict) or not isinstance(data.get("elements"), list):
        raise ValueError("Overpass returned an invalid response.")
    if data.get("remark"):
        raise ValueError(f"Overpass could not complete the search: {data['remark']}")
    candidates = []
    for element in data["elements"]:
        if not isinstance(element, dict) or not isinstance(element.get("tags", {}), dict):
            raise ValueError("Overpass returned an invalid feature.")
        tags = element.get("tags", {})
        name = tags.get("name", "")
        if not isinstance(name, str):
            raise ValueError("Overpass returned an invalid feature name.")
        name = name.strip()
        center = element.get("center", element)
        if not isinstance(center, dict):
            raise ValueError("Overpass returned invalid feature coordinates.")
        if not name or not isinstance(center.get("lat"), (float, int)) or not isinstance(center.get("lon"), (float, int)):
            continue
        kind = 0 if tags.get("natural") in ("peak", "saddle") else 1 if tags.get("place") else 2
        distance = _distance_metres(
            (top.latitude, top.longitude), (center["lat"] * 1_000_000, center["lon"] * 1_000_000),
        )
        candidates.append((kind, distance, name))
    return min(candidates)[2] if candidates else None
