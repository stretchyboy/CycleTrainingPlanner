import sqlite3
from datetime import date, datetime, time, timedelta
from math import log
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from cycle_training_planner import Plan
from cycle_training_planner.prediction import predict_elapsed_time
from cycle_training_planner.progress import Ride
from cycle_training_planner.storage import load_default_plan, save_plan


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
    assert estimate.stop_hours == pytest.approx(70 / 60)
    assert estimate.elapsed_hours == pytest.approx(11 + 10 / 60)
    assert "8 discrete 5-minute short break(s)" in estimate.stop_basis
    assert "30-minute lunch stop around 80 km" in estimate.stop_basis
    assert "last 90 days" in estimate.speed_basis
    assert estimate.confidence == "Low"


def test_long_rides_slow_down_after_100_km_up_to_a_limit():
    today = date(2026, 12, 28)
    rides = [ride(1, "Training", 5, 100, 1000, 6, today)]

    def moving_hours(distance, **options):
        return predict_elapsed_time(
            {"distance_km": distance, "ascent_m": distance * 10}, rides, samples(1, 20),
            today=today,
            now=datetime.combine(today + timedelta(days=1), time.min).astimezone(),
            **options,
        ).moving_hours

    assert moving_hours(100) == 5
    assert moving_hours(200, slowdown_percent=0) == 10
    # Speed falls steadily to 85% at 200 km.
    assert moving_hours(200) == pytest.approx(5 - log(0.85) / 0.0015 / 20)
    # Beyond the 20% limit each extra 100 km takes a constant time.
    assert moving_hours(500) - moving_hours(400) == pytest.approx(100 / 16)


def test_lunch_stop_duration_is_configurable_and_later_meal_stays_30_minutes():
    today = date(2026, 12, 28)
    rides = [ride(1, "Training", 5, 100, 1000, 6, today)]

    estimate = predict_elapsed_time(
        {"distance_km": 200, "ascent_m": 2000}, rides, samples(1, 20),
        today=today,
        now=datetime.combine(today + timedelta(days=1), time.min).astimezone(),
        lunch_stop_minutes=60,
        slowdown_percent=0,
    )

    assert estimate.stop_hours == pytest.approx((60 + 30 + 30) / 60)
    assert "60-minute lunch stop around 80 km" in estimate.stop_basis
    assert "30-minute meal stop around 160 km" in estimate.stop_basis


def test_close_distance_and_ascent_ride_takes_priority_over_steeper_short_rides():
    today = date(2026, 12, 28)
    rides = [
        ride(1, "Long ride", 1, 25.5, 313, 89 / 60, today),
        ride(2, "Commuting", 2, 8, 156, 1, today),
        ride(3, "Commuting", 3, 7.4, 106, 0.85, today),
        ride(4, "Commuting", 4, 11.8, 154, 0.92, today),
        ride(5, "Commuting", 5, 4.5, 73, 0.35, today),
    ]
    sections = (
        samples(1, 17.74, 122)
        + samples(2, 13.16, 31)
        + samples(3, 11.64, 34)
        + samples(4, 15.23, 53)
        + samples(5, 14.04, 20)
    )

    estimate = predict_elapsed_time(
        {"distance_km": 26.1, "ascent_m": 311}, rides, sections,
        today=today, now=datetime.combine(today + timedelta(days=1), time.min).astimezone(),
    )

    assert estimate.moving_speed_kph == pytest.approx(17.74)
    assert estimate.moving_hours == pytest.approx(26.1 / 17.74)
    assert estimate.speed_ride_count == 1
    assert "similar distance and ascent prioritized" in estimate.speed_basis


def test_prediction_rejects_invalid_lunch_stop_duration():
    today = date(2026, 12, 28)
    rides = [ride(1, "Training", 5, 100, 1000, 6, today)]

    with pytest.raises(ValueError, match="non-negative whole number"):
        predict_elapsed_time(
            {"distance_km": 100, "ascent_m": 1000}, rides, samples(1, 20),
            today=today,
            now=datetime.combine(today + timedelta(days=1), time.min).astimezone(),
            lunch_stop_minutes=-5,
        )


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


def test_event_stop_history_does_not_change_the_planned_break_allowance():
    today = date(2026, 12, 28)
    rides = [ride(1, "Training", 5, 100, 1000, 6, today)]
    sections = samples(1, 20)
    for source_id, days_ago in zip((2, 3, 4), (200, 201, 202)):
        rides.append(ride(source_id, "Event", days_ago, 100, 1000, 10, today))
        sections.extend(samples(source_id, 20, count=250))

    estimate = predict_elapsed_time(
        {"distance_km": 200, "ascent_m": 2000}, rides, sections,
        today=today, now=datetime.combine(today + timedelta(days=1), time.min).astimezone(),
        slowdown_percent=0,
    )

    assert estimate.moving_hours == 10
    assert estimate.stop_hours == pytest.approx(95 / 60)
    assert estimate.elapsed_hours == pytest.approx(10 + 95 / 60)
    assert "Event" not in estimate.stop_basis
    assert "30-minute lunch stop around 80 km" in estimate.stop_basis
    assert "30-minute meal stop around 160 km" in estimate.stop_basis


def test_short_breaks_are_discrete_and_skip_the_final_15_minutes():
    today = date(2026, 12, 28)
    rides = [ride(1, "Training", 5, 100, 1000, 6, today)]

    estimate = predict_elapsed_time(
        {"distance_km": 30.25, "ascent_m": 302.5}, rides, samples(1, 15),
        today=today, now=datetime.combine(today + timedelta(days=1), time.min).astimezone(),
    )

    assert estimate.moving_hours == pytest.approx(30.25 / 15)
    assert estimate.stop_hours == pytest.approx(5 / 60)
    assert "1 discrete 5-minute short break(s)" in estimate.stop_basis


def test_missing_gradient_sections_avoid_adding_stops_to_elapsed_speed():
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
    assert estimate.stop_hours == 1
    assert "elapsed speed" in estimate.speed_basis
    assert any("GPS gradient sections" in note for note in estimate.notes)
    assert any("no additional short-break time" in note for note in estimate.notes)
    assert "routine stops are included" in estimate.stop_basis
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


def test_plan_ride_shows_estimate_and_can_choose_another_saved_route(
    tmp_path, monkeypatch,
):
    data = tmp_path / "data" / "cycle-training-planner"
    data.mkdir(parents=True)
    with sqlite3.connect(data / "backup_routes.db") as db:
        db.execute("CREATE TABLE routes (_id INTEGER, title TEXT, distance FLOAT, elevation INTEGER)")
        db.execute("INSERT INTO routes VALUES (1, 'Audax route', 100, 1000)")
        db.execute("INSERT INTO routes VALUES (2, 'Short training audax', 60, 500)")
        db.execute("CREATE TABLE route_points (_id INTEGER, route_id INTEGER, lat INTEGER, lon INTEGER)")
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
    plan = Plan()
    settings = {
        key: getattr(plan, key)
        for key in (
            "currentWeeklyDistance", "currentLRDistance", "targetWeekPercentage",
            "targetRidePercentage", "ascentPercentage", "secondRidePercentageOfL",
            "minSecondRide", "restCycleWeeks", "restPercentage", "restWeeks", "taperWeeks",
            "plateauWeeks", "week1Step", "stepAfterRest", "commutesPerWeek",
            "commutesPerRestWeek", "currentStandardCommute", "longCommute",
            "maxLongCommutes", "nonCommuteWeeks",
        )
    }
    settings.update(
        planName="Test event", start_date=today.isoformat(),
        event_date=(today + timedelta(days=120)).isoformat(), restCycleWeeks=100,
        taperWeeks=1, plateauWeeks=0, maxLongCommutes=0, lunchStopMinutes=30,
    )
    save_plan(
        tmp_path / "plans",
        settings["planName"],
        {
            "settings": settings,
            "route": {
                "name": "Audax route", "distance_km": 100.0, "ascent_m": 1000.0,
                "source": "Google Drive routes backup", "source_id": "1",
            },
        },
        active=True,
    )
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(tmp_path / "plans"))

    app = AppTest.from_file(
        str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30,
    )
    app.session_state["planner_tabs"] = "Plan Ride"
    app.run()

    assert not app.exception
    metrics = {item.label: item.value for item in app.metric}
    assert "Estimated elapsed time" in metrics
    assert "Estimated moving time" in metrics
    assert "Break and meal allowance" in metrics
    assert any("GPS gradient data is unavailable" in item.value for item in app.warning)
    route_selector = next(field for field in app.selectbox if field.label == "Route to plan")
    assert route_selector.value == "active"
    route_selector.set_value("2").run()
    assert not app.exception
    assert any("Short training audax · 60.0 km" in item.value for item in app.caption)
    next(button for button in app.button if button.label == "Save and update card").click().run()
    assert not app.exception
    assert (data / "route-card-plan-ride-route-2.yaml").is_file()
    assert list(data.glob("route-card-*.yaml")) == [data / "route-card-plan-ride-route-2.yaml"]
    assert load_default_plan(tmp_path / "plans")["route"]["name"] == "Audax route"
    next(field for field in app.selectbox if field.label == "Route to plan").set_value("active").run()
    lunch_input = next(
        field for field in app.number_input
        if field.label == "Lunch stop length (minutes)"
    )
    assert lunch_input.value == 30
    lunch_input.set_value(60)
    next(button for button in app.button if button.label == "Generate plan").click().run()
    assert not app.exception
    assert any("30-minute lunch stop around 80 km" in item.value for item in app.caption)
