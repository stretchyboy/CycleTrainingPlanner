import json
from datetime import date, timedelta
from pathlib import Path

from googleapiclient.errors import HttpError

from .sync_state import save_private_json


TASK_LIST_NAME = "Cycle Training"
TARGET_MARKER = "CycleTrainingPlanner target:"


def _target_identity(key):
    parts = key.rsplit("|", 2)
    if len(parts) == 3:
        return f"{parts[1]}|{parts[2]}"
    return key


def _task_target_identity(task):
    for line in (task.get("notes") or "").splitlines():
        if line.startswith(TARGET_MARKER):
            return _target_identity(line.partition(":")[2].strip())
    return None


def _tasklist_id(service):
    lists = list(_pages(lambda token: service.tasklists().list(maxResults=100, pageToken=token)))
    matches = [item for item in lists if item.get("title") == TASK_LIST_NAME]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one Google Tasks list named '{TASK_LIST_NAME}'; found {len(matches)}.")
    return matches[0]["id"]


def _tasks_for_list(service, list_id):
    return list(_pages(lambda token: service.tasks().list(
        tasklist=list_id, maxResults=100, pageToken=token,
        showCompleted=True, showHidden=True, showDeleted=True,
    )))


def _review_snapshot(tasks):
    return {
        task["id"]: {
            "etag": task.get("etag"),
            "status": task.get("status", "needsAction"),
            "deleted": bool(task.get("deleted")),
            "fields": _fields(task),
            "assigned": bool(task.get("assignmentInfo")),
        }
        for task in tasks
    }


def inspect_task_duplicates(service, data_dir, targets):
    list_id = _tasklist_id(service)
    remote = _tasks_for_list(service, list_id)
    state = _load_state(Path(data_dir) / "tasks-sync.json")
    entries = state["lists"].get(list_id, {})
    target_by_identity = {_target_identity(key): (key, body) for key, body in targets.items()}
    if len(target_by_identity) != len(targets):
        raise ValueError("Active plan has more than one target with the same week and task type.")

    candidates_by_identity = {identity: [] for identity in target_by_identity}
    for task in remote:
        identity = _task_target_identity(task)
        if identity in candidates_by_identity and not task.get("deleted"):
            candidates_by_identity[identity].append(task)

    groups = []
    snapshots = {}
    for identity, (key, body) in target_by_identity.items():
        candidates = candidates_by_identity[identity]
        if len(candidates) < 2:
            continue
        active_entry = entries.get(key)
        active_mapped_id = active_entry["id"] if active_entry else None
        mapped_ids = {
            entry["id"] for old_key, entry in entries.items()
            if _target_identity(old_key) == identity
        }
        completed = [task for task in candidates if task.get("status") == "completed"]
        recommended_id = None
        recommendation = None
        if len(completed) == 1:
            recommended_id = completed[0]["id"]
            recommendation = "Completed task"
        elif not completed:
            active_mapped = [task for task in candidates if task["id"] == active_mapped_id]
            mapped = [task for task in candidates if task["id"] in mapped_ids]
            if len(active_mapped) == 1:
                recommended_id = active_mapped[0]["id"]
                recommendation = "Active plan mapping"
            elif len(mapped) == 1:
                recommended_id = mapped[0]["id"]
                recommendation = "Saved local mapping"
            else:
                current = [task for task in candidates if _fields(task) == _fields(body)]
                if len(current) == 1:
                    recommended_id = current[0]["id"]
                    recommendation = "Already matches active plan"
        group_tasks = [
            {
                "id": task["id"],
                "title": task.get("title", ""),
                "notes": task.get("notes") or "",
                "status": task.get("status", "needsAction"),
                "due": (task.get("due") or "")[:10],
                "marker": next(
                    (
                        line for line in (task.get("notes") or "").splitlines()
                        if line.startswith(TARGET_MARKER)
                    ),
                    "",
                ),
                "mapped": task["id"] in mapped_ids,
                "active_mapped": task["id"] == active_mapped_id,
                "etag": task.get("etag"),
            }
            for task in candidates
        ]
        groups.append({
            "identity": identity,
            "key": key,
            "title": body["title"],
            "tasks": group_tasks,
            "completed_count": len(completed),
            "recommended_keep_id": recommended_id,
            "recommendation": recommendation,
        })
        snapshots[identity] = _review_snapshot(candidates)
    return groups, snapshots


def repair_task_duplicates(service, data_dir, targets, keep_ids, snapshots):
    list_id = _tasklist_id(service)
    remote = _tasks_for_list(service, list_id)
    target_by_identity = {_target_identity(key): (key, body) for key, body in targets.items()}
    candidates_by_identity = {identity: [] for identity in target_by_identity}
    for task in remote:
        identity = _task_target_identity(task)
        if identity in candidates_by_identity and not task.get("deleted"):
            candidates_by_identity[identity].append(task)

    duplicate_identities = {
        identity for identity, candidates in candidates_by_identity.items()
        if len(candidates) > 1
    }
    if set(keep_ids) != duplicate_identities or set(snapshots) != duplicate_identities:
        raise ValueError("The duplicate set changed; review it again before repairing.")

    state_path = Path(data_dir) / "tasks-sync.json"
    state = _load_state(state_path)
    entries = state["lists"].setdefault(list_id, {})
    operations = []
    for identity in sorted(duplicate_identities):
        candidates = candidates_by_identity[identity]
        current_snapshot = _review_snapshot(candidates)
        if current_snapshot != snapshots[identity]:
            raise ValueError("Google Tasks changed after review; review the duplicate set again.")
        if any(task.get("assignmentInfo") for task in candidates):
            raise ValueError(
                f"{identity} includes a task assigned from another Google service; "
                "remove that duplicate manually."
            )
        completed = [task for task in candidates if task.get("status") == "completed"]
        if len(completed) > 1:
            raise ValueError(
                f"{identity} has multiple completed tasks. No tasks were deleted; "
                "resolve this target manually."
            )
        keep_id = keep_ids[identity]
        kept = next((task for task in candidates if task["id"] == keep_id), None)
        if kept is None:
            raise ValueError(f"The selected task for {identity} is no longer available.")
        if completed and kept["id"] != completed[0]["id"]:
            raise ValueError(
                f"The completed task for {identity} must be kept. Review the duplicate set again."
            )
        if not kept.get("etag"):
            raise ValueError(f"Google Tasks did not return a version for the task kept for {identity}.")
        losers = [task for task in candidates if task["id"] != keep_id]
        for task in losers:
            if task.get("status") == "completed":
                raise ValueError(f"Repair will not delete a completed task ({task['id']}).")
            if not task.get("etag"):
                raise ValueError(f"Google Tasks did not return a version for duplicate task {task['id']}.")
        key, body = target_by_identity[identity]
        operations.append((identity, key, body, kept, losers))

    for identity, key, body, kept, _ in operations:
        fields = _fields(kept)
        for old_key in list(entries):
            if _target_identity(old_key) == identity:
                entries[old_key] = {"id": kept["id"], "fields": fields}
        entries[key] = {"id": kept["id"], "fields": fields}
    save_private_json(state_path, state)

    deleted = 0
    for identity, _, _, _, losers in operations:
        for task in losers:
            current = service.tasks().get(tasklist=list_id, task=task["id"]).execute()
            ignored_fields = {"etag", "position"} if deleted else {"etag"}
            reviewed_content = {key: value for key, value in task.items() if key not in ignored_fields}
            current_content = {key: value for key, value in current.items() if key not in ignored_fields}
            if (
                current.get("deleted")
                or current.get("status") != "needsAction"
                or current.get("assignmentInfo")
                or _task_target_identity(current) != identity
                or not current.get("etag")
                or current_content != reviewed_content
                or (deleted == 0 and current["etag"] != task.get("etag"))
            ):
                changed_fields = sorted(
                    key for key in set(reviewed_content) | set(current_content)
                    if reviewed_content.get(key) != current_content.get(key)
                )
                if current.get("etag") != task.get("etag"):
                    changed_fields.append("etag")
                detail = ", ".join(changed_fields) or "status or version unavailable"
                raise ValueError(
                    f"Duplicate task {task['id']} changed after review ({detail}); "
                    f"{deleted} duplicate(s) were deleted before stopping. Review the set again."
                )
            request = service.tasks().delete(tasklist=list_id, task=task["id"])
            request.headers["If-Match"] = current["etag"]
            request.execute()
            deleted += 1

    created, updated, stale = sync_tasks(service, data_dir, targets)
    return deleted, created, updated, stale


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
            notes.append(f"{TARGET_MARKER} {start.isoformat()}|{kind}")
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
            notes.append(f"{TARGET_MARKER} {start.isoformat()}|hill_repeat")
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
        "notes": task.get("notes") or "",
        "due": (task.get("due") or "")[:10],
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
    list_id = _tasklist_id(service)
    remote = _tasks_for_list(service, list_id)
    remote_by_id = {task["id"]: task for task in remote}
    state_path = Path(data_dir) / "tasks-sync.json"
    state = _load_state(state_path)
    entries = state["lists"].setdefault(list_id, {})
    operations = []

    for key, body in targets.items():
        identity = _target_identity(key)
        matching = [
            task for task in remote
            if _task_target_identity(task) == identity and not task.get("deleted")
        ]
        if len(matching) > 1:
            task_ids = ", ".join(sorted(task["id"] for task in matching))
            raise ValueError(
                f"More than one Google Task matches {body['title']} (IDs: {task_ids}); "
                "resolve duplicates before syncing."
            )

        entry = entries.get(key)
        related_entries = [
            (old_key, old_entry)
            for old_key, old_entry in entries.items()
            if old_key != key and _target_identity(old_key) == identity
        ]
        if entry:
            task = remote_by_id.get(entry["id"])
            if task is None or task.get("deleted"):
                raise ValueError(f"Previously synced task {body['title']} is missing or deleted; restore it before syncing.")
            if matching and matching[0]["id"] != entry["id"]:
                raise ValueError(f"Conflicting task mapping for {body['title']}; resolve it before syncing.")
            previous_fields = [entry["fields"]]
        elif related_entries:
            mapped_ids = {old_entry["id"] for _, old_entry in related_entries}
            if len(mapped_ids) > 1:
                raise ValueError(
                    f"Multiple saved Google Tasks match {body['title']}; "
                    "resolve the old task mappings before syncing."
                )
            task_id = next(iter(mapped_ids))
            task = remote_by_id.get(task_id)
            if task is None or task.get("deleted"):
                raise ValueError(f"Previously synced task {body['title']} is missing or deleted; restore it before syncing.")
            if matching and matching[0]["id"] != task_id:
                raise ValueError(f"Conflicting task mapping for {body['title']}; resolve it before syncing.")
            previous_fields = [old_entry["fields"] for _, old_entry in related_entries]
        else:
            task = matching[0] if matching else None
            previous_fields = []

        if task:
            current_fields = _fields(task)
            if previous_fields and current_fields not in (*previous_fields, _fields(body)):
                raise ValueError(f"Task {body['title']} was edited in Google Tasks; resolve the conflict before syncing.")
            if not previous_fields and current_fields != _fields(body):
                raise ValueError(f"Recovered task {body['title']} differs from the plan; resolve it before syncing.")
        operations.append((key, body, task, identity))

    created = updated = 0
    for key, body, task, identity in operations:
        if task is None:
            task = service.tasks().insert(tasklist=list_id, body=body).execute()
            created += 1
        elif _fields(task) != _fields(body):
            task, was_updated = _update_task(service, list_id, task, body)
            updated += int(was_updated)
        for old_key, old_entry in entries.items():
            if old_key != key and _target_identity(old_key) == identity and old_entry["id"] == task["id"]:
                old_entry["fields"] = _fields(body)
        entries[key] = {"id": task["id"], "fields": _fields(body)}
        save_private_json(state_path, state)
    target_identities = {_target_identity(key) for key in targets}
    stale_identities = {
        _target_identity(key) for key in entries
        if _target_identity(key) not in target_identities
    }
    stale = len(stale_identities)
    return created, updated, stale


def complete_tasks(service, data_dir, targets, completed_keys):
    unknown = completed_keys - targets.keys()
    if unknown:
        raise ValueError("Completed targets do not belong to the active plan.")
    list_id = _tasklist_id(service)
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
