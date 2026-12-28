"""The start time and stops chosen for a plan's route card."""

from datetime import time

import yaml

from .storage import _read_yaml, _write_yaml


def load_card_settings(path):
    if not path.exists():
        return None
    try:
        value = _read_yaml(path)
        stops = [
            {"km": float(stop["km"]), "label": str(stop["label"]), "minutes": int(stop["minutes"])}
            for stop in value["stops"]
        ]
        turn_km = value.get("turn_km")
        return (
            time.fromisoformat(value["start_time"]), stops,
            None if turn_km is None else float(turn_km),
        )
    except (yaml.YAMLError, KeyError, TypeError) as exc:
        raise ValueError(f"{path.name} is not a valid route card file.") from exc


def save_card_settings(path, start_time, stops, turn_km=None):
    _write_yaml(path, {"start_time": f"{start_time:%H:%M}", "turn_km": turn_km, "stops": stops})
