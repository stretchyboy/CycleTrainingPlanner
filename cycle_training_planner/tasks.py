import json
from datetime import date, timedelta
from pathlib import Path

from googleapiclient.errors import HttpError

from .sync_state import save_private_json


TASK_LIST_NAME = "Cycle Training"


def planned_tasks(plan_id, plan_name, weeks):
    targets = {}
    for week in weeks:
        start = date.fromisoformat(week["start"])
        end = date.fromisoformat(week["end"])
        for kind, label, distance, first, last in (
            ("weekly", "Weekly total", week["distance_km"], start, end),
            ("long", "Long ride", week["long_ride_km"], start + timedelta(days=4), end),
            ("second", "Second ride", week["second_ride_km"], start, end),
            ("commute", "Commute", week["commute_km"], start, start + timedelta(days=4)),
        ):
            if kind != "weekly" and distance <= 0:
                continue
            key = f"{plan_id}|{start.isoformat()}|{kind}"
            notes = [
                f"Plan: {plan_name}",
                f"Window: {first.isoformat()} to {last.isoformat()}",
                f"Ride matching week: {start.isoformat()} to {end.isoformat()} (window is a reminder)",
                f"Distance target: {distance:g} km",
            ]
            if kind == "long" and week["long_ride_ascent_m"] is not None:
                notes.append(f"Ascent target: {week['long_ride_ascent_m']} m")
            if kind == "second" and week.get("second_ride_ascent_m") is not None:
                notes.append(f"Ascent target: {week['second_ride_ascent_m']} m")
            if kind == "weekly" and week.get("weekly_ascent_target_m") is not None:
                notes.append(
                    f"Weekly ascent target (sum of non-commute tasks): "
                    f"{week['weekly_ascent_target_m']} m"
                )
                notes.append("Commutes are excluded from the climb target and progress.")
            if kind == "weekly" and week["other_riding_km"] > 0:
                notes.append(
                    f"Unassigned weekly distance: {week['other_riding_km']:g} km "
                    "(context for additional riding, not a required Hill Repeat distance)"
                )
            if kind == "commute":
                standard_count = week["standard_commute_count"]
                long_count = week["long_commute_count"]
                standard_km = week["standard_commute_km"]
                long_km = week["long_commute_km"]
                notes.extend([
                    f"Normal commutes: {standard_count} x {standard_km:g} km",
                    f"Long commutes: {long_count} x {long_km:g} km",
                ])
            notes.append(f"CycleTrainingPlanner target: {key}")
            targets[key] = {
                "title": f"Week {week['week']}: {label} - {distance:g} km",
                "notes": "\n".join(notes),
                "due": f"{last.isoformat()}T00:00:00.000Z",
            }

        hill_repeat_ascent = week.get("hill_repeat_ascent_m")
        hill_repeat_distance = week.get("other_riding_km", 0)
        if hill_repeat_distance > 0 or (hill_repeat_ascent is not None and hill_repeat_ascent > 0):
            key = f"{plan_id}|{start.isoformat()}|hill_repeat"
            notes = [
                f"Plan: {plan_name}",
                f"Window: {start.isoformat()} to {end.isoformat()}",
                f"Ride matching week: {start.isoformat()} to {end.isoformat()} (window is a reminder)",
                "Short, hard climbing repeats: ride to the climb, repeat the ascent and descent, then ride home.",
            ]
            if hill_repeat_ascent is not None and hill_repeat_ascent > 0:
                notes.append(f"Ascent target: {hill_repeat_ascent} m")
            elif week.get("weekly_ascent_target_m") is None:
                notes.append("No numeric climb target is available because route ascent is unavailable.")
            elif hill_repeat_ascent == 0:
                notes.append("No ascent target is assigned to this Hill Repeat task.")
            if hill_repeat_distance > 0:
                notes.append(
                    f"Unassigned weekly distance: {hill_repeat_distance:g} km "
                    "(context only; the Hill Repeat session can stay short)"
                )
            notes.append(f"CycleTrainingPlanner target: {key}")
            targets[key] = {
                "title": f"Week {week['week']}: Hill Repeat",
                "notes": "\n".join(notes),
                "due": f"{end.isoformat()}T00:00:00.000Z",
            }
    return targets


def _pages(list_request):
    page_token = None
    while True:
        response = list_request(page_token).execute()
        yield from response.get("items", [])
        page_token = response.get("nextPageToken")
        if not page_token:
            break


def _load_state(path):
    if not path.exists():
        return {"version": 1, "lists": {}}
    with path.open(encoding="utf-8") as source:
        state = json.load(source)
    if not isinstance(state, dict) or state.get("version") != 1 or not isinstance(state.get("lists"), dict):
        raise ValueError("Google Tasks sync state is invalid; restore it before syncing.")
    return state


def _fields(task):
    return {
        "title": task.get("title", ""),
        "notes": task.get("notes", ""),
        "due": task.get("due", "")[:10],
    }


def _update_task(service, list_id, task, body):
    original_fields = _fields(task)
    for attempt in range(2):
        current = service.tasks().get(tasklist=list_id, task=task["id"]).execute()
        if current.get("deleted"):
            raise ValueError(f"Previously synced task {body['title']} was deleted; restore it before syncing.")
        if _fields(current) == _fields(body):
            return current, False
        if _fields(current) != original_fields:
            raise ValueError(f"Task {body['title']} was edited in Google Tasks; resolve the conflict before syncing.")
        if not current.get("etag"):
            raise ValueError(f"Google Tasks did not return a version for {body['title']}; cannot safely update it.")
        request = service.tasks().patch(tasklist=list_id, task=task["id"], body=body)
        request.headers["If-Match"] = current["etag"]
        try:
            return request.execute(), True
        except HttpError as exc:
            if exc.resp.status != 412:
                raise
            if attempt == 1:
                raise ValueError(f"Task {body['title']} changed while syncing; try again.") from exc


def sync_tasks(service, data_dir, targets):
    lists = list(_pages(lambda token: service.tasklists().list(maxResults=100, pageToken=token)))
    matches = [item for item in lists if item.get("title") == TASK_LIST_NAME]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one Google Tasks list named '{TASK_LIST_NAME}'; found {len(matches)}.")
    list_id = matches[0]["id"]
    remote = list(_pages(lambda token: service.tasks().list(
        tasklist=list_id, maxResults=100, pageToken=token,
        showCompleted=True, showHidden=True, showDeleted=True,
    )))
    remote_by_id = {task["id"]: task for task in remote}
    state_path = Path(data_dir) / "tasks-sync.json"
    state = _load_state(state_path)
    entries = state["lists"].setdefault(list_id, {})
    operations = []

    for key, body in targets.items():
        marker = f"CycleTrainingPlanner target: {key}"
        matching = [
            task for task in remote
            if marker in task.get("notes", "").splitlines() and not task.get("deleted")
        ]
        if len(matching) > 1:
            raise ValueError(f"More than one task matches {body['title']}; resolve duplicates before syncing.")
        entry = entries.get(key)
        if entry:
            task = remote_by_id.get(entry["id"])
            if task is None or task.get("deleted"):
                raise ValueError(f"Previously synced task {body['title']} is missing or deleted; restore it before syncing.")
            if matching and matching[0]["id"] != entry["id"]:
                raise ValueError(f"Conflicting task mapping for {body['title']}; resolve it before syncing.")
            if _fields(task) != entry["fields"] and _fields(task) != _fields(body):
                raise ValueError(f"Task {body['title']} was edited in Google Tasks; resolve the conflict before syncing.")
        else:
            task = matching[0] if matching else None
            if task and _fields(task) != _fields(body):
                raise ValueError(f"Recovered task {body['title']} differs from the plan; resolve it before syncing.")
        operations.append((key, body, task))

    created = updated = 0
    for key, body, task in operations:
        if task is None:
            task = service.tasks().insert(tasklist=list_id, body=body).execute()
            created += 1
        elif _fields(task) != _fields(body):
            task, was_updated = _update_task(service, list_id, task, body)
            updated += int(was_updated)
        entries[key] = {"id": task["id"], "fields": _fields(body)}
        save_private_json(state_path, state)
    stale = sum(1 for key in entries if key not in targets)
    return created, updated, stale


def complete_tasks(service, data_dir, targets, completed_keys):
    unknown = completed_keys - targets.keys()
    if unknown:
        raise ValueError("Completed targets do not belong to the active plan.")
    lists = list(_pages(lambda token: service.tasklists().list(maxResults=100, pageToken=token)))
    matches = [item for item in lists if item.get("title") == TASK_LIST_NAME]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one Google Tasks list named '{TASK_LIST_NAME}'; found {len(matches)}.")
    list_id = matches[0]["id"]
    state = _load_state(Path(data_dir) / "tasks-sync.json")
    entries = state["lists"].get(list_id, {})
    for key in completed_keys:
        if key not in entries:
            raise ValueError("Sync active-plan targets to Google Tasks before completing them.")

    completed = 0
    for key in sorted(completed_keys):
        body = targets[key]
        entry = entries[key]
        if entry["fields"] != _fields(body):
            raise ValueError(f"Task {body['title']} is out of date; sync the active plan before completing it.")
        for attempt in range(2):
            task = service.tasks().get(tasklist=list_id, task=entry["id"]).execute()
            if task.get("deleted"):
                raise ValueError(f"Task {body['title']} was deleted; restore it before completing it.")
            if _fields(task) != entry["fields"]:
                raise ValueError(f"Task {body['title']} was edited in Google Tasks; resolve the conflict before completing it.")
            if task.get("status") == "completed":
                break
            if not task.get("etag"):
                raise ValueError(f"Google Tasks did not return a version for {body['title']}; cannot safely complete it.")
            request = service.tasks().patch(
                tasklist=list_id, task=entry["id"], body={"status": "completed"},
            )
            request.headers["If-Match"] = task["etag"]
            try:
                request.execute()
                completed += 1
                break
            except HttpError as exc:
                if exc.resp.status != 412:
                    raise
                if attempt == 1:
                    raise ValueError(f"Task {body['title']} changed while completing it; try again.") from exc
    return completed
