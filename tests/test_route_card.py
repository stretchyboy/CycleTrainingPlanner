from datetime import datetime, time
import json
from types import SimpleNamespace
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from cycle_training_planner.recurring_climbs import TrackPoint
from cycle_training_planner.route_card import (
    Timetable, badger_route_json, card_faces, card_html, default_stops, event_features,
)
from cycle_training_planner.route_card_settings import load_card_settings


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
    assert "&lt;Control&gt;" in card_html("Test", 80, card_faces(timetable, []))


def test_faces_split_at_lunch_and_show_distance_left():
    timetable = Timetable(
        datetime(2027, 5, 1, 8),
        [{"km": 30, "label": "Cafe", "minutes": 10}, {"km": 70, "label": "Lunch", "minutes": 30}],
        180, 20, 0, drink_breaks=False,
    )
    climbs = [{"km": km, "length_km": 1.0, "gain_m": km, "gradient": 5} for km in (10, 70, 90, 120)]
    front, back = card_faces(timetable, climbs, capacity=5)
    assert [row["km"] for row in front] == [0, 10, 30, 50, 70]
    assert front[-1]["what"] == "Lunch 30m"
    assert (back[0]["what"], back[0]["time"]) == ("Leave Lunch", "12:10")
    # Only the biggest climb after lunch fits beside the stops, marker and finish.
    assert [row["km"] for row in back] == [70, 100, 120, 150, 180]
    assert "<td>70</td><td class='togo'>110</td>" in card_html("Test", 180, (front, back))
    assert card_faces(timetable, [], turn_km=30, capacity=5)[1][0]["what"] == "Leave Cafe"


def test_card_that_fits_uses_one_face_with_a_bigger_font():
    timetable = Timetable(datetime(2027, 5, 1, 8), [], 60, 20, 0, drink_breaks=False)
    climbs = [{"km": 10, "length_km": 1.0, "gain_m": 50, "gradient": 5}]
    [face] = card_faces(timetable, climbs)
    assert [row["km"] for row in face] == [0, 10, 50, 60]
    html = card_html("Test", 60, [face])
    assert html.count("<section") == 1 and "1/1" not in html
    # Few rows leave the width as the limit, well above the old 7pt (2.47 mm).
    assert float(html.split("<section style='font-size:")[1].split("mm")[0]) > 3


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
    assert exported["features"][1]["elevation_start"] == 100
    assert exported["features"][1]["elevation_end"] == 150
    assert exported["features"][1]["gradient_max"] == "?"
    assert "elevation_start" not in exported["features"][3]
    assert exported["features"][2]["description"] == "30 min"
    assert "points" not in exported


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
