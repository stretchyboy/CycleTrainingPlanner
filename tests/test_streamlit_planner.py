import hashlib
import io
import json
import sqlite3
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
import streamlit as st
import yaml
from googleapiclient.errors import HttpError
from httplib2 import Response
from streamlit.testing.v1 import AppTest

from cycle_training_planner import Plan
from cycle_training_planner.drive import drive_service, refresh_routes_backup, refresh_sessions_backup, tasks_service
from cycle_training_planner.plan_builder import build_plan
from cycle_training_planner.routes import (
    Route, Session, combine_sessions, overlapping_sessions, route_from_gpx,
    routes_from_backup, sessions_from_backup,
)
from cycle_training_planner.sessions import recent_weekly_distance
from cycle_training_planner.storage import (
    default_plan_id, list_plans, load_default_plan, load_plan, save_plan,
)
from cycle_training_planner.tasks import planned_tasks, sync_tasks


@pytest.fixture
def settings():
    plan = Plan()
    keys = (
        "currentWeeklyDistance", "currentLRDistance", "targetWeekPercentage",
        "targetRidePercentage", "secondRidePercentageOfL", "minSecondRide",
        "restCycleWeeks", "restPercentage", "restWeeks", "taperWeeks",
        "plateauWeeks", "week1Step", "stepAfterRest", "commutesPerWeek",
        "commutesPerRestWeek", "currentStandardCommute", "longCommute",
        "maxLongCommutes", "nonCommuteWeeks",
    )
    result = {key: getattr(plan, key) for key in keys}
    result.update(
        planName="Test event", start_date="2026-12-21", event_date="2027-01-17",
        restCycleWeeks=100, taperWeeks=1, plateauWeeks=0, maxLongCommutes=0,
    )
    return result


@pytest.fixture
def route():
    return {
        "name": "Test route", "distance_km": 100.0, "ascent_m": 500.0,
        "source": "GPX upload", "source_id": None,
    }


def test_plan_spans_year_and_accepts_zero_long_commutes(settings, route):
    weeks = build_plan(settings, route)
    assert [week["start"] for week in weeks] == [
        "2026-12-21", "2026-12-28", "2027-01-04", "2027-01-11",
    ]
    assert weeks[-1]["end"] == "2027-01-17"
    assert weeks[-1]["reduced"]


def test_plan_includes_long_ride_ascent_target(settings, route):
    settings["commutesPerWeek"] = 0
    settings["commutesPerRestWeek"] = 0
    weeks = build_plan(settings, route)
    assert any(week["long_ride_ascent_m"] > 0 for week in weeks)
    assert weeks[-1]["long_ride_ascent_m"] < weeks[-2]["long_ride_ascent_m"]

    route["ascent_m"] = None
    weeks = build_plan(settings, route)
    assert all(week["long_ride_ascent_m"] is None for week in weeks)


def test_no_progression_weeks_are_reported(settings, route):
    settings["event_date"] = settings["start_date"]
    settings["taperWeeks"] = 0
    with pytest.raises(ValueError, match="no progression weeks"):
        build_plan(settings, route)


def test_gpx_route_and_missing_elevation():
    gpx = b"""<?xml version="1.0"?>
    <gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">
      <rte><name>Test</name><rtept lat="53" lon="-1"/><rtept lat="53.01" lon="-1"/></rte>
    </gpx>"""
    route = route_from_gpx(io.BytesIO(gpx), "upload.gpx")
    assert 1.0 < route.distance_km < 1.2
    assert route.ascent_m is None


def test_routes_backup_reads_distance_and_handles_missing_ascent(tmp_path):
    path = tmp_path / "routes.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE routes (_id INTEGER, title TEXT, distance FLOAT, elevation INTEGER)")
        db.executemany("INSERT INTO routes VALUES (?, ?, ?, ?)", [(1, "A", 43.5, 800), (2, "B", 50, 0)])
    result = routes_from_backup(path)
    assert (result[0].distance_km, result[0].ascent_m) == (43.5, 800)
    assert result[1].ascent_m is None


def test_sessions_backup_converts_metres_and_identifies_recordings(tmp_path):
    path = tmp_path / "sessions.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE sessions (_id INTEGER, title TEXT, starttime INTEGER, "
            "distance FLOAT, meters INTEGER, overalltime INTEGER)"
        )
        db.executemany(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)",
            [(1, "Morning ride", 1683982800000, 100500, 1400, 3600000),
             (2, "", None, 1000, 0, None), (3, "Empty", 1683982800000, 0, 0, 0)],
        )
    sessions = sessions_from_backup(path)
    assert len(sessions) == 2
    assert sessions[0].name.startswith("Morning ride (")
    assert sessions[0].distance_km == 100.5
    assert sessions[0].ascent_m == 1400
    assert sessions[0].source_id == "1"
    assert sessions[0].elapsed_ms == 3600000
    assert sessions[1].name == "Session (date unavailable)"
    assert sessions[1].ascent_m is None


def test_combine_sessions_reports_missing_ascent_and_overlap():
    first = Session("Part 1", 50, 900, "BikeComputer sessions backup", "1", 1000, 5000)
    second = Session("Part 2", 30, None, "BikeComputer sessions backup", "2", 4000, 5000)
    adjacent = Session("Part 3", 5, 50, "BikeComputer sessions backup", "3", 9000, 1000)
    route = combine_sessions([first, second, adjacent])
    assert route["distance_km"] == 85
    assert route["ascent_m"] is None
    assert [item["source_id"] for item in route["sessions"]] == ["1", "2", "3"]
    assert overlapping_sessions([first, second, adjacent]) == [(first, second)]
    with pytest.raises(ValueError, match="more than once"):
        combine_sessions([first, first])


def test_combine_sessions_adds_ascent_when_complete():
    first = Session("Part 1", 10, 100, "BikeComputer sessions backup", "1", 1000, 1000)
    second = Session("Part 2", 20, 200, "BikeComputer sessions backup", "2", 2000, 1000)
    route = combine_sessions([first, second])
    assert route["distance_km"] == 30
    assert route["ascent_m"] == 300
    assert overlapping_sessions([first, second]) == []


def test_recent_weekly_distance_uses_28_calendar_days_and_zero_ride_weeks(tmp_path):
    today = date(2026, 12, 27)
    def timestamp(day):
        return int(datetime.combine(day, time.min).timestamp() * 1000)

    path = tmp_path / "sessions.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE sessions (starttime INTEGER, distance FLOAT)")
        db.executemany(
            "INSERT INTO sessions VALUES (?, ?)",
            [(timestamp(today - timedelta(days=28)), 100000),
             (timestamp(today - timedelta(days=27)), 20000),
             (timestamp(today), 60000),
             (timestamp(today + timedelta(days=1)), 100000)],
        )
    average, count, start, end = recent_weekly_distance(path, today)
    assert (average, count) == (20, 2)
    assert start == today - timedelta(days=27)
    assert end == today


def test_recent_weekly_distance_reports_no_sessions(tmp_path):
    path = tmp_path / "sessions.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE sessions (starttime INTEGER, distance FLOAT)")
    with pytest.raises(ValueError, match="No sessions"):
        recent_weekly_distance(path, date(2026, 12, 27))


def test_yaml_drafts_active_selector_and_active_copy(tmp_path, settings, route):
    payload = {"settings": settings, "route": route, "weeks": [{"distance_km": 3}]}
    active = save_plan(tmp_path, settings["planName"], payload, active=True)
    assert default_plan_id(tmp_path) == active
    assert yaml.safe_load((tmp_path / "default.yaml").read_text()) == {"plan": active}
    assert "weeks" not in yaml.safe_load((tmp_path / active).read_text())

    draft = save_plan(tmp_path, settings["planName"], payload, plan_id=active)
    assert draft != active
    assert default_plan_id(tmp_path) == active
    assert {row[2] for row in list_plans(tmp_path)} == {"active", "draft"}
    assert load_plan(tmp_path, draft)[2]["settings"] == settings

    save_plan(tmp_path, settings["planName"], payload, active=True, plan_id=draft)
    assert default_plan_id(tmp_path) == draft
    assert load_plan(tmp_path, active)[1] == "draft"
    assert load_default_plan(tmp_path)["settings"] == settings


def test_hand_edited_unquoted_yaml_dates(settings, route, tmp_path):
    plan_id = save_plan(tmp_path, settings["planName"], {"settings": settings, "route": route})
    path = tmp_path / plan_id
    content = path.read_text().replace("'2026-12-21'", "2026-12-21")
    path.write_text(content)
    assert load_plan(tmp_path, plan_id)[2]["settings"]["start_date"] == "2026-12-21"


def test_invalid_default_selector_is_not_silently_ignored(tmp_path):
    (tmp_path / "default.yaml").write_text("plan: ../outside.yaml\n")
    with pytest.raises(ValueError, match="Invalid plan filename"):
        list_plans(tmp_path)


class FakeRequest:
    def __init__(self, value):
        self.value = value

    def execute(self):
        return self.value


class FakeFiles:
    def __init__(self, content):
        self.content = content
        self.downloads = 0

    def list(self, **kwargs):
        return FakeRequest({
            "files": [
                {"id": "latest", "modifiedTime": "2026-12-27T00:00:00Z",
                 "md5Checksum": hashlib.md5(self.content).hexdigest()},
                {"id": "older", "modifiedTime": "2026-01-01T00:00:00Z"},
            ]
        })

    def get_media(self, fileId):
        assert fileId == "latest"
        self.downloads += 1
        return self.content


class FakeService:
    def __init__(self, content):
        self.api = FakeFiles(content)

    def files(self):
        return self.api


class FakeDownloader:
    def __init__(self, output, request):
        self.output = output
        self.content = request

    def next_chunk(self):
        self.output.write(self.content)
        return None, True


def test_drive_refresh_uses_latest_and_reuses_verified_backup(tmp_path, monkeypatch):
    source = tmp_path / "source.db"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE routes (_id INTEGER, title TEXT, distance FLOAT, elevation INTEGER)")
    service = FakeService(source.read_bytes())
    monkeypatch.setattr("cycle_training_planner.drive.MediaIoBaseDownload", FakeDownloader)
    path, _, changed = refresh_routes_backup(service, tmp_path / "cache")
    assert changed and path.is_file()
    assert refresh_routes_backup(service, tmp_path / "cache")[2] is False
    assert service.api.downloads == 1
    path.write_bytes(b"corrupted")
    assert refresh_routes_backup(service, tmp_path / "cache")[2] is True
    assert service.api.downloads == 2


def test_sessions_backup_refresh_validates_and_reuses_download(tmp_path, monkeypatch):
    source = tmp_path / "source.db"
    with sqlite3.connect(source) as db:
        db.execute(
            "CREATE TABLE sessions (_id INTEGER, title TEXT, starttime INTEGER, "
            "distance FLOAT, meters INTEGER, overalltime INTEGER)"
        )
    service = FakeService(source.read_bytes())
    monkeypatch.setattr("cycle_training_planner.drive.MediaIoBaseDownload", FakeDownloader)
    path, _, changed = refresh_sessions_backup(service, tmp_path / "cache")
    assert changed
    assert path.name == "backuped_sessions.db"
    assert (path.parent / "sessions-backup.json").exists()
    assert refresh_sessions_backup(service, tmp_path / "cache")[2] is False
    assert service.api.downloads == 1


def test_drive_service_authorizes_uploaded_credentials_without_saving_them(tmp_path, monkeypatch):
    config = {"installed": {
        "client_id": "test-client", "client_secret": "test-secret",
        "auth_uri": "https://example.com/auth", "token_uri": "https://example.com/token",
    }}
    credentials = Mock()
    credentials.to_json.return_value = '{"token": "test-token"}'
    flow = Mock()
    flow.run_local_server.return_value = credentials
    factory = Mock(return_value=flow)
    builder = Mock(return_value="service")
    monkeypatch.setattr("cycle_training_planner.drive.InstalledAppFlow.from_client_config", factory)
    monkeypatch.setattr("cycle_training_planner.drive.build", builder)

    assert drive_service(json.dumps(config).encode(), tmp_path) == "service"
    assert factory.call_args.args[0] == config
    assert set(path.name for path in tmp_path.iterdir()) == {"drive-token.json"}
    assert (tmp_path / "drive-token.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("content", [b"not json", b"[]", b'{"installed": {}}'])
def test_drive_service_rejects_invalid_uploaded_credentials(tmp_path, content):
    with pytest.raises(ValueError, match="OAuth credentials"):
        drive_service(content, tmp_path)
    assert not list(tmp_path.iterdir())


def test_drive_service_reuses_saved_token_without_credentials_file(tmp_path, monkeypatch):
    (tmp_path / "drive-token.json").write_text('{"token": "test-token"}')
    credentials = Mock(expired=False, valid=True)
    credentials.to_json.return_value = '{"token": "test-token"}'
    monkeypatch.setattr(
        "cycle_training_planner.drive.Credentials.from_authorized_user_file",
        Mock(return_value=credentials),
    )
    factory = Mock()
    monkeypatch.setattr("cycle_training_planner.drive.InstalledAppFlow.from_client_config", factory)
    monkeypatch.setattr("cycle_training_planner.drive.build", Mock(return_value="service"))
    assert drive_service(None, tmp_path) == "service"
    factory.assert_not_called()


def test_tasks_service_uses_separate_write_scoped_authorization(tmp_path, monkeypatch):
    config = {"installed": {
        "client_id": "test-client", "client_secret": "test-secret",
        "auth_uri": "https://example.com/auth", "token_uri": "https://example.com/token",
    }}
    credentials = Mock()
    credentials.to_json.return_value = '{"token": "test-token"}'
    flow = Mock()
    flow.run_local_server.return_value = credentials
    factory = Mock(return_value=flow)
    monkeypatch.setattr("cycle_training_planner.drive.InstalledAppFlow.from_client_config", factory)
    monkeypatch.setattr("cycle_training_planner.drive.build", Mock(return_value="service"))

    assert tasks_service(json.dumps(config).encode(), tmp_path) == "service"
    assert factory.call_args.args[1] == ["https://www.googleapis.com/auth/tasks"]
    assert (tmp_path / "tasks-token.json").stat().st_mode & 0o777 == 0o600


class FakeTaskRequest:
    def __init__(self, action):
        self.action = action
        self.headers = {}

    def execute(self):
        return self.action()


class FakeTasksService:
    def __init__(self):
        self.items = {}
        self.names = [{"id": "list-1", "title": "Cycle Training"}]
        self.insert_count = 0
        self.patch_count = 0
        self.etag_version = 0
        self.precondition_failures = 0

    def bump_etag(self, item):
        self.etag_version += 1
        item["etag"] = f'"{self.etag_version}"'

    def tasklists(self):
        return self

    def tasks(self):
        return self

    def list(self, **kwargs):
        if "tasklist" not in kwargs:
            return FakeTaskRequest(lambda: {"items": self.names})
        return FakeTaskRequest(lambda: {"items": [dict(item) for item in self.items.values()]})

    def insert(self, tasklist, body):
        def action():
            self.insert_count += 1
            for existing in self.items.values():
                self.bump_etag(existing)
            task = {"id": str(self.insert_count), "status": "needsAction", **body}
            self.bump_etag(task)
            self.items[task["id"]] = task
            return dict(task)
        return FakeTaskRequest(action)

    def get(self, tasklist, task):
        return FakeTaskRequest(lambda: dict(self.items[task]))

    def patch(self, tasklist, task, body):
        request = FakeTaskRequest(None)

        def action():
            if self.precondition_failures:
                self.precondition_failures -= 1
                self.bump_etag(self.items[task])
            if request.headers.get("If-Match") != self.items[task].get("etag"):
                raise HttpError(Response({"status": "412"}), b'{"error": {"message": "Precondition check failed."}}')
            self.patch_count += 1
            self.items[task].update(body)
            self.bump_etag(self.items[task])
            return dict(self.items[task])
        request.action = action
        return request


@pytest.fixture
def task_weeks():
    return [{
        "week": 1, "start": "2027-01-04", "end": "2027-01-10",
        "distance_km": 100, "long_ride_km": 60, "long_ride_ascent_m": 500,
        "second_ride_km": 25, "commute_km": 15, "other_riding_km": 0,
        "standard_commute_count": 1, "standard_commute_km": 7,
        "long_commute_count": 1, "long_commute_km": 8,
    }]


def test_tasks_sync_is_repeatable_and_preserves_completion(tmp_path, task_weeks):
    service = FakeTasksService()
    targets = planned_tasks("plan.yaml", "Test", task_weeks)
    assert len(targets) == 4
    long_ride = targets["plan.yaml|2027-01-04|long"]
    assert long_ride["due"] == "2027-01-10T00:00:00.000Z"
    assert "Window: 2027-01-08 to 2027-01-10" in long_ride["notes"]
    assert "Ascent target: 500 m" in long_ride["notes"]
    commute = targets["plan.yaml|2027-01-04|commute"]
    assert commute["due"] == "2027-01-08T00:00:00.000Z"
    assert "Window: 2027-01-04 to 2027-01-08" in commute["notes"]
    assert "Normal commutes: 1 x 7 km" in commute["notes"]
    assert "Long commutes: 1 x 8 km" in commute["notes"]
    assert sync_tasks(service, tmp_path, targets) == (4, 0, 0)
    service.items["2"]["status"] = "completed"
    assert sync_tasks(service, tmp_path, targets) == (0, 0, 0)

    task_weeks[0]["long_ride_km"] = 65
    targets = planned_tasks("plan.yaml", "Test", task_weeks)
    assert sync_tasks(service, tmp_path, targets) == (0, 1, 0)
    assert service.items["2"]["status"] == "completed"
    assert "65 km" in service.items["2"]["title"]
    assert (tmp_path / "tasks-sync.json").stat().st_mode & 0o777 == 0o600


def test_tasks_sync_reports_conflicts_and_missing_targets(tmp_path, task_weeks):
    service = FakeTasksService()
    targets = planned_tasks("plan.yaml", "Test", task_weeks)
    sync_tasks(service, tmp_path, targets)
    service.items["1"]["notes"] += "\nManual edit"
    with pytest.raises(ValueError, match="edited in Google Tasks"):
        sync_tasks(service, tmp_path, targets)
    assert service.insert_count == 4
    assert service.patch_count == 0

    service.items["1"]["notes"] = targets["plan.yaml|2027-01-04|weekly"]["notes"]
    service.items["2"]["deleted"] = True
    with pytest.raises(ValueError, match="missing or deleted"):
        sync_tasks(service, tmp_path, targets)


def test_tasks_sync_recovers_created_tasks_and_leaves_old_targets(tmp_path, task_weeks):
    service = FakeTasksService()
    targets = planned_tasks("plan.yaml", "Test", task_weeks)
    first = next(iter(targets.values()))
    service.insert(tasklist="list-1", body=first).execute()
    assert sync_tasks(service, tmp_path, targets) == (3, 0, 0)

    task_weeks[0]["second_ride_km"] = 0
    targets = planned_tasks("plan.yaml", "Test", task_weeks)
    assert sync_tasks(service, tmp_path, targets) == (0, 0, 1)
    assert len(service.items) == 4


def test_commute_targets_reflect_progression_rest_and_holidays(settings, route):
    settings.update(
        event_date="2027-01-31", currentWeeklyDistance=25,
        currentStandardCommute=7, longCommute=15, maxLongCommutes=2,
        commutesPerWeek=10, commutesPerRestWeek=8, restWeeks=[3],
        nonCommuteWeeks=[4], week1Step=False, stepAfterRest=True,
    )
    weeks = build_plan(settings, route)
    targets = planned_tasks("plan.yaml", "Test", weeks)

    first = targets["plan.yaml|2026-12-21|commute"]
    assert "Distance target: 70 km" in first["notes"]
    assert "Normal commutes: 10 x 7 km" in first["notes"]

    normal = targets["plan.yaml|2026-12-28|commute"]
    assert "Normal commutes: 9 x 7 km" in normal["notes"]
    assert "Long commutes: 1 x 15 km" in normal["notes"]
    assert "Distance target: 78 km" in normal["notes"]

    reduced = targets["plan.yaml|2027-01-04|commute"]
    assert "Normal commutes: 8 x 7 km" in reduced["notes"]
    assert "Long commutes: 0 x 15 km" in reduced["notes"]
    assert "plan.yaml|2027-01-11|commute" not in targets


def test_progression_builds_from_initial_no_commute_week(settings, route):
    settings.update(
        event_date="2027-05-09", currentWeeklyDistance=24, currentLRDistance=0,
        currentStandardCommute=7, longCommute=15, maxLongCommutes=0,
        commutesPerWeek=10, commutesPerRestWeek=8, restCycleWeeks=4,
        nonCommuteWeeks=[1, 7], week1Step=False,
    )
    weeks = build_plan(settings, route)

    assert (weeks[0]["distance_km"], weeks[0]["commute_km"], weeks[0]["long_ride_km"]) == (24, 0, 24)
    assert weeks[1]["commute_km"] == 70
    assert 24 <= weeks[1]["long_ride_km"] <= 35
    assert weeks[6]["commute_km"] == 0
    assert weeks[6]["distance_km"] == weeks[5]["distance_km"]
    assert weeks[6]["long_ride_km"] == weeks[5]["long_ride_km"]
    assert weeks[6]["second_ride_km"] == weeks[5]["second_ride_km"]
    assert weeks[6]["other_riding_km"] == 70
    holiday_task = planned_tasks("plan.yaml", "Test", weeks)["plan.yaml|2027-02-01|weekly"]
    assert "Other riding, not assigned to a specific ride: 70 km" in holiday_task["notes"]


def test_only_first_week_of_later_holiday_pauses_progression(settings, route):
    settings.update(
        event_date="2027-03-07", currentWeeklyDistance=100,
        currentStandardCommute=7, commutesPerWeek=10, maxLongCommutes=0,
        nonCommuteWeeks=[4, 5], restCycleWeeks=100, week1Step=False,
    )
    weeks = build_plan(settings, route)
    assert weeks[3]["distance_km"] == weeks[2]["distance_km"]
    assert weeks[3]["long_ride_km"] == weeks[2]["long_ride_km"]
    assert weeks[4]["distance_km"] > weeks[3]["distance_km"]


def test_progression_keeps_initial_holidays_and_no_commute_plans_reasonable(settings, route):
    settings.update(
        event_date="2027-02-14", currentWeeklyDistance=24,
        currentStandardCommute=7, commutesPerWeek=10, maxLongCommutes=0,
        nonCommuteWeeks=[1, 2], restCycleWeeks=100, week1Step=False,
    )
    weeks = build_plan(settings, route)
    assert weeks[0]["distance_km"] == 24
    assert 24 < weeks[1]["distance_km"] < 50
    assert weeks[2]["commute_km"] == 70

    settings["nonCommuteWeeks"] = list(range(1, len(weeks) + 1))
    weeks = build_plan(settings, route)
    assert weeks[0]["distance_km"] == 24
    assert all(week["commute_km"] == 0 for week in weeks)
    assert weeks[-2]["distance_km"] == 150


def test_sync_adds_commute_without_duplicating_existing_targets(tmp_path, task_weeks):
    service = FakeTasksService()
    targets = planned_tasks("plan.yaml", "Test", task_weeks)
    old_targets = {key: value for key, value in targets.items() if not key.endswith("|commute")}
    assert sync_tasks(service, tmp_path, old_targets) == (3, 0, 0)
    assert sync_tasks(service, tmp_path, targets) == (1, 0, 0)
    assert sync_tasks(service, tmp_path, targets) == (0, 0, 0)


def test_tasks_sync_refreshes_etags_after_inserting_another_task(tmp_path, task_weeks):
    service = FakeTasksService()
    full_targets = planned_tasks("plan.yaml", "Test", task_weeks)
    original = {key: value for key, value in full_targets.items() if not key.endswith("|second")}
    assert sync_tasks(service, tmp_path, original) == (3, 0, 0)

    task_weeks[0]["commute_km"] = 16
    task_weeks[0]["long_commute_km"] = 9
    targets = planned_tasks("plan.yaml", "Test", task_weeks)
    assert sync_tasks(service, tmp_path, targets) == (1, 1, 0)
    assert service.items["3"]["title"].endswith("16 km")
    assert sync_tasks(service, tmp_path, targets) == (0, 0, 0)


def test_tasks_sync_rechecks_after_precondition_failure(tmp_path, task_weeks):
    service = FakeTasksService()
    sync_tasks(service, tmp_path, planned_tasks("plan.yaml", "Test", task_weeks))
    task_weeks[0]["long_ride_km"] = 65
    service.precondition_failures = 1
    assert sync_tasks(service, tmp_path, planned_tasks("plan.yaml", "Test", task_weeks)) == (0, 1, 0)


def test_tasks_sync_reports_repeated_precondition_failures(tmp_path, task_weeks):
    service = FakeTasksService()
    sync_tasks(service, tmp_path, planned_tasks("plan.yaml", "Test", task_weeks))
    task_weeks[0]["long_ride_km"] = 65
    service.precondition_failures = 2
    with pytest.raises(ValueError, match="changed while syncing"):
        sync_tasks(service, tmp_path, planned_tasks("plan.yaml", "Test", task_weeks))
    assert service.patch_count == 0


def test_tasks_sync_does_not_update_without_an_etag(tmp_path, task_weeks):
    service = FakeTasksService()
    sync_tasks(service, tmp_path, planned_tasks("plan.yaml", "Test", task_weeks))
    del service.items["2"]["etag"]
    task_weeks[0]["long_ride_km"] = 65
    with pytest.raises(ValueError, match="cannot safely update"):
        sync_tasks(service, tmp_path, planned_tasks("plan.yaml", "Test", task_weeks))
    assert service.patch_count == 0


def test_tasks_sync_rejects_manual_edit_between_listing_and_update(tmp_path, task_weeks, monkeypatch):
    service = FakeTasksService()
    sync_tasks(service, tmp_path, planned_tasks("plan.yaml", "Test", task_weeks))
    task_weeks[0]["long_ride_km"] = 65
    original_get = service.get

    def edit_before_get(tasklist, task):
        service.items[task]["notes"] += "\nManual edit"
        service.bump_etag(service.items[task])
        return original_get(tasklist, task)

    monkeypatch.setattr(service, "get", edit_before_get)
    with pytest.raises(ValueError, match="edited in Google Tasks"):
        sync_tasks(service, tmp_path, planned_tasks("plan.yaml", "Test", task_weeks))
    assert service.patch_count == 0


def test_tasks_sync_rejects_ambiguous_list(tmp_path, task_weeks):
    service = FakeTasksService()
    service.names.append({"id": "list-2", "title": "Cycle Training"})
    with pytest.raises(ValueError, match="found 2"):
        sync_tasks(service, tmp_path, planned_tasks("plan.yaml", "Test", task_weeks))
    assert not service.items


def test_streamlit_syncs_only_active_plan_targets(tmp_path, monkeypatch, settings, route):
    plans_dir = tmp_path / "plans"
    save_plan(plans_dir, settings["planName"], {"settings": settings, "route": route}, active=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(plans_dir))
    service = FakeTasksService()
    authorize = Mock(return_value=service)
    monkeypatch.setattr("cycle_training_planner.drive.tasks_service", authorize)
    app = AppTest.from_file(str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30).run()
    next(button for button in app.button if button.label == "Sync active plan to Google Tasks").click().run()

    assert not app.exception
    assert any("Google Tasks synced:" in item.value for item in app.success)
    assert authorize.call_count == 1
    assert service.items
    assert any("Commute" in item["title"] for item in service.items.values())


def test_streamlit_refresh_uses_chosen_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(tmp_path / "plans"))
    chosen = io.BytesIO(b'{"installed": {}}')
    service = Mock(return_value=object())
    refresh = Mock(return_value=(None, {"modifiedTime": "2026-01-01"}, True))
    monkeypatch.setattr(st, "file_uploader", lambda *args, **kwargs: chosen)
    monkeypatch.setattr("cycle_training_planner.drive.drive_service", service)
    monkeypatch.setattr("cycle_training_planner.drive.refresh_routes_backup", refresh)
    app = AppTest.from_file(str(Path(__file__).parents[1] / "streamlit_app.py")).run()
    next(button for button in app.button if button.label == "Refresh routes from Google Drive").click().run()
    assert not app.exception
    assert service.call_args.args[0] == chosen.getvalue()
    assert any("Downloaded" in success.value for success in app.success)


def test_streamlit_starts_without_backups(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(tmp_path / "plans"))
    app = AppTest.from_file(str(Path(__file__).parents[1] / "streamlit_app.py"))
    app.run()
    assert not app.exception
    assert any("Choose an event route" in heading.value for heading in app.header)


def test_streamlit_average_button_fills_distance_and_preserves_form_edits(tmp_path, monkeypatch):
    data = tmp_path / "data" / "cycle-training-planner"
    data.mkdir(parents=True)
    with sqlite3.connect(data / "backuped_sessions.db") as db:
        db.execute("CREATE TABLE sessions (starttime INTEGER, distance FLOAT)")
        start = int(datetime.combine(date.today(), time.min).timestamp() * 1000)
        db.execute("INSERT INTO sessions VALUES (?, ?)", (start, 100000))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(tmp_path / "plans"))
    app = AppTest.from_file(str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30).run()
    next(field for field in app.number_input if field.label == "Target week (% of event distance)").set_value(175.0)
    next(button for button in app.button if button.label == "Use average from last 4 weeks").click().run()
    assert not app.exception
    assert next(field for field in app.number_input if field.label == "Current weekly distance (km)").value == 25.0
    assert next(field for field in app.number_input if field.label == "Target week (% of event distance)").value == 175.0
    assert any("25.0 km/week" in message.value for message in app.success)


def test_streamlit_average_button_reports_missing_backup_without_overwriting(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(tmp_path / "plans"))
    app = AppTest.from_file(str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30).run()
    next(field for field in app.number_input if field.label == "Current weekly distance (km)").set_value(42.0)
    next(button for button in app.button if button.label == "Use average from last 4 weeks").click().run()
    assert not app.exception
    assert next(field for field in app.number_input if field.label == "Current weekly distance (km)").value == 42.0
    assert any("Refresh the sessions backup" in message.value for message in app.error)


def test_streamlit_filters_routes_by_name_and_handles_no_matches(tmp_path, monkeypatch):
    data = tmp_path / "data" / "cycle-training-planner"
    data.mkdir(parents=True)
    with sqlite3.connect(data / "backup_routes.db") as db:
        db.execute("CREATE TABLE routes (_id INTEGER, title TEXT, distance FLOAT, elevation INTEGER)")
        db.executemany(
            "INSERT INTO routes VALUES (?, ?, ?, ?)",
            [(1, "Peak Loop", 100, 500), (2, "Peak Climb", 80, 1000), (3, "Coast", 60, 200)],
        )
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(tmp_path / "plans"))
    app = AppTest.from_file(str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30).run()
    search = next(field for field in app.text_input if field.label == "Search routes")
    search.set_value("pEaK").run()
    routes = next(control for control in app.radio if control.label == "Route")
    assert len(routes.options) == 2
    assert all("Peak" in option for option in routes.options)
    routes.set_value(Route("Peak Loop", 100.0, 500.0, "BikeComputer routes backup", "1")).run()
    next(button for button in app.button if button.label == "Generate plan").click().run()
    next(button for button in app.button if button.label == "Set active (not synced)").click().run()
    assert load_default_plan(tmp_path / "plans")["route"]["name"] == "Peak Loop"

    next(field for field in app.text_input if field.label == "Search routes").set_value("no match").run()
    assert not app.exception
    assert not any(control.label == "Route" for control in app.radio)
    assert any("No routes match" in item.value for item in app.info)
    next(button for button in app.button if button.label == "Generate plan").click().run()
    assert any("Choose a route" in error.value for error in app.error)


def test_streamlit_uses_selected_session_for_a_plan(tmp_path, monkeypatch):
    data = tmp_path / "data" / "cycle-training-planner"
    data.mkdir(parents=True)
    with sqlite3.connect(data / "backuped_sessions.db") as db:
        db.execute(
            "CREATE TABLE sessions (_id INTEGER, title TEXT, starttime INTEGER, "
            "distance FLOAT, meters INTEGER, overalltime INTEGER)"
        )
        db.executemany(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)",
            [(1, "Hill ride", 1683982800000, 105500, 1200, 3600000),
             (2, "Flat ride", 1683982801000, 25000, 50, 3600000)],
        )
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(tmp_path / "plans"))
    app = AppTest.from_file(str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30).run()
    next(control for control in app.radio if control.label == "Route source").set_value(
        "Google Drive sessions backup"
    ).run()
    next(field for field in app.text_input if field.label == "Search sessions").set_value("HILL").run()
    next(control for control in app.checkbox if control.label.startswith("Hill ride")).check().run()
    next(button for button in app.button if button.label == "Generate plan").click().run()
    assert not app.exception
    next(button for button in app.button if button.label == "Set active (not synced)").click().run()
    route = load_default_plan(tmp_path / "plans")["route"]
    assert route["distance_km"] == 105.5
    assert route["ascent_m"] == 1200
    assert route["source"] == "BikeComputer sessions backup"
    assert route["source_id"] == "1"


def test_streamlit_combines_sessions_across_search_and_preserves_saved_parts(tmp_path, monkeypatch):
    data = tmp_path / "data" / "cycle-training-planner"
    data.mkdir(parents=True)
    with sqlite3.connect(data / "backuped_sessions.db") as db:
        db.execute(
            "CREATE TABLE sessions (_id INTEGER, title TEXT, starttime INTEGER, "
            "distance FLOAT, meters INTEGER, overalltime INTEGER)"
        )
        db.executemany(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)",
            [(1, "Part one", 1683982800000, 50000, 500, 3600000),
             (2, "Part two", 1683984600000, 25000, None, 3600000)],
        )
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(tmp_path / "plans"))
    app = AppTest.from_file(str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30).run()
    next(control for control in app.radio if control.label == "Route source").set_value(
        "Google Drive sessions backup"
    ).run()
    next(field for field in app.text_input if field.label == "Search sessions").set_value("Part one").run()
    next(control for control in app.checkbox if control.label.startswith("Part one")).check().run()
    next(field for field in app.text_input if field.label == "Search sessions").set_value("Part two").run()
    next(control for control in app.checkbox if control.label.startswith("Part two")).check().run()
    assert any("Possible overlap" in warning.value for warning in app.warning)
    assert any("incomplete" in element.value for element in app.markdown)
    next(button for button in app.button if button.label == "Generate plan").click().run()
    next(button for button in app.button if button.label == "Set active (not synced)").click().run()
    route = load_default_plan(tmp_path / "plans")["route"]
    assert route["distance_km"] == 75
    assert route["ascent_m"] is None
    assert {item["source_id"] for item in route["sessions"]} == {"1", "2"}

    app.run()
    next(button for button in app.button if button.label == "Load for editing").click().run()
    assert any("Possible overlap" in warning.value for warning in app.warning)
    next(button for button in app.button if button.label == "Generate plan").click().run()
    next(button for button in app.button if button.label == "Set active (not synced)").click().run()
    assert load_default_plan(tmp_path / "plans")["route"]["sessions"] == route["sessions"]
    assert not app.exception


def test_streamlit_warns_when_session_overlap_cannot_be_checked(tmp_path, monkeypatch):
    data = tmp_path / "data" / "cycle-training-planner"
    data.mkdir(parents=True)
    with sqlite3.connect(data / "backuped_sessions.db") as db:
        db.execute(
            "CREATE TABLE sessions (_id INTEGER, title TEXT, starttime INTEGER, "
            "distance FLOAT, meters INTEGER, overalltime INTEGER)"
        )
        db.executemany(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)",
            [(1, "First", 1683982800000, 1000, 100, None),
             (2, "Second", 1683982801000, 1000, 100, 1000)],
        )
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(tmp_path / "plans"))
    app = AppTest.from_file(str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30).run()
    next(control for control in app.radio if control.label == "Route source").set_value(
        "Google Drive sessions backup"
    ).run()
    next(control for control in app.checkbox if control.label.startswith("First")).check().run()
    next(control for control in app.checkbox if control.label.startswith("Second")).check().run()
    assert any("Overlap cannot be checked" in warning.value for warning in app.warning)
    assert any("freshness is unknown" in warning.value for warning in app.warning)
    assert not app.exception


def test_streamlit_session_list_paginates_and_filters(tmp_path, monkeypatch):
    data = tmp_path / "data" / "cycle-training-planner"
    data.mkdir(parents=True)
    with sqlite3.connect(data / "backuped_sessions.db") as db:
        db.execute(
            "CREATE TABLE sessions (_id INTEGER, title TEXT, starttime INTEGER, "
            "distance FLOAT, meters INTEGER, overalltime INTEGER)"
        )
        db.executemany(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)",
            [(i, f"Ride {i}", 1683982800000 + i * 1000, 1000, 10, 1000)
             for i in range(101)],
        )
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(tmp_path / "plans"))
    app = AppTest.from_file(str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30).run()
    next(control for control in app.radio if control.label == "Route source").set_value(
        "Google Drive sessions backup"
    ).run()
    assert len([control for control in app.checkbox if control.label.startswith("Ride ")]) == 100
    next(control for control in app.checkbox if control.label.startswith("Ride 100 ")).check().run()
    next(field for field in app.number_input if field.label == "Sessions page (of 2)").set_value(2).run()
    assert len([control for control in app.checkbox if control.label.startswith("Ride ")]) == 1
    next(control for control in app.checkbox if control.label.startswith("Ride 0 ")).check().run()
    assert any("2 session(s) selected" in caption.value for caption in app.caption)
    next(field for field in app.text_input if field.label == "Search sessions").set_value("Ride 0").run()
    assert len([control for control in app.checkbox if control.label.startswith("Ride ")]) == 1
    assert next(control for control in app.checkbox if control.label.startswith("Ride 0 ")).value
    next(button for button in app.button if button.label == "Clear selected sessions").click().run()
    assert not next(control for control in app.checkbox if control.label.startswith("Ride 0 ")).value
    assert any("0 session(s) selected" in caption.value for caption in app.caption)
    assert not app.exception


def test_streamlit_generates_and_saves_default_plan(tmp_path, monkeypatch):
    data = tmp_path / "data" / "cycle-training-planner"
    data.mkdir(parents=True)
    with sqlite3.connect(data / "backup_routes.db") as db:
        db.execute("CREATE TABLE routes (_id INTEGER, title TEXT, distance FLOAT, elevation INTEGER)")
        db.execute("INSERT INTO routes VALUES (1, 'Example route', 100, 500)")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(tmp_path / "plans"))
    app = AppTest.from_file(str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30).run()
    next(button for button in app.button if button.label == "Generate plan").click().run()
    assert not app.exception
    assert not app.error
    assert any("Target ascent: 500 m" in item.value for item in app.markdown)
    assert "long_ride_ascent_m" in app.dataframe[0].value.columns
    displayed = app.dataframe[0].proto.column_order
    assert "long_commute_count" in displayed
    assert not {"standard_commute_count", "standard_commute_km", "long_commute_km"} & set(displayed)
    next(button for button in app.button if button.label == "Set active (not synced)").click().run()
    assert not app.exception
    plan = load_default_plan(tmp_path / "plans")
    assert plan["route"]["distance_km"] == 100
    assert "weeks" not in plan
    app.run()
    next(button for button in app.button if button.label == "Load for editing").click().run()
    next(field for field in app.number_input if field.label == "Current weekly distance (km)").set_value(80.5)
    next(button for button in app.button if button.label == "Generate plan").click().run()
    assert not app.exception
    next(button for button in app.button if button.label == "Save draft").click().run()
    assert not app.exception
    assert load_default_plan(tmp_path / "plans")["settings"]["currentWeeklyDistance"] == 0
    plans = list_plans(tmp_path / "plans")
    assert len(plans) == 2
    draft = next(plan for plan in plans if plan[2] == "draft")
    assert load_plan(tmp_path / "plans", draft[0])[2]["settings"]["currentWeeklyDistance"] == 80.5


def test_streamlit_shows_unavailable_ascent_for_route_without_elevation(tmp_path, monkeypatch):
    data = tmp_path / "data" / "cycle-training-planner"
    data.mkdir(parents=True)
    with sqlite3.connect(data / "backup_routes.db") as db:
        db.execute("CREATE TABLE routes (_id INTEGER, title TEXT, distance FLOAT, elevation INTEGER)")
        db.execute("INSERT INTO routes VALUES (1, 'Example route', 100, NULL)")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(tmp_path / "plans"))
    app = AppTest.from_file(str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30).run()
    next(button for button in app.button if button.label == "Generate plan").click().run()

    assert not app.exception
    assert not app.error
    assert any("Target ascent: not available" in item.value for item in app.markdown)
    assert app.dataframe[0].value["long_ride_ascent_m"].isna().all()
