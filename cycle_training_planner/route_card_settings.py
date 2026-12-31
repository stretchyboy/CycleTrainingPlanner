"""The start time and stops chosen for a plan's route card."""

from datetime import time

import yaml

from .storage import _read_yaml, _write_yaml


def load_card_settings(path, distance_km=None):
    if not path.exists():
        return None
    try:
        value = _read_yaml(path)
        stops = []
        for stop in value["stops"]:
            item = {"km": float(stop["km"]), "label": str(stop["label"]), "minutes": int(stop["minutes"])}
            if "distance_remaining_km" in stop:
                item["distance_remaining_km"] = float(stop["distance_remaining_km"])
                item["lat"] = float(stop["lat"])
                item["lon"] = float(stop["lon"])
                if distance_km is not None:
                    item["km"] = distance_km - item["distance_remaining_km"]
                    if not 0 <= item["km"] <= distance_km:
                        raise ValueError("A saved waypoint is outside the route.")
            stops.append(item)
        turn_km = value.get("turn_km")
        return (
            time.fromisoformat(value["start_time"]), stops,
            None if turn_km is None else float(turn_km),
        )
    except (yaml.YAMLError, KeyError, TypeError) as exc:
        raise ValueError(f"{path.name} is not a valid route card file.") from exc


def save_card_settings(path, start_time, stops, turn_km=None):
    _write_yaml(path, {"start_time": f"{start_time:%H:%M}", "turn_km": turn_km, "stops": stops})
