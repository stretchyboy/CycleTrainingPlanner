import os
import re
import tempfile
import uuid
from datetime import date
from math import isfinite
from pathlib import Path

import yaml

from .cycle_training_planner import DEFAULT_ASCENT_PERCENTAGE
from .plan_builder import DEFAULT_PRE_EVENT_DISTANCE, FRACTIONAL_SETTINGS
from .prediction import DEFAULT_LUNCH_STOP_MINUTES, DEFAULT_SLOWDOWN_PERCENT


def _read_yaml(path):
    with path.open(encoding="utf-8") as source:
        value = yaml.safe_load(source)
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain a YAML mapping.")
    return value


def _plan_path(directory, plan_id):
    if (
        not isinstance(plan_id, str)
        or Path(plan_id).name != plan_id
        or not plan_id.endswith(".yaml")
        or plan_id == "default.yaml"
    ):
        raise ValueError("Invalid plan filename.")
    return directory / plan_id


def _read_plan(path):
    plan = _read_yaml(path)
    if (
        plan.get("version") != 1
        or not isinstance(plan.get("settings"), dict)
        or not isinstance(plan.get("route"), dict)
        or not isinstance(plan["settings"].get("planName"), str)
    ):
        raise ValueError(f"{path.name} is not a valid plan configuration.")
    settings = plan["settings"]
    settings.setdefault("ascentPercentage", DEFAULT_ASCENT_PERCENTAGE)
    settings.setdefault("lunchStopMinutes", DEFAULT_LUNCH_STOP_MINUTES)
    settings.setdefault("preEventDistance", DEFAULT_PRE_EVENT_DISTANCE)
    settings.setdefault("slowdownPercent", DEFAULT_SLOWDOWN_PERCENT)
    required = {
        "preEventDistance", "slowdownPercent",
        "start_date", "event_date", "currentWeeklyDistance", "currentLRDistance",
        "targetWeekPercentage", "targetRidePercentage", "secondRidePercentageOfL",
        "minSecondRide", "restCycleWeeks", "restPercentage", "restWeeks",
        "taperWeeks", "plateauWeeks", "week1Step", "stepAfterRest",
        "commutesPerWeek", "commutesPerRestWeek", "currentStandardCommute",
        "longCommute", "maxLongCommutes", "nonCommuteWeeks", "ascentPercentage",
        "lunchStopMinutes",
    }
    if not required.issubset(settings):
        raise ValueError(f"{path.name} is missing planning settings: {', '.join(sorted(required - settings.keys()))}.")
    for key in ("start_date", "event_date"):
        value = settings[key]
        if isinstance(value, date):
            settings[key] = value.isoformat()
        try:
            date.fromisoformat(settings[key])
        except (ValueError, TypeError) as exc:
            raise ValueError(f"{path.name}: {key} must be a date in YYYY-MM-DD format.") from exc
    for key in ("restWeeks", "nonCommuteWeeks"):
        if not isinstance(settings[key], list) or not all(type(value) is int for value in settings[key]):
            raise ValueError(f"{path.name}: {key} must be a list of whole week numbers.")
    for key in ("week1Step", "stepAfterRest"):
        if not isinstance(settings[key], bool):
            raise ValueError(f"{path.name}: {key} must be true or false.")
    for key in FRACTIONAL_SETTINGS:
        if type(settings[key]) not in (int, float) or not isfinite(settings[key]) or settings[key] < 0:
            raise ValueError(f"{path.name}: {key} must be a non-negative number.")
    for key in required - FRACTIONAL_SETTINGS - {"start_date", "event_date", "restWeeks", "nonCommuteWeeks", "week1Step", "stepAfterRest"}:
        if type(settings[key]) is not int or settings[key] < 0:
            raise ValueError(f"{path.name}: {key} must be a non-negative whole number.")
    if settings["restCycleWeeks"] == 0:
        raise ValueError(f"{path.name}: restCycleWeeks must be at least one.")
    route = plan["route"]
    if (
        not isinstance(route.get("name"), str)
        or not isinstance(route.get("source"), str)
        or type(route.get("distance_km")) not in (int, float)
        or not isfinite(route["distance_km"])
        or route["distance_km"] <= 0
        or "ascent_m" not in route
        or (route["ascent_m"] is not None and (
            type(route["ascent_m"]) not in (int, float)
            or not isfinite(route["ascent_m"])
            or route["ascent_m"] < 0
        ))
        or (route.get("source_id") is not None and not isinstance(route["source_id"], str))
    ):
        raise ValueError(f"{path.name} has an invalid route.")
    if "track" in route:
        track = route["track"]
        if not isinstance(track, list) or route["source"] != "GPX upload" or len(track) == 1:
            raise ValueError(f"{path.name} has an invalid route track.")
        previous_km = -1.0
        for point in track:
            if (
                not isinstance(point, dict)
                or not {"km", "lat", "lon"} <= point.keys()
                or any(type(point[key]) not in (int, float) or not isfinite(point[key])
                       for key in ("km", "lat", "lon"))
                or not previous_km <= point["km"] <= route["distance_km"] + 0.001
                or not -90 <= point["lat"] <= 90
                or not -180 <= point["lon"] <= 180
                or ("ele" in point and (type(point["ele"]) not in (int, float) or not isfinite(point["ele"])))
            ):
                raise ValueError(f"{path.name} has an invalid route track.")
            previous_km = point["km"]
        if track and (track[0]["km"] != 0 or abs(track[-1]["km"] - route["distance_km"]) > 0.001):
            raise ValueError(f"{path.name} has an invalid route track.")
    if "sessions" in route:
        sessions = route["sessions"]
        keys = {"name", "distance_km", "ascent_m", "source", "source_id", "start_ms", "elapsed_ms"}
        if not isinstance(sessions, list) or not sessions or route["source"] != "BikeComputer sessions backup":
            raise ValueError(f"{path.name} has invalid session details.")
        for session in sessions:
            if (
                not isinstance(session, dict)
                or set(session) != keys
                or not isinstance(session["name"], str)
                or session["source"] != "BikeComputer sessions backup"
                or not isinstance(session["source_id"], str)
                or not session["source_id"]
                or type(session["distance_km"]) not in (int, float)
                or not isfinite(session["distance_km"])
                or session["distance_km"] <= 0
                or (session["ascent_m"] is not None and (
                    type(session["ascent_m"]) not in (int, float)
                    or not isfinite(session["ascent_m"])
                    or session["ascent_m"] < 0
                ))
                or any(session[key] is not None and (
                    type(session[key]) is not int or session[key] <= 0
                ) for key in ("start_ms", "elapsed_ms"))
            ):
                raise ValueError(f"{path.name} has invalid session details.")
        if len({session["source_id"] for session in sessions}) != len(sessions):
            raise ValueError(f"{path.name} lists a session more than once.")
    return plan


def _write_yaml(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".plan-", dir=path.parent, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            yaml.safe_dump(value, output, sort_keys=False, allow_unicode=True)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def default_plan_id(directory):
    directory = Path(directory)
    selector = directory / "default.yaml"
    if not selector.exists():
        return None
    plan_id = _read_yaml(selector).get("plan")
    path = _plan_path(directory, plan_id)
    if not path.is_file():
        raise ValueError(f"The default plan {plan_id!r} does not exist.")
    return plan_id


def list_plans(directory):
    directory = Path(directory)
    active = default_plan_id(directory)
    if not directory.exists():
        return []
    plans = []
    for path in sorted(directory.glob("*.yaml")):
        if path.name == "default.yaml":
            continue
        plan = _read_plan(path)
        plans.append((path.name, plan["settings"]["planName"], "active" if path.name == active else "draft"))
    return plans


def load_plan(directory, plan_id):
    directory = Path(directory)
    plan = _read_plan(_plan_path(directory, plan_id))
    status = "active" if default_plan_id(directory) == plan_id else "draft"
    return plan["settings"]["planName"], status, plan


def load_default_plan(directory):
    plan_id = default_plan_id(directory)
    if plan_id is None:
        raise ValueError("No default plan has been selected.")
    return load_plan(directory, plan_id)[2]


def save_plan(directory, name, payload, active=False, plan_id=None):
    directory = Path(directory)
    current = default_plan_id(directory)
    if plan_id is not None:
        path = _plan_path(directory, plan_id)
        if not path.is_file():
            raise ValueError("The selected plan no longer exists.")
    if plan_id is None or (not active and plan_id == current):
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "plan"
        plan_id = f"{slug[:48]}-{uuid.uuid4().hex[:8]}.yaml"
    path = _plan_path(directory, plan_id)
    plan = {"version": 1, "settings": payload["settings"], "route": payload["route"]}
    if plan["settings"].get("planName") != name:
        raise ValueError("The plan name must match the plan settings.")
    _write_yaml(path, plan)
    if active:
        _write_yaml(directory / "default.yaml", {"plan": plan_id})
    return plan_id
