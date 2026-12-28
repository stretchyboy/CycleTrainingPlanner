import sqlite3
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from cycle_training_planner.prediction import predict_elapsed_time
from cycle_training_planner.progress import Ride


def ride(source_id, category, days_ago, distance_km, ascent_m, elapsed_hours, today):
    start = datetime.combine(today - timedelta(days=days_ago), time(6)).astimezone()
    return Ride(
        source_id, f"Ride {source_id}", category, start,
        int(elapsed_hours * 3_600_000), distance_km, ascent_m,
    )


def samples(source_id, speed, count=1):
    return [(source_id, "0% to <2%", speed) for _ in range(count)]


def test_prediction_uses_recent_conservative_speed_matched_by_ascent_and_planned_stops():
    today = date(2026, 12, 28)
    rides = [
        ride(1, "Training", 10, 100, 1000, 8, today),
        ride(2, "Training", 11, 100, 100, 4, today),
    ]
    sections = samples(1, 10) + samples(2, 30)

    estimate = predict_elapsed_time(
        {"distance_km": 100, "ascent_m": 1000}, rides, sections,
        today=today, now=datetime.combine(today + timedelta(days=1), time.min).astimezone(),
    )

    assert estimate.moving_speed_kph == 10
    assert estimate.moving_hours == 10
    assert estimate.stop_hours == pytest.approx(80 / 60)
    assert estimate.elapsed_hours == pytest.approx(11 + 20 / 60)
    assert "last 90 days" in estimate.speed_basis
    assert estimate.confidence == "Low"


def test_stale_gradient_speeds_use_the_slower_historical_lower_decile():
    today = date(2026, 12, 28)
    rides = [
        ride(1, "Training", 120, 100, 1000, 5, today),
        ride(2, "Training", 150, 100, 1000, 6, today),
    ]
    sections = samples(1, 12) + samples(2, 20)

    estimate = predict_elapsed_time(
        {"distance_km": 100, "ascent_m": 1000}, rides, sections,
        today=today, now=datetime.combine(today + timedelta(days=1), time.min).astimezone(),
    )

    assert estimate.moving_speed_kph == pytest.approx(12.8)
    assert "historical gradient-section" in estimate.speed_basis
    assert any("last 90 days" in note for note in estimate.notes)
    assert estimate.confidence == "Low"


def test_event_stop_history_can_increase_planned_break_allowance():
    today = date(2026, 12, 28)
    rides = [ride(1, "Training", 5, 100, 1000, 6, today)]
    sections = samples(1, 20)
    for source_id, days_ago in zip((2, 3, 4), (200, 201, 202)):
        rides.append(ride(source_id, "Event", days_ago, 100, 1000, 10, today))
        sections.extend(samples(source_id, 20, count=250))

    estimate = predict_elapsed_time(
        {"distance_km": 200, "ascent_m": 2000}, rides, sections,
        today=today, now=datetime.combine(today + timedelta(days=1), time.min).astimezone(),
    )

    assert estimate.moving_hours == 10
    assert estimate.stop_hours == 10
    assert estimate.elapsed_hours == 20
    assert estimate.event_stop_ride_count == 3
    assert "Event-record" in estimate.stop_basis


def test_missing_gradient_sections_use_pessimistic_elapsed_speed_and_breaks():
    today = date(2026, 12, 28)
    rides = [
        ride(1, "Training", 10, 100, 1000, 5, today),
        ride(2, "Training", 11, 100, 1000, 6, today),
    ]

    estimate = predict_elapsed_time(
        {"distance_km": 200, "ascent_m": 2000}, rides, [],
        today=today, now=datetime.combine(today + timedelta(days=1), time.min).astimezone(),
    )

    assert estimate.moving_speed_kph == pytest.approx(17)
    assert estimate.stop_hours >= 1.5
    assert "elapsed speed" in estimate.speed_basis
    assert any("GPS gradient sections" in note for note in estimate.notes)
    assert estimate.confidence == "Low"


def test_prediction_excludes_target_recording_and_overlapping_rides():
    today = date(2026, 12, 28)
    rides = [
        ride(1, "Event", 10, 100, 1000, 5, today),
        ride(2, "Training", 10, 100, 1000, 8, today),
    ]
    rides[1] = Ride(
        rides[1].source_id, rides[1].title, rides[1].category, rides[0].start,
        rides[1].elapsed_ms, rides[1].distance_km, rides[1].ascent_m,
    )
    sections = samples(1, 10) + samples(2, 8)

    estimate = predict_elapsed_time(
        {"distance_km": 100, "ascent_m": 1000}, rides, sections,
        today=today, now=datetime.combine(today + timedelta(days=1), time.min).astimezone(),
        excluded_session_ids={1},
    )

    assert estimate is None


def test_prediction_needs_completed_speed_records():
    assert predict_elapsed_time(
        {"distance_km": 100, "ascent_m": None}, [], [],
        today=date(2026, 12, 28),
    ) is None


def test_plan_page_shows_an_elapsed_estimate_when_gradient_tracks_are_unavailable(tmp_path, monkeypatch):
    data = tmp_path / "data" / "cycle-training-planner"
    data.mkdir(parents=True)
    with sqlite3.connect(data / "backup_routes.db") as db:
        db.execute("CREATE TABLE routes (_id INTEGER, title TEXT, distance FLOAT, elevation INTEGER)")
        db.execute("INSERT INTO routes VALUES (1, 'Audax route', 100, 1000)")
    with sqlite3.connect(data / "backuped_sessions.db") as db:
        db.execute("CREATE TABLE tabs (tab_index INTEGER, title TEXT)")
        db.execute("INSERT INTO tabs VALUES (0, 'Training')")
        db.execute(
            "CREATE TABLE sessions (_id INTEGER, title TEXT, cat INTEGER, starttime INTEGER, "
            "overalltime INTEGER, distance FLOAT, meters INTEGER)"
        )
        today = date.today()
        for ride_id, days_ago, elapsed_hours in ((1, 10, 5), (2, 11, 6)):
            start = datetime.combine(today - timedelta(days=days_ago), time(6)).astimezone()
            db.execute(
                "INSERT INTO sessions VALUES (?, ?, 0, ?, ?, 100000, 1000)",
                (ride_id, f"Training ride {ride_id}", int(start.timestamp() * 1000),
                 elapsed_hours * 3_600_000),
            )
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(tmp_path / "plans"))

    app = AppTest.from_file(
        str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30,
    ).run()

    assert not app.exception
    metrics = {item.label: item.value for item in app.metric}
    assert "Estimated elapsed time" in metrics
    assert "Estimated moving time" in metrics
    assert "Break and meal allowance" in metrics
    assert any("GPS gradient data is unavailable" in item.value for item in app.warning)
