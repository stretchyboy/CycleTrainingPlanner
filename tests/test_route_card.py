from datetime import datetime, time
import json
import re
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from streamlit.testing.v1 import AppTest

from cycle_training_planner.recurring_climbs import TrackPoint
from cycle_training_planner.route_card import (
    Timetable, badger_route_json, card_faces, card_html, default_stops, event_features, face_line_count,
    recorded_route_track,
)
from cycle_training_planner.route_geometry import simplify_track
from cycle_training_planner.route_card_settings import load_card_settings
from cycle_training_planner.routes import waypoints_from_backup


def recording(minutes_stopped):
    points, clock = [], 1_000_000
    for index in range(41):
        clock += 10_000 + (minutes_stopped * 60_000 if index == 21 else 0)
        points.append(TrackPoint(53_000_000 + index * 250, -1_000_000, 100 + index * 2, clock, index * 25.0))
    # The stop splits the recording into two chunks, as a paused recorder does.
    return [tuple(points[:21]), tuple(points[21:])]


def test_stops_and_whole_climbs_use_route_distance_across_sessions():
    sessions = [
        {"source_id": "2", "distance_km": 2.0, "start_ms": 2},
        {"source_id": "1", "distance_km": 10.0, "start_ms": 1},
    ]
    stops, climbs = event_features({1: recording(0), 2: recording(12)}, sessions)
    assert [(round(stop["km"], 1), round(stop["minutes"])) for stop in stops] == [(11.0, 12)]
    assert [(climb["km"], round(climb["gain_m"])) for climb in climbs] == [(0, 80), (10, 80)]


def test_meals_extend_a_nearby_recorded_stop_or_are_added():
    stops = default_stops(
        [{"km": 70.0, "minutes": 17}, {"km": 209.6, "minutes": 9}], 210, 45,
    )
    assert stops == [
        {"km": 70.0, "label": "Lunch", "minutes": 45},
        {"km": 160.0, "label": "Tea", "minutes": 30},
    ]


def test_arrivals_include_earlier_stops_and_drink_breaks_and_roll_over_midnight():
    timetable = Timetable(
        datetime(2027, 5, 1, 22), [{"km": 30, "label": "<Control>", "minutes": 30}], 80, 20, 0,
    )
    # The 1-hour and 2-hour drink breaks fall around the 1.5-hour control, so only hour 3 is added.
    assert timetable.clock(timetable.arrival(30)) == "23:30"
    assert timetable.clock(timetable.arrival(80)) == "02:35 +1"
    rows = card_faces(timetable, [])[0]
    assert rows[0]["time"] == "0:00"
    assert next(row for row in rows if row["km"] == 30)["time"] == "1:30"
    assert rows[-1]["time"] == "4:35"
    assert "&lt;Control&gt;" in card_html("Test", 80, [rows])


def test_elapsed_time_does_not_wrap_at_24_hours():
    timetable = Timetable(datetime(2027, 5, 1, 8), [], 300, 10, 0, drink_breaks=False)
    assert card_faces(timetable, [])[0][-1]["time"] == "30:00"


def test_remaining_distance_is_displayed_to_one_decimal_place():
    stops = [{"km": 12.34, "label": "Cafe", "minutes": 10}]
    timetable = Timetable(datetime(2027, 5, 1, 8), stops, 60, 20, 0, drink_breaks=False)
    html = card_html("Test", 60, card_faces(timetable, []))
    assert "<td>12</td><td class='togo'>47.7</td>" in html
    assert timetable.stops[0]["km"] == 12.34


def test_faces_split_at_lunch_and_show_distance_left():
    timetable = Timetable(
        datetime(2027, 5, 1, 8),
        [{"km": 30, "label": "Cafe", "minutes": 10}, {"km": 70, "label": "Lunch", "minutes": 30}],
        180, 20, 0, drink_breaks=False,
    )
    climbs = [{"km": km, "length_km": 1.0, "gain_m": km, "gradient": 5} for km in (10, 70, 90, 120)]
    front, back = card_faces(timetable, climbs, capacity=6)
    assert [row["km"] for row in front] == [0, 10, 30, 50, 70]
    assert front[-1]["what"] == "Lunch 30m"
    assert (back[0]["what"], back[0]["time"]) == ("Leave Lunch", "4:10")
    # Only the biggest climb after lunch fits beside the stops, marker and finish.
    assert [row["km"] for row in back] == [70, 100, 120, 150, 180]
    html = card_html("Test", 180, (front, back))
    assert "<td>70</td><td class='togo'>110.0</td>" in html
    assert "<th>Dist</th><th>Left</th>" in html and "<th>Time</th>" in html
    assert "width: 53.98mm" in html and "height: 85.6mm" in html
    assert "border-radius: 3.18mm" in html
    assert face_line_count(front) == face_line_count(back) == 6
    assert card_faces(timetable, [], turn_km=30, capacity=5)[1][0]["what"] == "Leave Cafe"


def test_climbs_take_two_lines_and_show_gradient_speed_duration():
    timetable = Timetable(datetime(2027, 5, 1, 8), [], 60, 20, 0, drink_breaks=False)
    climbs = [
        {"km": 10, "length_km": 2.0, "gain_m": 100, "gradient": 5, "speed_kph": 10,
         "name": "Hill & Dale"},
        {"km": 20, "length_km": 1.0, "gain_m": 50, "gradient": 5},
    ]
    face = card_faces(timetable, climbs)[0]
    first, second = [row for row in face if row.get("details")]
    assert first["what"] == "▲ Hill & Dale" and first["details"] == "5%"
    assert (first["climb_length"], first["climb_duration"]) == ("2.0km", "~12m")
    assert second["what"] == "▲ Climb 2" and second["details"] == "5%"
    assert (second["climb_length"], second["climb_duration"]) == ("1.0km", "~3m")
    html = card_html("Test", 60, [face])
    assert (
        "<td>10</td><td class='togo'>50.0</td>"
        "<td class='what'>▲ 5% <em>2.0km</em></td><td>0:30</td></tr>"
        "<tr class='climb shaded'><td></td><td colspan='2' class='what'>Hill &amp; Dale (Cat 4)</td>"
        "<td><em>~12m</em></td></tr>"
    ) in html


@pytest.mark.parametrize("minutes", [8, 10, 100])
def test_time_column_fits_italic_climb_duration(minutes):
    timetable = Timetable(datetime(2027, 5, 1, 8), [], 60, 20, 0, drink_breaks=False)
    climbs = [{
        "km": 10, "length_km": 1.0, "gain_m": 50, "gradient": 5, "speed_kph": 60 / minutes,
    }]
    html = card_html("Test", 60, card_faces(timetable, climbs))
    font = float(re.search(r"<section style='font-size:([0-9.]+)mm", html).group(1))
    widths = [float(value) for value in re.findall(r"<col style='width:([0-9.]+)%'>", html)]
    available = (53.98 - 2.0 - 0.4) * widths[3] / 100 - 0.2 * font
    estimated_italic_width = (0.6 + 0.56 * len(str(minutes)) + 0.85 + 0.05) * font
    assert f"<em>~{minutes}m</em>" in html
    assert available >= estimated_italic_width


def test_card_that_fits_uses_one_face_with_a_bigger_font():
    timetable = Timetable(datetime(2027, 5, 1, 8), [], 60, 20, 0, drink_breaks=False)
    climbs = [{"km": 10, "length_km": 1.0, "gain_m": 50, "gradient": 5}]
    [face] = card_faces(timetable, climbs)
    assert [row["km"] for row in face] == [0, 10, 50, 60]
    html = card_html("Test", 60, [face])
    assert html.count("<section") == 1 and "1/1" not in html
    # The elapsed and remaining-distance columns must stay legible.
    assert float(html.split("<section style='font-size:")[1].split("mm")[0]) > 3.72


def test_wide_climb_name_fits_across_the_two_columns():
    timetable = Timetable(datetime(2027, 5, 1, 8), [], 60, 20, 0, drink_breaks=False)
    name = "W" * 24
    climbs = [{"km": 10, "length_km": 1.0, "gain_m": 50, "gradient": 5, "name": name}]
    html = card_html("Test", 60, card_faces(timetable, climbs))
    font = float(re.search(r"<section style='font-size:([0-9.]+)mm", html).group(1))
    widths = [float(value) for value in re.findall(r"<col style='width:([0-9.]+)%'>", html)]
    available = (53.98 - 2.0) * (widths[1] + widths[2]) / 100 - 0.2 * font
    assert 0.944 * len(name) * font <= available


def test_badger_export_orders_all_features_and_uses_elapsed_pace():
    stops = [{"km": 20, "label": "Lunch", "minutes": 30}]
    timetable = Timetable(datetime(2027, 5, 1, 8), stops, 40, 20, 0, drink_breaks=False)
    route = SimpleNamespace(name="Test", distance_km=40)
    climbs = [
        {"km": 30, "length_km": 0.5, "gain_m": 30, "gradient": 6},
        {"km": 10, "length_km": 1.0, "gain_m": 50, "gradient": 5,
         "elevation_start": 100, "elevation_end": 150},
    ]
    exported = json.loads(badger_route_json(route, timetable, climbs))["routes"][0]
    assert exported["speeds"]["min"] == 16
    assert [feature["type"] for feature in exported["features"]] == [
        "start", "climb", "info", "climb", "end",
    ]
    assert exported["features"][1]["dist_end"] == 11
    assert exported["features"][1]["estimated_minutes"] == 3
    assert exported["features"][1]["category"] == "Uncat"
    assert exported["features"][1]["elevation_start"] == 100
    assert exported["features"][1]["elevation_end"] == 150
    assert exported["features"][1]["gradient_max"] == "?"
    assert "elevation_start" not in exported["features"][3]
    assert exported["features"][2]["description"] == "30 min"
    assert "points" not in exported
    assert "track" not in exported
    assert exported["features"][2]["km"] == 20
    assert exported["features"][2]["km_remaining"] == 20
    assert "lat" not in exported["features"][2]


def test_simplified_track_preserves_original_distance_and_fits_400km_export():
    points = [(50 + index * 0.00018, -1.123456, 100.56) for index in range(20_001)]
    track = simplify_track(points)
    route = SimpleNamespace(name="Long route", distance_km=track[-1]["km"])
    timetable = Timetable(datetime(2027, 5, 1, 8), [], route.distance_km, 20, 0)
    data = badger_route_json(route, timetable, [], track)
    assert track[0] == {"km": 0.0, "lat": 50.0, "lon": -1.12346, "ele": 100.6}
    assert track[-1] == {"km": 400.302, "lat": 53.6, "lon": -1.12346, "ele": 100.6}
    assert all(a["km"] < b["km"] for a, b in zip(track, track[1:]))
    assert len(track) <= 1800
    assert len(data.encode("utf-8")) < 150_000


def test_badger_features_interpolate_coordinates_and_keep_explicit_waypoints():
    track = [
        {"km": 0.0, "lat": 53.0, "lon": -1.0},
        {"km": 40.0, "lat": 53.4, "lon": -1.4},
    ]
    stops = [
        {"km": 10, "label": "Cafe", "minutes": 10},
        {"km": 20, "label": "Control", "minutes": 5, "lat": 54.000001, "lon": -2.000001},
    ]
    climbs = [{
        "km": 30, "length_km": 2, "gain_m": 120, "gradient": 6,
        "question": "Which road?", "closing_time": "17:00",
    }]
    timetable = Timetable(datetime(2027, 5, 1, 8), stops, 40, 20, 0, drink_breaks=False)
    route = SimpleNamespace(name="Test", distance_km=40)
    result = json.loads(badger_route_json(route, timetable, climbs, track))["routes"][0]
    stop, control, climb = result["features"][1:-1]
    assert result["track"] == track
    assert (stop["lat"], stop["lon"], stop["km_remaining"]) == (53.1, -1.1, 30)
    assert (control["lat"], control["lon"]) == (54.000001, -2.000001)
    assert (climb["lat"], climb["lon"], climb["km"], climb["km_remaining"]) == (53.3, -1.3, 30, 10)
    assert (climb["length_km"], climb["gain_m"], climb["avg_gradient_pct"]) == (2, 120, 6)
    assert climb["category"] == "Cat 4"
    assert (climb["question"], climb["closing_time"]) == ("Which road?", "17:00")
    assert (stop["question"], stop["closing_time"]) == ("", "")


def test_recorded_track_uses_session_distances_and_rejects_gaps():
    sessions = [
        {"source_id": "1", "distance_km": 10.0, "start_ms": 1},
        {"source_id": "2", "distance_km": 5.0, "start_ms": 2},
    ]
    first = recording(0)
    second = [
        tuple(TrackPoint(p.latitude + 10_000, p.longitude, p.elevation, p.time_ms, p.distance_m)
              for p in chunk)
        for chunk in recording(0)
    ]
    track = recorded_route_track({1: first, 2: second}, sessions)
    assert track[0]["km"] == 0
    assert track[-1]["km"] == 15
    assert any(point["km"] == 10 for point in track)
    with pytest.raises(ValueError, match="disconnected"):
        recorded_route_track({1: first, 2: recording(0)}, sessions)


def card_app(data_dir):
    from pathlib import Path
    from types import SimpleNamespace

    from cycle_training_planner.dashboard import _show_route_card

    _show_route_card(
        Path(data_dir), "event.yaml",
        {"route": {}, "settings": {
            "planName": "Event", "event_date": "2027-05-22", "lunchStopMinutes": 30, "slowdownPercent": 0,
        }},
        SimpleNamespace(name="Event", distance_km=120.0, ascent_m=None),
        SimpleNamespace(moving_speed_kph=15.0, speed_basis="recent sections"),
    )


def test_card_saves_start_and_stops_and_can_reset(tmp_path):
    app = AppTest.from_function(card_app, args=(str(tmp_path),), default_timeout=30).run()
    assert not app.exception
    app.time_input[0].set_value(time(6, 30))
    next(button for button in app.button if button.label == "Save and update card").click().run()
    assert not app.exception
    start, stops, turn_km = load_card_settings(tmp_path / "route-card-event.yaml")
    assert (start, turn_km) == (time(6, 30), 80.0)
    assert stops == [{"km": 80.0, "label": "Lunch", "minutes": 30}]
    app.button(key="reset_route_card").click().run()
    assert not app.exception
    assert not (tmp_path / "route-card-event.yaml").exists()


def test_route_download_uses_compact_badger_json(tmp_path):
    from cycle_training_planner import dashboard

    with patch.object(dashboard.st, "download_button", wraps=dashboard.st.download_button) as download:
        app = AppTest.from_function(card_app, args=(str(tmp_path),), default_timeout=30).run()
    assert not app.exception
    matches = [
        call for call in download.call_args_list if call.args[0] == "Download route data (JSON)"
    ]
    assert len(matches) == 1
    (download_call,) = matches
    assert download_call.kwargs["file_name"] == "audax_routes.json"
    data = download_call.args[1]
    assert len(data.encode("utf-8")) < 1024
    assert json.loads(data)["routes"][0]["features"][0]["type"] == "start"


def test_route_download_reads_bikecomputer_geometry_and_rejects_stale_distance(tmp_path):
    from cycle_training_planner import dashboard

    backup = tmp_path / "backup_routes.db"
    make_waypoint_backup(backup)
    with sqlite3.connect(backup) as db:
        db.execute("CREATE TABLE route_points (_id INTEGER, route_id INTEGER, lat INTEGER, lon INTEGER)")
        db.executemany("INSERT INTO route_points VALUES (?, 134, ?, ?)", [
            (1, 53000000, -1000000), (2, 54079186, -1000000),
        ])
    with patch.object(dashboard.st, "download_button", wraps=dashboard.st.download_button) as download:
        app = AppTest.from_function(waypoint_card_app, args=(str(tmp_path),), default_timeout=30).run()
    assert not app.exception
    data = next(call.args[1] for call in download.call_args_list if call.args[0] == "Download route data (JSON)")
    route = json.loads(data)["routes"][0]
    assert route["track"][-1] == {"km": 120.0, "lat": 54.07919, "lon": -1.0}
    assert route["features"][1]["lat"] == pytest.approx(53.71946)

    with sqlite3.connect(backup) as db:
        db.execute("UPDATE route_points SET lat=53100000 WHERE _id=2")
    with patch.object(dashboard.st, "download_button", wraps=dashboard.st.download_button) as download:
        app.run()
    assert any("no longer matches" in warning.value for warning in app.warning)
    data = next(call.args[1] for call in download.call_args_list if call.args[0] == "Download route data (JSON)")
    assert "track" not in json.loads(data)["routes"][0]


def make_waypoint_backup(path):
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE routes (_id INTEGER, distance REAL)")
        db.execute("CREATE TABLE item_points (_id INTEGER, route_id INTEGER, lat INTEGER, lon INTEGER)")
        db.execute("CREATE TABLE route_partdistances (_id INTEGER, route_id INTEGER, part_distance REAL)")
        db.execute("INSERT INTO routes VALUES (134, 120)")
        db.executemany("INSERT INTO item_points VALUES (?, 134, ?, ?)", [
            (1, 53000000, -1000000), (2, 53100000, -1100000), (3, 53200000, -1200000),
        ])
        db.executemany("INSERT INTO route_partdistances VALUES (?, 134, ?)", [(1, 30), (2, 90)])


def waypoint_card_app(data_dir):
    from pathlib import Path
    from types import SimpleNamespace

    from cycle_training_planner.dashboard import _show_route_card

    _show_route_card(
        Path(data_dir), "event.yaml",
        {"route": {"source": "BikeComputer routes backup", "source_id": "134"}, "settings": {
            "planName": "Event", "event_date": "2027-05-22", "lunchStopMinutes": 30, "slowdownPercent": 0,
        }},
        SimpleNamespace(name="Event", distance_km=120.0, ascent_m=None),
        SimpleNamespace(moving_speed_kph=15.0, speed_basis="recent sections"),
    )


def test_waypoints_use_ordered_segment_distances_and_validate_backup(tmp_path):
    path = tmp_path / "backup_routes.db"
    make_waypoint_backup(path)
    points = waypoints_from_backup(path, "134", 120)
    assert [point["distance_remaining_km"] for point in points] == [120, 90, 0]
    assert (points[1]["lat"], points[1]["lon"]) == (53.1, -1.1)
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM route_partdistances WHERE _id=2")
    with pytest.raises(ValueError, match="waypoint distances"):
        waypoints_from_backup(path, "134", 120)


def test_waypoint_stop_is_saved_by_location_and_remaining_and_exported(tmp_path):
    make_waypoint_backup(tmp_path / "backup_routes.db")
    app = AppTest.from_function(waypoint_card_app, args=(str(tmp_path),), default_timeout=30).run()
    assert not app.exception
    editor_key = "route_card_stops_event.yaml_0_0"
    app.session_state[editor_key] = {
        "edited_rows": {0: {"waypoint": "Waypoint 1 (90.0 km left)", "label": "Cafe"}},
        "added_rows": [], "deleted_rows": [],
    }
    app.time_input[0].set_value(time(6, 30)).run()
    assert not app.exception
    assert app.dataframe[0].value.iloc[0]["km"] == 30
    assert app.dataframe[0].value.iloc[0]["label"] == "Cafe"
    assert not (tmp_path / "route-card-event.yaml").exists()
    next(button for button in app.button if button.label == "Save and update card").click().run()
    assert not app.exception
    path = tmp_path / "route-card-event.yaml"
    start, stops, turn_km = load_card_settings(path, 120)
    assert start == time(6, 30)
    assert stops == [{
        "km": 30.0, "label": "Cafe", "minutes": 30,
        "lat": 53.1, "lon": -1.1, "distance_remaining_km": 90.0,
    }]
    assert turn_km == 30
    assert load_card_settings(path, 130)[1][0]["km"] == 40
    timetable = Timetable(datetime(2027, 5, 22, 8), stops, 120, 15, 0)
    feature = json.loads(badger_route_json(SimpleNamespace(name="Event", distance_km=120), timetable, []))[
        "routes"
    ][0]["features"][1]
    assert (feature["dist"], feature["dist_remaining"], feature["lat"], feature["lon"]) == (
        30, 90, 53.1, -1.1,
    )

    with sqlite3.connect(tmp_path / "backup_routes.db") as db:
        db.execute("UPDATE item_points SET lat=53500000 WHERE _id=2")
    app.run()
    next(button for button in app.button if button.label == "Save and update card").click().run()
    assert not app.exception
    assert load_card_settings(path, 120)[1] == stops

    app.session_state["route_card_stops_event.yaml_2_0"] = {
        "edited_rows": {0: {"km": 31.0}}, "added_rows": [], "deleted_rows": [],
    }
    next(button for button in app.button if button.label == "Save and update card").click().run()
    assert not app.exception
    assert load_card_settings(path, 120)[1] == [{"km": 31.0, "label": "Cafe", "minutes": 30}]


def test_waypoint_can_be_selected_for_new_stop_without_manual_distance(tmp_path):
    make_waypoint_backup(tmp_path / "backup_routes.db")
    app = AppTest.from_function(waypoint_card_app, args=(str(tmp_path),), default_timeout=30).run()
    app.session_state["route_card_stops_event.yaml_0_0"] = {
        "edited_rows": {},
        "added_rows": [{"waypoint": "Waypoint 0 (120.0 km left)", "label": "Control", "minutes": 5}],
        "deleted_rows": [],
    }
    app.run()
    assert not app.exception
    assert app.dataframe[0].value.iloc[1]["km"] == 0
    next(button for button in app.button if button.label == "Save and update card").click().run()
    assert not app.exception
    _, stops, _ = load_card_settings(tmp_path / "route-card-event.yaml", 120)
    assert stops[1]["label"] == "Control"
    assert stops[1]["km"] == 0
