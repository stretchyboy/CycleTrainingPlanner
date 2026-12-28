"""Named climbs, stored with their GPS line so they survive changes to the source ride."""

from dataclasses import astuple
from pathlib import Path

import yaml

from .recurring_climbs import Climb, TrackPoint
from .storage import _read_yaml, _write_yaml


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
