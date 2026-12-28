import sqlite3
from datetime import date, datetime, timedelta

from cycle_training_planner.progress import Ride
from cycle_training_planner.route_suggestions import (
    StartArea,
    infer_frequent_start_area,
    infer_start_areas,
    next_riding_target,
    route_start_points_from_backup,
    session_start_points_from_backup,
    suggest_routes,
)
from cycle_training_planner.routes import Route


def test_infers_a_confirmable_cluster_from_recent_noncommute_starts(tmp_path):
    today = date(2026, 12, 28)

    def ride(source_id, days_ago, category):
        start = datetime.combine(
            today - timedelta(days=days_ago), datetime.min.time()
        ).astimezone()
        return Ride(source_id, str(source_id), category, start, 3600000, 20, 100)

    rides = [
        ride(1, 3, "Training"),
        ride(2, 8, "Long ride"),
        ride(3, 14, "Event"),
        ride(4, 1, "Commuting"),
        ride(5, 200, "Training"),
    ]
    path = tmp_path / "sessions.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE tracks (_id INTEGER, session_id INTEGER, lat INTEGER, "
            "lon INTEGER, time INTEGER)"
        )
        db.executemany("INSERT INTO tracks VALUES (?, ?, ?, ?, ?)", [
            (1, 1, 51000000, -1000000, 1000),
            (2, 2, 51001000, -1000000, 2000),
            (3, 3, 51001500, -1000000, 3000),
            (4, 4, 51000500, -1000000, 4000),
            (5, 5, 51000000, -1000000, 5000),
        ])

    area = infer_frequent_start_area(path, rides, today)

    assert area is not None
    assert area.ride_count == 3
    assert area.sample_count == 3
    assert area.last_used == today - timedelta(days=3)
    assert session_start_points_from_backup(path) == {
        "1": (51.0, -1.0),
        "2": (51.001, -1.0),
        "3": (51.0015, -1.0),
        "4": (51.0005, -1.0),
        "5": (51.0, -1.0),
    }


def test_infers_separate_noncommute_and_morning_commute_places(tmp_path):
    today = date(2026, 12, 28)
    path = tmp_path / "sessions.db"

    def ride(source_id, days_ago, category, hour=0):
        start = datetime.combine(
            today - timedelta(days=days_ago), datetime.min.time()
        ).replace(hour=hour).astimezone()
        return Ride(source_id, str(source_id), category, start, 3600000, 20, 100)

    rides = [
        ride(1, 3, "Training"),
        ride(2, 8, "Event"),
        ride(3, 14, "Long ride"),
        ride(4, 1, "Commuting", 8),
    ]
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE tracks (_id INTEGER, session_id INTEGER, lat INTEGER, "
            "lon INTEGER, time INTEGER)"
        )
        db.executemany("INSERT INTO tracks VALUES (?, ?, ?, ?, ?)", [
            (1, 1, 51000000, -1000000, 1000),
            (2, 2, 51000500, -1000000, 2000),
            (3, 3, 51001000, -1000000, 3000),
            (4, 4, 51100000, -1000000, 4000),
            (5, 4, 51200000, -1000000, 5000),
        ])

    areas = infer_start_areas(path, rides, today)

    assert [area.label for area in areas] == [
        "Frequent non-commute start",
        "Morning commute start",
        "Morning commute end",
    ]
    assert areas[0].ride_count == 3
    assert areas[1].latitude == 51.1
    assert areas[2].latitude == 51.2


def test_route_start_points_use_the_first_valid_route_point(tmp_path):
    path = tmp_path / "routes.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE route_points (_id INTEGER, route_id INTEGER, lat INTEGER, lon INTEGER)"
        )
        db.executemany("INSERT INTO route_points VALUES (?, ?, ?, ?)", [
            (1, 10, 0, 0),
            (2, 10, 51000000, -1000000),
            (3, 10, 51001000, -1000000),
            (4, 11, 90000001, -1000000),
        ])

    assert route_start_points_from_backup(path) == {"10": (51.0, -1.0)}


def test_route_suggestions_rank_distance_and_ascent_near_confirmed_area():
    home_area = StartArea("Home area", 51.0, -1.0, 3, 4, date(2026, 12, 28))
    routes = [
        Route("Exact match", 24, 200, "BikeComputer routes backup", "1"),
        Route("Close match", 24.5, 200, "BikeComputer routes backup", "2"),
        Route("Unknown climb", 24, None, "BikeComputer routes backup", "3"),
        Route("Too far away", 24, 200, "BikeComputer routes backup", "4"),
        Route("Home loop", 24.5, 200, "BikeComputer routes backup", "5"),
    ]
    starts = {
        "1": (51.001, -1.0),
        "2": (51.002, -1.0),
        "3": (51.003, -1.0),
        "4": (51.1, -1.0),
        "5": (51.004, -1.0),
    }

    suggestions = suggest_routes(routes, starts, home_area, 24, 200, 1)

    assert [item.route.source_id for item in suggestions] == ["5", "1", "2", "3"]
    assert suggestions[1].distance_delta_km == 0
    assert suggestions[1].ascent_delta_m == 0


def test_next_riding_target_skips_past_and_completed_targets():
    today = date(2026, 12, 28)
    weeks = [
        {
            "week": 1, "start": "2026-12-14", "end": "2026-12-20",
            "long_ride_km": 30, "long_ride_ascent_m": 300,
            "second_ride_km": 20, "second_ride_ascent_m": 200,
        },
        {
            "week": 2, "start": "2026-12-21", "end": "2026-12-27",
            "long_ride_km": 32, "long_ride_ascent_m": 320,
            "second_ride_km": 22, "second_ride_ascent_m": 220,
        },
        {
            "week": 3, "start": "2026-12-28", "end": "2027-01-03",
            "long_ride_km": 34, "long_ride_ascent_m": 340,
            "second_ride_km": 24, "second_ride_ascent_m": 240,
        },
    ]

    target = next_riding_target(weeks, today)
    assert (target["week"], target["kind"], target["distance_km"]) == (3, "long", 34)

    target = next_riding_target(weeks, today, [("2026-12-28", "long")])
    assert (target["kind"], target["distance_km"]) == ("second", 24)

    target = next_riding_target(
        weeks, today, [("2026-12-28", "long"), ("2026-12-28", "second")]
    )
    assert target is None
