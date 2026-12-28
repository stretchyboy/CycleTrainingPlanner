import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from cycle_training_planner.progress import Ride, rides_from_backup
from cycle_training_planner.reporting import Bike, bikes_from_backup, weekly_history


def test_bikes_are_read_from_session_references_and_missing_values_are_visible(tmp_path):
    path = tmp_path / "sessions.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE sessions (_id INTEGER, used_bike INTEGER)")
        db.execute("CREATE TABLE bikes (_id INTEGER, name TEXT, weight FLOAT)")
        db.executemany("INSERT INTO bikes VALUES (?, ?, ?)", [(1, " Road ", 15), (2, "Other", 0)])
        db.executemany("INSERT INTO sessions VALUES (?, ?)", [(10, 1), (11, 2), (12, 9)])
    result = bikes_from_backup(path)
    assert result == {10: Bike(1, "Road", 15), 11: Bike(2, "Other", None), 12: None}

    older = tmp_path / "older.db"
    with sqlite3.connect(older) as db:
        db.execute("CREATE TABLE sessions (_id INTEGER)")
    assert bikes_from_backup(older) is None


def test_optional_session_metrics_are_loaded_only_when_plausible(tmp_path):
    path = tmp_path / "sessions.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE tabs (tab_index INTEGER, title TEXT)")
        db.execute("INSERT INTO tabs VALUES (0, 'Training')")
        db.execute(
            "CREATE TABLE sessions (_id INTEGER, title TEXT, cat INTEGER, starttime INTEGER, "
            "overalltime INTEGER, distance FLOAT, meters INTEGER, topspeed FLOAT, "
            "heartavg FLOAT, heartmax FLOAT)"
        )
        db.executemany("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
            (1, "Valid metrics", 0, 1000, 3600000, 10000, 100, 45.6, 150, 190),
            (2, "Implausible metrics", 0, 2000, 3600000, 10000, 100, 201, 0, 261),
        ])

    rides = {ride.source_id: ride for ride in rides_from_backup(path)}
    assert rides[1].max_speed_kph == 45.6
    assert rides[1].average_heart_rate_bpm == 150
    assert rides[1].max_heart_rate_bpm == 190
    assert rides[2].max_speed_kph is None
    assert rides[2].average_heart_rate_bpm is None
    assert rides[2].max_heart_rate_bpm is None


def test_weekly_history_handles_empty_weeks_missing_values_and_rolling_average():
    first = date(2026, 1, 5)

    def ride(source_id, offset, distance, ascent):
        start = datetime.combine(first + timedelta(days=offset), datetime.min.time()).astimezone()
        return Ride(source_id, str(source_id), "Training", start, 3600000, distance, ascent)

    rides = [ride(1, 0, 10, 100), ride(2, 7, 20, None), ride(3, 21, 30, 200)]
    weeks = weekly_history(rides, first, first + timedelta(days=27))
    assert [week["distance_km"] for week in weeks] == [10, 20, 0, 30]
    assert [week["ascent_m"] for week in weeks] == [100, None, 0, 200]
    assert [week["rolling_km"] for week in weeks] == [None, None, None, 15]
    assert not any(week["partial"] for week in weeks)

    rides.append(ride(4, 8, None, 10))
    weeks = weekly_history(rides, first, first + timedelta(days=27))
    assert weeks[1]["distance_km"] is None
    assert weeks[-1]["rolling_km"] is None
    partial = weekly_history(rides, first + timedelta(days=1), first + timedelta(days=28))
    assert partial[0]["partial"] and partial[-1]["partial"]
    assert all(week["rolling_km"] is None for week in partial)

    with pytest.raises(ValueError, match="first report date"):
        weekly_history(rides, first + timedelta(days=1), first)


def test_dashboard_filters_report_by_category_and_bike(tmp_path, monkeypatch):
    data = tmp_path / "data" / "cycle-training-planner"
    data.mkdir(parents=True)
    with sqlite3.connect(data / "backuped_sessions.db") as db:
        db.execute("CREATE TABLE tabs (tab_index INTEGER, title TEXT)")
        db.executemany("INSERT INTO tabs VALUES (?, ?)", [(0, "Training"), (1, "Commuting")])
        db.execute("CREATE TABLE bikes (_id INTEGER, name TEXT, weight FLOAT)")
        db.executemany("INSERT INTO bikes VALUES (?, ?, ?)", [(1, "Road", 15), (2, "Tourer", 21)])
        db.execute(
            "CREATE TABLE sessions (_id INTEGER, title TEXT, cat INTEGER, starttime INTEGER, "
            "overalltime INTEGER, distance FLOAT, meters INTEGER, topspeed FLOAT, "
            "heartavg FLOAT, heartmax FLOAT, used_bike INTEGER)"
        )
        start = datetime.combine(date.today() - timedelta(days=2), datetime.min.time())
        db.executemany("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
            (1, "Training ride", 0, int(start.timestamp() * 1000), 3600000, 40000, 300, 45.6, 145, 180, 1),
            (2, "Commute", 1, int((start + timedelta(days=1)).timestamp() * 1000), 3600000, 10000, 50, 32, None, None, 2),
        ])
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(tmp_path / "plans"))
    app = AppTest.from_file(str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30).run()
    assert not app.exception
    assert next(item for item in app.metric if item.label == "Recorded rides").value == "2"
    assert next(item for item in app.metric if item.label == "Known distance").value == "50.0 km"

    next(item for item in app.multiselect if item.label == "Ride categories").set_value(["Training"]).run()
    assert next(item for item in app.metric if item.label == "Recorded rides").value == "1"
    table = next(item.value for item in app.dataframe if "Bike weight (kg)" in item.value.columns)
    assert table["Bike"].tolist() == ["Road"]
    assert table["Bike weight (kg)"].tolist() == [15]
    assert table["Max speed (km/h)"].tolist() == [45.6]
    assert table["Average HR (bpm)"].tolist() == [145]
    assert table["Max HR (bpm)"].tolist() == [180]

    next(item for item in app.multiselect if item.label == "Bikes").set_value(["2"]).run()
    assert not app.exception
    assert any("No rides match the selected period" in item.value for item in app.info)
