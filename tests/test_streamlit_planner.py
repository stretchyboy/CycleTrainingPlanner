import hashlib
import io
import json
import sqlite3
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import streamlit as st
import yaml
from googleapiclient.errors import HttpError
from httplib2 import Response
from streamlit.testing.v1 import AppTest

from cycle_training_planner import Plan
from cycle_training_planner.calendar_sync import (
    calendar_start_date, last_calendar_id, sync_ride_events,
)
from cycle_training_planner.drive import drive_service, refresh_routes_backup, refresh_sessions_backup, tasks_service
from cycle_training_planner.plan_builder import build_plan
from cycle_training_planner.progress import Ride, completed_target_keys, rides_from_backup, week_progress
from cycle_training_planner.route_suggestions import next_riding_target
from cycle_training_planner.routes import (
    Route, Session, combine_sessions, overlapping_sessions, route_from_gpx,
    routes_from_backup, sessions_from_backup,
)
from cycle_training_planner.sessions import recent_weekly_distance
from cycle_training_planner.storage import (
    default_plan_id, list_plans, load_default_plan, load_plan, save_plan,
)
from cycle_training_planner.tasks import (
    complete_tasks, inspect_task_duplicates, planned_tasks,
    repair_task_duplicates, sync_tasks,
)


@pytest.fixture
def settings():
    plan = Plan()
    keys = (
        "currentWeeklyDistance", "currentLRDistance", "targetWeekPercentage",
        "targetRidePercentage", "ascentPercentage", "secondRidePercentageOfL", "minSecondRide",
        "restCycleWeeks", "restPercentage", "restWeeks", "taperWeeks",
        "plateauWeeks", "week1Step", "stepAfterRest", "commutesPerWeek",
        "commutesPerRestWeek", "currentStandardCommute", "longCommute",
        "maxLongCommutes", "nonCommuteWeeks",
    )
    result = {key: getattr(plan, key) for key in keys}
    result.update(
        planName="Test event", start_date="2026-12-21", event_date="2027-01-17",
        restCycleWeeks=100, taperWeeks=1, plateauWeeks=0, maxLongCommutes=0,
        lunchStopMinutes=30, preEventDistance=1000, slowdownPercent=1.5,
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
    assert all(
        week["long_ride_ascent_m"]
        == int(
            week["long_ride_km"]
            * route["ascent_m"]
            / route["distance_km"]
            * settings["ascentPercentage"]
            / 100
        )
        for week in weeks
    )
    assert all(week["weekly_ascent_target_m"] is not None for week in weeks)
    assert all(week["hill_repeat_ascent_m"] >= 0 for week in weeks)

    route["ascent_m"] = None
    weeks = build_plan(settings, route)
    assert all(week["long_ride_ascent_m"] is None for week in weeks)
    assert all(week["weekly_ascent_target_m"] is None for week in weeks)
    assert all(week["hill_repeat_ascent_m"] is None for week in weeks)


def test_riding_before_event_is_capped(settings, route):
    route["distance_km"] = 200.0
    uncapped = build_plan(settings, route)
    weeks = build_plan({**settings, "preEventDistance": 60}, route)

    assert weeks[:-2] == uncapped[:-2]
    assert uncapped[-2]["long_ride_km"] > 60
    for week in weeks[-2:]:
        assert week["distance_km"] <= 60
        assert week["long_ride_km"] == 0
        assert week["distance_km"] == (
            week["commute_km"] + week["second_ride_km"] + week["other_riding_km"]
        )
    assert weeks[-1]["second_ride_km"] == 0


def test_climb_target_percentage_applies_to_each_task_and_sums_week(settings, route):
    settings["preEventDistance"] = 1000
    settings["ascentPercentage"] = 100
    baseline = build_plan(settings, route)
    settings["ascentPercentage"] = 150
    increased = build_plan(settings, route)

    for week in increased:
        expected_long_ride_ascent = int(week["long_ride_km"] * 500 / 100 * 1.5)
        expected_second_ride_ascent = int(week["second_ride_km"] * 500 / 100 * 1.5)
        expected_hill_repeat_ascent = int(week["other_riding_km"] * 500 / 100 * 1.5)
        expected_weekly_ascent = (
            expected_long_ride_ascent + expected_second_ride_ascent + expected_hill_repeat_ascent
        )
        assert week["long_ride_ascent_m"] == expected_long_ride_ascent
        assert week["second_ride_ascent_m"] == expected_second_ride_ascent
        assert week["hill_repeat_ascent_m"] == expected_hill_repeat_ascent
        assert week["weekly_ascent_target_m"] == expected_weekly_ascent
    assert increased[-2]["commute_km"] > 0
    assert increased[-2]["weekly_ascent_target_m"] < int(
        increased[-2]["distance_km"] * 500 / 100 * 1.5
    )
    assert increased[-2]["long_ride_ascent_m"] > baseline[-2]["long_ride_ascent_m"]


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


def test_disconnected_gpx_keeps_summary_but_omits_track():
    from cycle_training_planner.routes import route_and_track_from_gpx

    gpx = b"""<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">
      <trk><trkseg><trkpt lat="53" lon="-1"/><trkpt lat="53.01" lon="-1"/></trkseg>
      <trkseg><trkpt lat="54" lon="-1"/><trkpt lat="54.01" lon="-1"/></trkseg></trk></gpx>"""
    route, track = route_and_track_from_gpx(io.BytesIO(gpx), "disconnected.gpx")
    assert 2.0 < route.distance_km < 2.3
    assert not track


def test_invalid_saved_gpx_track_is_reported(tmp_path, settings, route):
    route["track"] = [
        {"km": 0.0, "lat": 53.0, "lon": -1.0},
        {"km": 50.0, "lat": 91.0, "lon": -1.0},
    ]
    save_plan(tmp_path, settings["planName"], {"settings": settings, "route": route}, active=True)
    with pytest.raises(ValueError, match="invalid route track"):
        load_default_plan(tmp_path)


def test_gpx_upload_track_survives_saving_and_is_exported(tmp_path, monkeypatch):
    from cycle_training_planner.dashboard import _show_route_card
    from types import SimpleNamespace

    gpx = b"""<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">
      <trk><trkseg><trkpt lat="53" lon="-1"><ele>100</ele></trkpt>
      <trkpt lat="53.01" lon="-1"><ele>110</ele></trkpt></trkseg></trk></gpx>"""

    def upload(*args, **kwargs):
        if kwargs.get("key", "").startswith("gpx_"):
            file = io.BytesIO(gpx)
            file.name = "route.gpx"
            return file
        return None

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(tmp_path / "plans"))
    monkeypatch.setattr(st, "file_uploader", upload)
    app = AppTest.from_file(str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30).run()
    next(control for control in app.radio if control.label == "Route source").set_value("Upload route GPX").run()
    next(button for button in app.button if button.label == "Generate plan").click().run()
    next(button for button in app.button if button.label == "Set as active plan").click().run()
    assert not app.exception
    payload = load_default_plan(tmp_path / "plans")
    track = payload["route"]["track"]
    assert track[0] == {"km": 0.0, "lat": 53.0, "lon": -1.0, "ele": 100.0}
    assert track[-1]["ele"] == 110.0
    route = SimpleNamespace(**{key: payload["route"][key] for key in ("name", "distance_km", "ascent_m")})
    prediction = SimpleNamespace(moving_speed_kph=15.0, speed_basis="recent sections")
    with patch("cycle_training_planner.dashboard.st.download_button") as download:
        _show_route_card(tmp_path, "event.yaml", payload, route, prediction)
    export = next(call.args[1] for call in download.call_args_list if call.args[0] == "Download route data (JSON)")
    assert json.loads(export)["routes"][0]["track"] == track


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


def test_legacy_plan_defaults_to_new_climb_percentage(tmp_path, settings, route):
    legacy_settings = settings.copy()
    legacy_settings.pop("ascentPercentage")
    legacy_settings.pop("lunchStopMinutes")
    plan_id = save_plan(
        tmp_path, settings["planName"],
        {"settings": legacy_settings, "route": route},
    )

    loaded_settings = load_plan(tmp_path, plan_id)[2]["settings"]
    assert loaded_settings["ascentPercentage"] == 150
    assert loaded_settings["lunchStopMinutes"] == 30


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
        self.delete_count = 0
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

    def delete(self, tasklist, task):
        request = FakeTaskRequest(None)

        def action():
            current = self.items[task]
            if request.headers.get("If-Match") != current.get("etag"):
                raise HttpError(Response({"status": "412"}), b'{"error": {"message": "Precondition check failed."}}')
            self.delete_count += 1
            current["deleted"] = True
            self.bump_etag(current)
            return {}
        request.action = action
        return request


def duplicate_fake_tasks(service):
    for task_id, task in list(service.items.items()):
        duplicate = dict(task)
        duplicate["id"] = f"copy-{task_id}"
        duplicate["status"] = "needsAction"
        service.bump_etag(duplicate)
        service.items[duplicate["id"]] = duplicate


@pytest.fixture
def task_weeks():
    return [{
        "week": 1, "start": "2027-01-04", "end": "2027-01-10",
        "distance_km": 100, "long_ride_km": 60, "long_ride_ascent_m": 500,
        "second_ride_km": 25, "commute_km": 15, "other_riding_km": 0,
        "standard_commute_count": 1, "standard_commute_km": 7,
        "long_commute_count": 1, "long_commute_km": 8,
    }]


def test_hill_repeat_tasks_show_climb_target_and_context_distance(task_weeks):
    weeks = [
        {
            **task_weeks[0],
            "week": 1,
            "second_ride_ascent_m": 100,
            "weekly_ascent_target_m": 1200,
            "hill_repeat_ascent_m": 600,
            "other_riding_km": 70,
        },
        {
            **task_weeks[0],
            "week": 2,
            "start": "2027-01-11",
            "end": "2027-01-17",
            "weekly_ascent_target_m": 800,
            "hill_repeat_ascent_m": 300,
        },
        {
            **task_weeks[0],
            "week": 3,
            "start": "2027-01-18",
            "end": "2027-01-24",
            "weekly_ascent_target_m": 500,
            "hill_repeat_ascent_m": 0,
            "other_riding_km": 12,
        },
        {
            **task_weeks[0],
            "week": 4,
            "start": "2027-01-25",
            "end": "2027-01-31",
            "weekly_ascent_target_m": 500,
            "hill_repeat_ascent_m": 0,
        },
    ]
    targets = planned_tasks("plan.yaml", "Test", weeks)

    first = targets["plan.yaml|2027-01-04|hill_repeat"]
    assert first["title"] == "Week 1: Hill Repeat"
    assert "Ascent target: 600 m" in first["notes"]
    assert "Unassigned weekly distance: 70 km" in first["notes"]
    assert "context only" in first["notes"]
    assert "Distance target:" not in first["notes"]
    assert "Weekly ascent target (sum of non-commute tasks): 1200 m" in targets[
        "plan.yaml|2027-01-04|weekly"
    ]["notes"]
    assert "Ascent target: 100 m" in targets["plan.yaml|2027-01-04|second"]["notes"]
    assert "plan.yaml|2027-01-11|hill_repeat" in targets
    assert "plan.yaml|2027-01-18|hill_repeat" in targets
    assert "plan.yaml|2027-01-25|hill_repeat" not in targets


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


def test_tasks_sync_reuses_legacy_targets_after_plan_id_changes(tmp_path, task_weeks):
    service = FakeTasksService()
    old_targets = planned_tasks("old-plan.yaml", "Test", task_weeks)
    for key, body in old_targets.items():
        identity = "|".join(key.rsplit("|", 2)[-2:])
        body["notes"] = body["notes"].replace(
            f"CycleTrainingPlanner target: {identity}",
            f"CycleTrainingPlanner target: {key}",
        )
    assert sync_tasks(service, tmp_path, old_targets) == (4, 0, 0)
    service.items["2"]["status"] = "completed"

    task_weeks[0]["long_ride_km"] = 65
    new_targets = planned_tasks("new-plan.yaml", "Test", task_weeks)
    assert sync_tasks(service, tmp_path, new_targets) == (0, 4, 0)
    assert len(service.items) == 4
    assert service.items["2"]["status"] == "completed"
    assert service.items["2"]["title"].endswith("65 km")
    assert sync_tasks(service, tmp_path, new_targets) == (0, 0, 0)


def test_tasks_sync_stops_instead_of_adding_to_existing_duplicates(tmp_path, task_weeks):
    service = FakeTasksService()
    old_targets = planned_tasks("old-plan.yaml", "Test", task_weeks)
    assert sync_tasks(service, tmp_path, old_targets) == (4, 0, 0)
    duplicate = dict(service.items["1"])
    duplicate["id"] = "duplicate"
    service.items["duplicate"] = duplicate

    new_targets = planned_tasks("new-plan.yaml", "Test", task_weeks)
    with pytest.raises(ValueError, match="More than one Google Task matches"):
        sync_tasks(service, tmp_path, new_targets)

    assert service.insert_count == 4
    assert len(service.items) == 5


def test_duplicate_repair_keeps_completed_tasks_and_updates_active_targets(tmp_path, task_weeks):
    service = FakeTasksService()
    old_targets = planned_tasks("old-plan.yaml", "Test", task_weeks)
    for key, body in old_targets.items():
        identity = "|".join(key.rsplit("|", 2)[-2:])
        body["notes"] = body["notes"].replace(
            f"CycleTrainingPlanner target: {identity}",
            f"CycleTrainingPlanner target: {key}",
        )
    assert sync_tasks(service, tmp_path, old_targets) == (4, 0, 0)
    service.items["1"]["status"] = "completed"
    service.items["2"]["status"] = "completed"
    duplicate_fake_tasks(service)

    task_weeks[0]["long_ride_km"] = 65
    active_targets = planned_tasks("active-plan.yaml", "Test", task_weeks)
    groups, snapshots = inspect_task_duplicates(service, tmp_path, active_targets)
    assert len(groups) == 4
    assert groups[0]["recommended_keep_id"] == "1"
    assert groups[1]["recommended_keep_id"] == "2"
    keep_ids = {group["identity"]: group["recommended_keep_id"] for group in groups}

    deleted, created, updated, stale = repair_task_duplicates(
        service, tmp_path, active_targets, keep_ids, snapshots
    )

    assert (deleted, created, updated, stale) == (4, 0, 4, 0)
    assert service.delete_count == 4
    assert service.items["1"]["status"] == "completed"
    assert service.items["2"]["status"] == "completed"
    assert service.items["2"]["title"].endswith("65 km")
    assert sum(not task.get("deleted") for task in service.items.values()) == 4
    state = json.loads((tmp_path / "tasks-sync.json").read_text())
    entries = state["lists"]["list-1"]
    assert [entries[key]["id"] for key in active_targets] == ["1", "2", "3", "4"]


def test_duplicate_repair_refuses_to_delete_multiple_completed_copies(tmp_path, task_weeks):
    service = FakeTasksService()
    targets = planned_tasks("plan.yaml", "Test", task_weeks)
    sync_tasks(service, tmp_path, targets)
    duplicate_fake_tasks(service)
    service.items["1"]["status"] = "completed"
    service.items["copy-1"]["status"] = "completed"
    groups, snapshots = inspect_task_duplicates(service, tmp_path, targets)
    keep_ids = {group["identity"]: group["recommended_keep_id"] or "1" for group in groups}
    before = (tmp_path / "tasks-sync.json").read_text()

    with pytest.raises(ValueError, match="multiple completed tasks"):
        repair_task_duplicates(service, tmp_path, targets, keep_ids, snapshots)

    assert service.delete_count == 0
    assert (tmp_path / "tasks-sync.json").read_text() == before


def test_duplicate_repair_requires_a_fresh_review(tmp_path, task_weeks):
    service = FakeTasksService()
    targets = planned_tasks("plan.yaml", "Test", task_weeks)
    sync_tasks(service, tmp_path, targets)
    duplicate_fake_tasks(service)
    groups, snapshots = inspect_task_duplicates(service, tmp_path, targets)
    keep_ids = {group["identity"]: group["recommended_keep_id"] for group in groups}
    service.items["copy-1"]["status"] = "completed"
    service.bump_etag(service.items["copy-1"])

    with pytest.raises(ValueError, match="changed after review"):
        repair_task_duplicates(service, tmp_path, targets, keep_ids, snapshots)

    assert service.delete_count == 0


def test_duplicate_repair_handles_position_and_etag_changes_after_its_own_deletions(
    tmp_path, task_weeks, monkeypatch
):
    service = FakeTasksService()
    targets = planned_tasks("plan.yaml", "Test", task_weeks)
    sync_tasks(service, tmp_path, targets)
    service.items["1"]["status"] = "completed"
    duplicate_fake_tasks(service)
    groups, snapshots = inspect_task_duplicates(service, tmp_path, targets)
    keep_ids = {group["identity"]: group["recommended_keep_id"] for group in groups}
    original_delete = service.delete

    def delete_and_change_etags(tasklist, task):
        request = original_delete(tasklist, task)
        original_action = request.action

        def action():
            result = original_action()
            for other in service.items.values():
                if not other.get("deleted"):
                    other["position"] = str(service.delete_count)
                    service.bump_etag(other)
            return result

        request.action = action
        return request

    monkeypatch.setattr(service, "delete", delete_and_change_etags)
    assert repair_task_duplicates(service, tmp_path, targets, keep_ids, snapshots) == (4, 0, 0, 0)
    assert service.items["1"]["status"] == "completed"


@pytest.mark.parametrize("change", ["status", "notes", "assignmentInfo", "parent"])
def test_duplicate_repair_stops_on_substantive_changes_after_a_deletion(
    tmp_path, task_weeks, monkeypatch, change
):
    service = FakeTasksService()
    targets = planned_tasks("plan.yaml", "Test", task_weeks)
    sync_tasks(service, tmp_path, targets)
    duplicate_fake_tasks(service)
    groups, snapshots = inspect_task_duplicates(service, tmp_path, targets)
    keep_ids = {group["identity"]: group["recommended_keep_id"] for group in groups}
    original_delete = service.delete

    def delete_and_change_task(tasklist, task):
        request = original_delete(tasklist, task)
        original_action = request.action

        def action():
            result = original_action()
            if service.delete_count == 1:
                next_task = service.items["copy-2"]
                next_task[change] = {
                    "status": "completed", "notes": "edited",
                    "assignmentInfo": {"type": "assigned"}, "parent": "another-task",
                }[change]
                service.bump_etag(next_task)
            return result

        request.action = action
        return request

    monkeypatch.setattr(service, "delete", delete_and_change_task)
    with pytest.raises(ValueError, match="changed after review"):
        repair_task_duplicates(service, tmp_path, targets, keep_ids, snapshots)
    assert service.delete_count == 1
    assert not service.items["copy-2"].get("deleted")


def test_duplicate_repair_checks_position_before_first_deletion(tmp_path, task_weeks, monkeypatch):
    service = FakeTasksService()
    targets = planned_tasks("plan.yaml", "Test", task_weeks)
    sync_tasks(service, tmp_path, targets)
    duplicate_fake_tasks(service)
    groups, snapshots = inspect_task_duplicates(service, tmp_path, targets)
    keep_ids = {group["identity"]: group["recommended_keep_id"] for group in groups}
    original_get = service.get

    def get_with_changed_position(tasklist, task):
        service.items[task]["position"] = "changed"
        service.bump_etag(service.items[task])
        return original_get(tasklist, task)

    monkeypatch.setattr(service, "get", get_with_changed_position)
    with pytest.raises(ValueError, match=r"changed after review \(position, etag\)"):
        repair_task_duplicates(service, tmp_path, targets, keep_ids, snapshots)
    assert service.delete_count == 0


def test_duplicate_repair_can_resume_after_partial_deletion(tmp_path, task_weeks, monkeypatch):
    service = FakeTasksService()
    targets = planned_tasks("plan.yaml", "Test", task_weeks)
    sync_tasks(service, tmp_path, targets)
    service.items["1"]["status"] = "completed"
    duplicate_fake_tasks(service)
    groups, snapshots = inspect_task_duplicates(service, tmp_path, targets)
    keep_ids = {group["identity"]: group["recommended_keep_id"] for group in groups}
    original_delete = service.delete

    def interrupt_after_one(tasklist, task):
        if service.delete_count:
            raise ValueError("Simulated interruption")
        return original_delete(tasklist, task)

    monkeypatch.setattr(service, "delete", interrupt_after_one)
    with pytest.raises(ValueError, match="Simulated interruption"):
        repair_task_duplicates(service, tmp_path, targets, keep_ids, snapshots)
    assert service.delete_count == 1

    monkeypatch.setattr(service, "delete", original_delete)
    groups, snapshots = inspect_task_duplicates(service, tmp_path, targets)
    keep_ids = {group["identity"]: group["recommended_keep_id"] for group in groups}
    assert len(groups) == 3
    assert repair_task_duplicates(service, tmp_path, targets, keep_ids, snapshots) == (3, 0, 0, 0)
    assert service.items["1"]["status"] == "completed"
    assert sync_tasks(service, tmp_path, targets) == (0, 0, 0)


def test_duplicate_repair_checks_version_again_at_delete(tmp_path, task_weeks, monkeypatch):
    service = FakeTasksService()
    targets = planned_tasks("plan.yaml", "Test", task_weeks)
    sync_tasks(service, tmp_path, targets)
    duplicate_fake_tasks(service)
    groups, snapshots = inspect_task_duplicates(service, tmp_path, targets)
    keep_ids = {group["identity"]: group["recommended_keep_id"] for group in groups}
    original_delete = service.delete

    def change_after_get(tasklist, task):
        request = original_delete(tasklist, task)
        original_action = request.action

        def action():
            service.items[task]["status"] = "completed"
            service.bump_etag(service.items[task])
            return original_action()

        request.action = action
        return request

    monkeypatch.setattr(service, "delete", change_after_get)
    with pytest.raises(HttpError):
        repair_task_duplicates(service, tmp_path, targets, keep_ids, snapshots)
    assert service.delete_count == 0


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
    assert "Unassigned weekly distance: 70 km" in holiday_task["notes"]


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
    assert len(app.dataframe) == 1
    assert any(element.value == "Active plan" for element in app.header)
    assert any("You are editing the active plan" in item.value for item in app.info)
    next(button for button in app.button if button.label == "Sync active plan to Google Tasks").click().run()

    assert not app.exception
    assert any("Google Tasks synced:" in item.value for item in app.success)
    assert authorize.call_count == 1
    assert service.items
    assert any("Commute" in item["title"] for item in service.items.values())


def test_streamlit_hides_task_sync_when_a_draft_is_loaded(tmp_path, monkeypatch, settings, route):
    plans_dir = tmp_path / "plans"
    active_settings = {**settings, "planName": "Active plan"}
    draft_settings = {**settings, "planName": "Draft plan"}
    save_plan(plans_dir, "Active plan", {"settings": active_settings, "route": route}, active=True)
    draft_id = save_plan(
        plans_dir, "Draft plan", {"settings": draft_settings, "route": route}, active=False
    )
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(plans_dir))
    app = AppTest.from_file(str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30).run()

    sync_label = "Sync active plan to Google Tasks"
    assert any(button.label == sync_label for button in app.button)
    next(control for control in app.selectbox if control.label == "Choose a plan").set_value(draft_id).run()
    next(button for button in app.button if button.label == "Load for editing").click().run()

    assert not app.exception
    assert not any(button.label == sync_label for button in app.button)
    assert any("You are editing the saved draft" in item.value for item in app.info)
    next(button for button in app.button if button.label == "New draft").click().run()
    assert not app.exception
    assert not any(button.label == sync_label for button in app.button)
    assert any(element.value == "Active plan (reference)" for element in app.header)


def test_streamlit_duplicate_repair_requires_review_and_confirmation(
    tmp_path, monkeypatch, settings, route
):
    plans_dir = tmp_path / "plans"
    active_id = save_plan(
        plans_dir, settings["planName"], {"settings": settings, "route": route}, active=True
    )
    data_dir = tmp_path / "data" / "cycle-training-planner"
    service = FakeTasksService()
    targets = planned_tasks(
        active_id,
        settings["planName"],
        build_plan(settings, route),
    )
    sync_tasks(service, data_dir, targets)
    target_count = len(targets)
    service.items["1"]["status"] = "completed"
    service.items["2"]["status"] = "completed"
    duplicate_fake_tasks(service)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(plans_dir))
    monkeypatch.setattr("cycle_training_planner.drive.tasks_service", Mock(return_value=service))
    app = AppTest.from_file(str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30).run()

    next(button for button in app.button if button.label == "Scan active plan for duplicates").click().run()
    assert not app.exception
    assert service.delete_count == 0
    assert any("Nothing has been changed yet" in item.value for item in app.warning)

    next(
        checkbox for checkbox in app.checkbox
        if checkbox.label.startswith("I reviewed the list.")
    ).check().run()
    assert service.delete_count == 0
    next(button for button in app.button if button.label == "Repair duplicates and sync active plan").click().run()

    assert not app.exception
    assert service.delete_count == target_count
    assert any("Duplicate repair complete" in item.value for item in app.success)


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
    next(button for button in app.button if button.label == "Set as active plan").click().run()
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
    next(button for button in app.button if button.label == "Set as active plan").click().run()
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
    next(button for button in app.button if button.label == "Set as active plan").click().run()
    route = load_default_plan(tmp_path / "plans")["route"]
    assert route["distance_km"] == 75
    assert route["ascent_m"] is None
    assert {item["source_id"] for item in route["sessions"]} == {"1", "2"}

    app.run()
    next(button for button in app.button if button.label == "Load for editing").click().run()
    assert any("Possible overlap" in warning.value for warning in app.warning)
    next(button for button in app.button if button.label == "Generate plan").click().run()
    next(button for button in app.button if button.label == "Save changes to active plan").click().run()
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
    climb_input = next(
        field for field in app.number_input
        if field.label == "Climb target (% of each task's route-based ascent)"
    )
    assert climb_input.value == 150
    lunch_input = next(
        field for field in app.number_input
        if field.label == "Lunch stop length (minutes)"
    )
    assert lunch_input.value == 30
    lunch_input.set_value(60)
    next(button for button in app.button if button.label == "Generate plan").click().run()
    assert not app.exception
    assert not app.error
    assert any("Target ascent: 500 m" in item.value for item in app.markdown)
    assert {
        "long_ride_ascent_m", "second_ride_ascent_m",
        "weekly_ascent_target_m", "hill_repeat_ascent_m",
    }.issubset(app.dataframe[0].value.columns)
    assert app.dataframe[0].proto.alt == (
        "Weekly training plan with distances, commutes, and per-ride ascent targets."
    )
    displayed = app.dataframe[0].proto.column_order
    assert "long_commute_count" in displayed
    assert not {"standard_commute_count", "standard_commute_km", "long_commute_km"} & set(displayed)
    next(button for button in app.button if button.label == "Set as active plan").click().run()
    assert not app.exception
    plan = load_default_plan(tmp_path / "plans")
    assert plan["route"]["distance_km"] == 100
    assert plan["settings"]["lunchStopMinutes"] == 60
    assert "weeks" not in plan
    app.run()
    next(button for button in app.button if button.label == "Load for editing").click().run()
    next(field for field in app.number_input if field.label == "Current weekly distance (km)").set_value(80.5)
    next(
        field for field in app.number_input
        if field.label == "Climb target (% of each task's route-based ascent)"
    ).set_value(175)
    next(button for button in app.button if button.label == "Generate plan").click().run()
    assert not app.exception
    next(button for button in app.button if button.label == "Save as draft copy").click().run()
    assert not app.exception
    assert load_default_plan(tmp_path / "plans")["settings"]["currentWeeklyDistance"] == 0
    plans = list_plans(tmp_path / "plans")
    assert len(plans) == 2
    draft = next(plan for plan in plans if plan[2] == "draft")
    draft_settings = load_plan(tmp_path / "plans", draft[0])[2]["settings"]
    assert draft_settings["currentWeeklyDistance"] == 80.5
    assert draft_settings["ascentPercentage"] == 175
    assert draft_settings["lunchStopMinutes"] == 60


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
    assert app.dataframe[0].value["second_ride_ascent_m"].isna().all()
    assert app.dataframe[0].value["weekly_ascent_target_m"].isna().all()
    assert app.dataframe[0].value["hill_repeat_ascent_m"].isna().all()


def test_daily_progress_uses_tab_index_week_and_categories(tmp_path, task_weeks):
    path = tmp_path / "sessions.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE tabs (_id INTEGER, tab_index INTEGER, title TEXT)")
        db.executemany("INSERT INTO tabs VALUES (?, ?, ?)", [
            (10, 0, "Commuting "), (11, 1, "Training "), (12, 2, "Long ride"),
            (13, 3, "Event"), (14, 4, "Travel"),
        ])
        db.execute(
            "CREATE TABLE sessions (_id INTEGER, title TEXT, cat INTEGER, starttime INTEGER, "
            "overalltime INTEGER, distance FLOAT, meters INTEGER)"
        )
        def timestamp(hour):
            return int(datetime(2027, 1, 4, hour).timestamp() * 1000)

        db.executemany("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?)", [
            (1, "Normal", 0, timestamp(1), 3600000, 6400, 0),
            (2, "Long commute", 0, timestamp(3), 3600000, 8600, 20),
            (3, "Event", 3, timestamp(5), 3600000, 60000, None),
            (4, "Training", 1, timestamp(7), 3600000, 25000, 50),
            (5, "Other", 4, timestamp(9), 3600000, 1000, 0),
        ])
    rides = rides_from_backup(path)
    assert next(ride for ride in rides if ride.source_id == 3).category == "Event"
    result = week_progress(task_weeks, rides, date(2027, 1, 10))[0]
    assert result["total_km"] == pytest.approx(101)
    assert (result["normal_commutes"], result["long_commutes"]) == (1, 1)
    assert result["met"] == {"weekly", "long", "second", "commute"}
    assert completed_target_keys("plan.yaml", [result]) == {
        f"plan.yaml|2027-01-04|{kind}" for kind in ("weekly", "long", "second", "commute")
    }


def test_daily_progress_threshold_and_ambiguous_rides_block_completion(task_weeks):
    start = datetime(2027, 1, 4, 9).astimezone()
    rides = [
        Ride(1, "At threshold", "Commuting", start, 3600000, 6.4, None),
        Ride(2, "Above threshold", "Commuting", start + timedelta(hours=2), 3600000, 6.401, None),
        Ride(3, "Long", "Long ride", start + timedelta(hours=4), 3600000, 60, None),
    ]
    result = week_progress(task_weeks, rides, date(2027, 1, 10))[0]
    assert (result["normal_commutes"], result["long_commutes"]) == (1, 1)
    assert result["met"] == {"long"}
    rides.append(Ride(4, "Overlap", "Training", start + timedelta(hours=4, minutes=30), 3600000, 25, None))
    result = week_progress(task_weeks, rides, date(2027, 1, 10))[0]
    assert result["overlaps"]
    assert result["met"] == set()

    task_weeks[0]["long_commute_km"] = 0.7
    exact = Ride(5, "Exact", "Commuting", start, 3600000, 0.56, None)
    result = week_progress(task_weeks, [exact], date(2027, 1, 10))[0]
    assert (result["normal_commutes"], result["long_commutes"]) == (1, 0)


def test_hill_repeat_completes_when_recorded_weekly_ascent_meets_target(task_weeks):
    task_weeks[0].update(weekly_ascent_target_m=1000, hill_repeat_ascent_m=500)
    commute = Ride(
        2, "Commute", "Commuting",
        datetime(2027, 1, 6, 8).astimezone(), 3_600_000, 10, 1000,
    )
    training_below_target = Ride(
        3, "Hill repeats", "Training",
        datetime(2027, 1, 6, 10).astimezone(), 3_600_000, 30, 999,
    )
    commute_progress = week_progress(
        task_weeks, [commute, training_below_target], date(2027, 1, 10)
    )
    assert commute_progress[0]["total_ascent_m"] == 999
    assert "hill_repeat" not in commute_progress[0]["met"]

    ride = Ride(
        1, "Hill repeats", "Training",
        datetime(2027, 1, 6, 18).astimezone(), 3_600_000, 30, 1000,
    )

    progress = week_progress(task_weeks, [ride], date(2027, 1, 10))
    assert progress[0]["total_ascent_m"] == 1000
    assert "hill_repeat" in progress[0]["met"]
    assert "plan.yaml|2027-01-04|hill_repeat" in completed_target_keys("plan.yaml", progress)

    below_target = Ride(
        2, "Hill repeats", "Training",
        datetime(2027, 1, 6, 18).astimezone(), 3_600_000, 30, 999,
    )
    assert "hill_repeat" not in week_progress(
        task_weeks, [below_target], date(2027, 1, 10)
    )[0]["met"]


def test_complete_tasks_is_repeatable_and_respects_edits(tmp_path, task_weeks):
    service = FakeTasksService()
    targets = planned_tasks("plan.yaml", "Test", task_weeks)
    sync_tasks(service, tmp_path, targets)
    key = "plan.yaml|2027-01-04|long"
    service.precondition_failures = 1
    assert complete_tasks(service, tmp_path, targets, {key}) == 1
    assert service.items["2"]["status"] == "completed"
    assert complete_tasks(service, tmp_path, targets, {key}) == 0
    service.items["3"]["notes"] += "\nManual edit"
    with pytest.raises(ValueError, match="edited in Google Tasks"):
        complete_tasks(service, tmp_path, targets, {"plan.yaml|2027-01-04|second"})
    assert service.items["3"]["status"] == "needsAction"


def test_long_and_second_targets_require_one_sufficient_ride(task_weeks):
    start = datetime(2027, 1, 4, 9).astimezone()
    rides = [
        Ride(1, "Event", "Event", start, 3600000, 30, None),
        Ride(2, "Long", "Long ride", start + timedelta(hours=2), 3600000, 30, None),
        Ride(3, "Training 1", "Training", start + timedelta(hours=4), 3600000, 15, None),
        Ride(4, "Training 2", "Training", start + timedelta(hours=6), 3600000, 15, None),
    ]
    result = week_progress(task_weeks, rides, date(2027, 1, 10))[0]
    assert result["total_km"] == 90
    assert "long" not in result["met"]
    assert "second" not in result["met"]


class FakeCalendarService:
    def __init__(self):
        self.items = {}
        self.insert_count = 0

    def events(self):
        return self

    def get(self, calendarId, eventId):
        def action():
            if eventId not in self.items:
                raise HttpError(Response({"status": "404"}), b'{"error": {"message": "Not found"}}')
            return self.items[eventId].copy()
        return FakeTaskRequest(action)

    def insert(self, calendarId, body):
        def action():
            self.insert_count += 1
            self.items[body["id"]] = dict(body)
            return body
        return FakeTaskRequest(action)


def test_calendar_creates_once_without_modifying_events(tmp_path, task_weeks):
    start = datetime(2027, 1, 4, 9).astimezone()
    ride = Ride(1, "Event", "Event", start, 3600000, 60, 200)
    progress = week_progress(task_weeks, [ride], date(2027, 1, 10))
    service = FakeCalendarService()
    assert sync_ride_events(service, tmp_path, "primary", [ride], progress, date(2027, 1, 4), date(2027, 1, 10)) == (1, 0)
    event = service.items["ctpride1"]
    assert "Long ride: 60 of 60 km" in event["description"]
    event["summary"] = "Manual edit"
    assert sync_ride_events(service, tmp_path, "primary", [ride], progress, date(2027, 1, 4), date(2027, 1, 10)) == (0, 1)
    assert event["summary"] == "Manual edit"
    assert service.insert_count == 1
    (tmp_path / "calendar-sync.json").unlink()
    assert sync_ride_events(service, tmp_path, "primary", [ride], progress, date(2027, 1, 4), date(2027, 1, 10)) == (0, 1)
    del service.items["ctpride1"]
    with pytest.raises(ValueError, match="missing"):
        sync_ride_events(service, tmp_path, "primary", [ride], progress, date(2027, 1, 4), date(2027, 1, 10))


def test_calendar_cutoff_and_overlap_prevent_duplicate_imports(tmp_path):
    start = datetime(2027, 1, 4, 9).astimezone()
    old = Ride(1, "Old", "Training", start, 3600000, 20, None)
    new = Ride(2, "New", "Training", start + timedelta(days=1), 3600000, 20, None)
    service = FakeCalendarService()
    assert sync_ride_events(service, tmp_path, "primary", [old, new], [], date(2027, 1, 5), date(2027, 1, 10)) == (1, 0)
    assert "ctpride1" not in service.items
    assert calendar_start_date(tmp_path, "primary") == date(2027, 1, 5)
    assert last_calendar_id(tmp_path) == "primary"
    overlap = Ride(3, "Overlap", "Training", new.start + timedelta(minutes=30), 3600000, 10, None)
    with pytest.raises(ValueError, match="overlap"):
        sync_ride_events(service, tmp_path, "primary", [new, overlap], [], date(2027, 1, 5), date(2027, 1, 10))
    assert service.insert_count == 1


def test_last_calendar_id_is_saved_for_the_next_session(tmp_path):
    calendar_id = "cycle-training@example.com"
    assert last_calendar_id(tmp_path) == "primary"

    assert sync_ride_events(
        FakeCalendarService(), tmp_path, calendar_id, [], [], date.today(),
    ) == (0, 0)

    assert last_calendar_id(tmp_path) == calendar_id


def test_last_calendar_id_migrates_from_existing_calendar_mappings(tmp_path):
    calendar_id = "cycle-training@example.com"
    (tmp_path / "calendar-sync.json").write_text(json.dumps({
        "version": 1,
        "calendars": {calendar_id: {}},
        "first_dates": {calendar_id: "2027-01-05"},
    }))

    assert last_calendar_id(tmp_path) == calendar_id


def test_calendar_does_not_create_future_or_unfinished_events(tmp_path):
    start = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    ride = Ride(1, "Not finished", "Training", start, 172800000, 20, None)
    service = FakeCalendarService()
    with pytest.raises(ValueError, match="has not ended"):
        sync_ride_events(service, tmp_path, "primary", [ride], [], date.today())
    assert service.insert_count == 0


def test_daily_dashboard_syncs_ride_and_met_targets(tmp_path, monkeypatch, settings, route):
    data = tmp_path / "data" / "cycle-training-planner"
    data.mkdir(parents=True)
    with sqlite3.connect(data / "backuped_sessions.db") as db:
        db.execute("CREATE TABLE tabs (_id INTEGER, tab_index INTEGER, title TEXT)")
        db.execute("INSERT INTO tabs VALUES (5, 3, 'Event')")
        db.execute(
            "CREATE TABLE sessions (_id INTEGER, title TEXT, cat INTEGER, starttime INTEGER, "
            "overalltime INTEGER, distance FLOAT, meters INTEGER)"
        )
        start = int(datetime.combine(date.today(), time.min).timestamp() * 1000)
        db.execute("INSERT INTO sessions VALUES (1, 'Event ride', 3, ?, 1000, 100000, 500)", (start,))
    (data / "sessions-backup.json").write_text('{"modifiedTime": "2027-01-01T00:00:00Z"}')
    settings.update(
        start_date=date.today().isoformat(),
        event_date=(date.today() + timedelta(weeks=8)).isoformat(),
        currentWeeklyDistance=1, currentLRDistance=1, commutesPerWeek=0,
        commutesPerRestWeek=0, maxLongCommutes=0, taperWeeks=1,
    )
    plans_dir = tmp_path / "plans"
    save_plan(plans_dir, settings["planName"], {"settings": settings, "route": route}, active=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(plans_dir))
    tasks = FakeTasksService()
    calendar = FakeCalendarService()
    chosen = io.BytesIO(b'{"installed": {"client_id": "shared"}}')
    monkeypatch.setattr(
        st, "file_uploader",
        lambda *args, **kwargs: chosen if kwargs.get("key") == "google_credentials_file" else None,
    )
    authorize_tasks = Mock(return_value=tasks)
    authorize_calendar = Mock(return_value=calendar)
    authorize_drive = Mock(return_value=object())
    refresh = Mock(return_value=(None, {"modifiedTime": "2027-01-01T00:00:00Z"}, True))
    monkeypatch.setattr("cycle_training_planner.dashboard.tasks_service", authorize_tasks)
    monkeypatch.setattr("cycle_training_planner.dashboard.calendar_service", authorize_calendar)
    monkeypatch.setattr("cycle_training_planner.dashboard.drive_service", authorize_drive)
    monkeypatch.setattr("cycle_training_planner.dashboard.refresh_sessions_backup", refresh)
    monkeypatch.setattr("cycle_training_planner.drive.tasks_service", authorize_tasks)
    monkeypatch.setattr("cycle_training_planner.drive.drive_service", authorize_drive)
    monkeypatch.setattr("cycle_training_planner.drive.refresh_routes_backup", refresh)
    app = AppTest.from_file(
        str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30,
    ).run()
    assert not app.exception
    assert any("Recent rides" in item.value for item in app.header)
    assert any("100.0" in item.value for item in app.subheader)
    next(item for item in app.multiselect if item.label == "Ride categories").set_value([]).run()
    assert any("No rides match the selected period" in item.value for item in app.info)
    next(button for button in app.button if button.label == "Sync targets and complete met tasks").click().run()
    assert any(item["status"] == "completed" for item in tasks.items.values())
    assert any("completed" in item.value for item in app.success)
    calendar_id = "cycle-training@example.com"
    next(control for control in app.text_input if control.label == "Calendar ID").set_value(calendar_id).run()
    next(button for button in app.button if button.label == "Sync new rides to Google Calendar").click().run()
    assert not app.exception
    assert calendar.insert_count == 1
    assert last_calendar_id(data) == calendar_id
    assert "Week 1 total" in calendar.items["ctpride1"]["description"]
    next(button for button in app.button if button.label == "Refresh sessions").click().run()
    next(control for control in app.radio if control.label == "Route source").set_value(
        "Google Drive routes backup"
    ).run()
    next(button for button in app.button if button.label == "Refresh routes from Google Drive").click().run()
    next(button for button in app.button if button.label == "Sync active plan to Google Tasks").click().run()
    assert not app.exception
    for service in (authorize_drive, authorize_tasks, authorize_calendar):
        assert service.call_args_list
        assert all(call.args[0] == chosen.getvalue() for call in service.call_args_list)


def test_daily_dashboard_suggests_a_confirmed_nearby_route(tmp_path, monkeypatch, settings, route):
    data = tmp_path / "data" / "cycle-training-planner"
    data.mkdir(parents=True)
    today = date.today()
    settings.update(
        start_date=today.isoformat(),
        event_date=(today + timedelta(weeks=8)).isoformat(),
        currentWeeklyDistance=30,
        currentLRDistance=10,
        commutesPerWeek=0,
        commutesPerRestWeek=0,
        maxLongCommutes=0,
        taperWeeks=1,
    )
    target = next_riding_target(build_plan(settings, route), today)
    assert target is not None

    with sqlite3.connect(data / "backuped_sessions.db") as db:
        db.execute("CREATE TABLE tabs (_id INTEGER, tab_index INTEGER, title TEXT)")
        db.execute("INSERT INTO tabs VALUES (1, 1, 'Training')")
        db.execute("INSERT INTO tabs VALUES (2, 2, 'Commuting')")
        db.execute(
            "CREATE TABLE sessions (_id INTEGER, title TEXT, cat INTEGER, starttime INTEGER, "
            "overalltime INTEGER, distance FLOAT, meters INTEGER)"
        )
        db.execute(
            "CREATE TABLE tracks (_id INTEGER, session_id INTEGER, lat INTEGER, lon INTEGER, time INTEGER)"
        )
        for source_id, days_ago in enumerate((1, 3, 5), start=1):
            start = int(
                datetime.combine(today - timedelta(days=days_ago), time.min).timestamp() * 1000
            )
            db.execute(
                "INSERT INTO sessions VALUES (?, ?, 1, ?, 3600000, 10000, 50)",
                (source_id, f"Recent ride {source_id}", start),
            )
            db.execute(
                "INSERT INTO tracks VALUES (?, ?, 51000000, -1000000, 1000)",
                (source_id, source_id),
            )
        commute_start = int(
            datetime.combine(today - timedelta(days=2), time(hour=8)).timestamp() * 1000
        )
        db.execute(
            "INSERT INTO sessions VALUES (4, 'Morning commute', 2, ?, 3600000, 7000, 50)",
            (commute_start,),
        )
        db.execute("INSERT INTO tracks VALUES (4, 4, 51010000, -1000000, 1000)")
        db.execute("INSERT INTO tracks VALUES (5, 4, 51020000, -1000000, 2000)")

    with sqlite3.connect(data / "backup_routes.db") as db:
        db.execute("CREATE TABLE routes (_id INTEGER, title TEXT, distance FLOAT, elevation INTEGER)")
        db.execute(
            "CREATE TABLE route_points (_id INTEGER, route_id INTEGER, lat INTEGER, lon INTEGER)"
        )
        db.execute(
            "INSERT INTO routes VALUES (1, 'Matching route', ?, ?)",
            (target["distance_km"], target["ascent_m"] or 400),
        )
        db.execute("INSERT INTO route_points VALUES (1, 1, 51001000, -1000000)")

    plans_dir = tmp_path / "plans"
    save_plan(plans_dir, settings["planName"], {"settings": settings, "route": route}, active=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(plans_dir))
    app = AppTest.from_file(
        str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30,
    )
    app.session_state["planner_tabs"] = "Suggest a ride"
    app.run()
    assert not app.exception

    next(button for button in app.button if button.label == "Suggest a route for the next target").click().run()
    assert not app.exception
    assert any("Frequent non-commute start" in item.value for item in app.info)
    assert app.get("deck_gl_json_chart")
    start_selector = next(control for control in app.selectbox if control.label == "Choose a start area")
    assert len(start_selector.options) == 3
    start_selector.select(1).run()
    assert not app.exception
    next(control for control in app.selectbox if control.label == "Choose a start area").select(0).run()
    assert not app.exception
    next(button for button in app.button if button.label == "Use this mapped area as my start").click().run()
    assert not app.exception
    next(
        button for button in app.form_submit_button
        if button.label == "Find nearby saved routes"
    ).click().run()

    assert not app.exception
    table = next(frame.value for frame in app.dataframe if "Route" in frame.value.columns)
    assert table.iloc[0]["Route"] == "Matching route"
    assert table.iloc[0]["Estimated elapsed time"] != "Unavailable"
    assert table.iloc[0]["Break basis"] != "Unavailable"
    assert any("Recorded sessions you can use as BikeComputer guides" in item.value for item in app.subheader)
    guide_table = next(
        frame.value
        for frame in app.dataframe
        if "BikeComputer session guide" in frame.value.columns
    )
    assert (guide_table["Estimated elapsed time"] != "Unavailable").all()
    assert (guide_table["Break basis"] != "Unavailable").all()
    next(button for button in app.button if button.label == "Plan this route: Matching route").click().run()
    assert not app.exception
    assert app.session_state["planner_tabs"] == "Plan Ride"
    assert app.session_state["plan_ride_selected_route"] == "1"
    assert any("Matching route ·" in item.value for item in app.caption)
