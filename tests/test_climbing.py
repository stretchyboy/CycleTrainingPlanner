import json
import io
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from streamlit.testing.v1 import AppTest

from cycle_training_planner.climbing import (
    climb_sections, climbing_chart_rows, compare_climbing, comparison_periods, gradient_band,
)
from cycle_training_planner.recurring_climbs import (
    Climb, TrackPoint, climb_category, detect_climbs, latest_standing, matching_efforts, recorded_tracks, rolling_medians,
    similar_climbs,
)
from cycle_training_planner.saved_climbs import (
    load_saved_climbs, named_route_climbs, rename_climb, save_climb, suggest_climb_name,
)


@pytest.mark.parametrize(("gain", "expected"), [
    (80, "Uncat"), (80.01, "Cat 4"), (160, "Cat 4"), (160.01, "Cat 3"),
    (320, "Cat 3"), (320.01, "Cat 2"), (640, "Cat 2"), (640.01, "Cat 1"),
    (800, "Cat 1"), (800.01, "HC"),
])
def test_climb_categories_use_strict_score_thresholds(gain, expected):
    assert climb_category(2000, gain) == expected


def test_climb_category_uses_net_gain_not_length_or_rounded_gradient():
    assert climb_category(2000, 100) == climb_category(4000, 100) == "Cat 4"
    assert climb_category(2000, 79.99) == "Uncat"
    assert climb_category(0, 100) == "Uncat"


def route_reference():
    return Climb(0, tuple(
        TrackPoint(53_000_000 + i * 250, -1_000_000, 100 + i * 3, 0, i * 25)
        for i in range(13)
    ))


def test_route_reference_is_saved_matched_and_renamed(tmp_path):
    from cycle_training_planner.route_card import Timetable, badger_route_json, card_faces, card_html
    from types import SimpleNamespace

    path = tmp_path / "saved-climbs.yaml"
    reference = route_reference()
    save_climb(path, "First name", reference)
    climbs = [{"km": 12, "reference": reference}]
    assert named_route_climbs(climbs, load_saved_climbs(path))[0]["name"] == "First name"
    rename_climb(path, "First name", "New name")
    assert named_route_climbs(climbs, load_saved_climbs(path))[0]["name"] == "New name"
    card_climbs = named_route_climbs([{
        "km": 12, "length_km": 0.3, "gain_m": 36, "gradient": 12, "reference": reference,
    }], load_saved_climbs(path))
    timetable = Timetable(datetime(2027, 5, 1, 8), [], 60, 20, 0)
    assert "New name" in card_html("Event", 60, card_faces(timetable, card_climbs))
    exported = json.loads(badger_route_json(SimpleNamespace(name="Event", distance_km=60), timetable, card_climbs))
    assert exported["routes"][0]["features"][1]["name"] == "New name"
    save_climb(path, "Other", reference)
    with pytest.raises(ValueError, match="already saved"):
        rename_climb(path, "New name", "other")
    reverse = Climb(0, tuple(reversed(reference.points)))
    assert "name" not in named_route_climbs([{"reference": reverse}], load_saved_climbs(path))[0]


def test_saved_name_is_not_applied_to_a_much_longer_detected_climb():
    reference = route_reference()
    before = tuple(
        TrackPoint(point.latitude - 3_000, point.longitude, point.elevation - 36,
                   point.time_ms, point.distance_m - 300)
        for point in reference.points[:-1]
    )
    combined = Climb(0, before + reference.points)
    result = named_route_climbs([{"reference": combined}], {"Grenoside": reference})
    assert "name" not in result[0]
    assert named_route_climbs([{"reference": reference}], {"Grenoside": reference})[0]["name"] == "Grenoside"


def test_route_name_allows_a_different_start_only_when_remaining_line_matches():
    saved = Climb(0, tuple(
        TrackPoint(53_000_000 + i * 450, -1_000_000, 100 + i * 3, 0, i * 50)
        for i in range(21)
    ))
    route = Climb(0, tuple(
        TrackPoint(point.latitude, point.longitude + max(0, 1600 - i * 400),
                   point.elevation, 0, point.distance_m)
        for i, point in enumerate(saved.points)
    ))
    other_road = Climb(0, tuple(
        TrackPoint(point.latitude, point.longitude + 1600, point.elevation, 0, point.distance_m)
        for point in saved.points
    ))
    assert named_route_climbs([{"reference": route}], {"Fox Hill": saved})[0]["name"] == "Fox Hill"
    assert "name" not in named_route_climbs([{"reference": other_road}], {"Fox Hill": saved})[0]


def test_suggest_climb_name_prefers_nearby_peak_and_handles_no_result():
    peak = {"tags": {"name": "Hill", "natural": "peak"}, "lat": 53.0031, "lon": -1}
    road = {"tags": {"name": "Road", "highway": "residential"}, "center": {"lat": 53.003, "lon": -1}}
    with patch("cycle_training_planner.saved_climbs.urllib.request.urlopen",
               return_value=io.BytesIO(json.dumps({"elements": [road, peak]}).encode())) as request:
        assert suggest_climb_name(route_reference()) == "Hill"
        assert "53.003" in request.call_args.args[0].data.decode()
    with patch("cycle_training_planner.saved_climbs.urllib.request.urlopen",
               return_value=io.BytesIO(b'{"elements": []}')):
        assert suggest_climb_name(route_reference()) is None


def route_name_app(data_dir):
    from pathlib import Path
    from types import SimpleNamespace
    from cycle_training_planner.dashboard import _show_route_climb_names
    from cycle_training_planner.recurring_climbs import Climb, TrackPoint

    reference = Climb(0, tuple(
        TrackPoint(53_000_000 + i * 250, -1_000_000, 100 + i * 3, 0, i * 25)
        for i in range(13)
    ))
    _show_route_climb_names(
        Path(data_dir), SimpleNamespace(source_id="123"),
        [{"reference": reference, "km": 2.0, "gain_m": 36}], "test",
    )


def test_route_name_suggestion_requires_click_and_can_be_edited_and_saved(tmp_path):
    with patch("cycle_training_planner.dashboard.suggest_climb_name", return_value="Suggested") as suggest:
        app = AppTest.from_function(route_name_app, args=(str(tmp_path),), default_timeout=30).run()
        assert not app.exception
        assert app.selectbox[0].options == ["Climb 1 — 0.30 km, 36 m ascent, Uncat · at route km 2.0"]
        assert "type to search" in app.selectbox[0].proto.help
        suggest.assert_not_called()
        next(button for button in app.button if button.label == "Suggest climb name").click().run()
        assert not app.exception
        assert app.text_input[0].value == "Suggested"
        app.text_input[0].set_value("My climb")
        next(button for button in app.button if button.label == "Save climb").click().run()
        assert not app.exception
        assert "My climb" in load_saved_climbs(tmp_path / "saved-climbs.yaml")
        assert any("My climb" in message.value for message in app.success)


def repeated_route_climbs_app(data_dir):
    from pathlib import Path
    from types import SimpleNamespace
    from cycle_training_planner.dashboard import _show_route_climb_names
    from cycle_training_planner.recurring_climbs import Climb, TrackPoint

    reference = Climb(0, tuple(
        TrackPoint(53_000_000 + i * 250, -1_000_000, 100 + i * 3, 0, i * 25)
        for i in range(13)
    ))
    _show_route_climb_names(
        Path(data_dir), SimpleNamespace(source_id="123"),
        [
            {"reference": reference, "km": 2.0, "gain_m": 36},
            {"reference": reference, "km": 12.0, "gain_m": 36},
            {"km": 20.0, "gain_m": 40},
        ],
        "test",
    )


def test_route_climb_selector_distinguishes_repeated_names_and_missing_geometry(tmp_path):
    save_climb(tmp_path / "saved-climbs.yaml", "Grenoside", route_reference())
    app = AppTest.from_function(repeated_route_climbs_app, args=(str(tmp_path),), default_timeout=30).run()
    assert not app.exception
    assert app.selectbox[0].options == [
        "Grenoside — 0.30 km, 36 m ascent, Uncat · at route km 2.0",
        "Grenoside — 0.30 km, 36 m ascent, Uncat · at route km 12.0",
        "Climb 3 — 40 m ascent · at route km 20.0",
    ]
    app.selectbox[0].select(2).run()
    assert not app.exception
    assert any("no GPS line" in message.value for message in app.info)


def route_profile_app(data_dir):
    from pathlib import Path
    from types import SimpleNamespace
    from cycle_training_planner.dashboard import _show_route_profile

    route = SimpleNamespace(source_id="123", distance_km=0.3, ascent_m=36)
    _show_route_profile(Path(data_dir), route, set())


def test_elevation_profile_table_shows_saved_and_new_climb_names(tmp_path):
    (tmp_path / "backup_routes.db").touch()
    first = route_reference()
    second = Climb(0, tuple(
        TrackPoint(point.latitude + 10_000, point.longitude, point.elevation, point.time_ms, point.distance_m)
        for point in first.points
    ))
    saved_path = tmp_path / "saved-climbs.yaml"
    save_climb(saved_path, "First hill", first)
    climbs = [
        {"km": 0.0, "length_km": 0.3, "gain_m": 36, "gradient": 12, "reference": first},
        {"km": 0.1, "length_km": 0.3, "gain_m": 36, "gradient": 12, "reference": second},
    ]
    with (
        patch("cycle_training_planner.dashboard.route_points", return_value=[(1, 1), (2, 2)]),
        patch("cycle_training_planner.dashboard.needed_tiles", return_value=[]),
        patch("cycle_training_planner.dashboard.cached_route_profile", return_value=[(0, 100, 0), (300, 136, 0)]),
        patch("cycle_training_planner.dashboard.profile_climbs", return_value=climbs),
    ):
        app = AppTest.from_function(route_profile_app, args=(str(tmp_path),), default_timeout=30).run()
        assert not app.exception
        assert list(app.dataframe[0].value["Name"]) == ["First hill", ""]
        assert list(app.dataframe[0].value["Category"]) == ["Uncat", "Uncat"]
        chart_spec = json.loads(app.get("vega_lite_chart")[0].proto.spec)
        assert chart_spec["encoding"]["y"]["stack"] is None
        assert app.selectbox[0].options == [
            "First hill — 0.30 km, 36 m ascent, Uncat · at route km 0.0",
            "Climb 2 — 0.30 km, 36 m ascent, Uncat · at route km 0.1",
        ]
        app.selectbox[0].select(1).run()
        assert not app.exception
        app.text_input[0].input("Second hill")
        next(button for button in app.button if button.label == "Save climb").click().run()
        assert not app.exception
        assert list(app.dataframe[0].value["Name"]) == ["First hill", "Second hill"]
        rename_climb(saved_path, "First hill", "Renamed hill")
        app = AppTest.from_function(route_profile_app, args=(str(tmp_path),), default_timeout=30).run()
        assert not app.exception
        assert list(app.dataframe[0].value["Name"]) == ["Renamed hill", "Second hill"]


def saved_route_climb_app(data_dir):
    from pathlib import Path
    from cycle_training_planner.dashboard import _show_saved_climbs
    from cycle_training_planner.saved_climbs import load_saved_climbs

    path = Path(data_dir) / "saved-climbs.yaml"
    _show_saved_climbs(load_saved_climbs(path), path, {}, path, (0, 0, 0))


def test_saved_route_climb_can_be_renamed_in_compare_climbs(tmp_path):
    save_climb(tmp_path / "saved-climbs.yaml", "Old", route_reference())
    with (
        patch("cycle_training_planner.dashboard.cached_climb_matches", return_value=[]) as matches,
        patch("cycle_training_planner.dashboard.cached_recorded_tracks", return_value={}) as tracks,
        patch("cycle_training_planner.dashboard._show_climb_map"),
        patch("cycle_training_planner.dashboard._climb_results", return_value=([], [])) as results,
    ):
        app = AppTest.from_function(saved_route_climb_app, args=(str(tmp_path),), default_timeout=30).run()
        assert not app.exception
        assert app.selectbox[0].value is None
        assert app.selectbox[0].options == ["Old — 0.30 km, 36 m ascent, Uncat"]
        assert "type to search" in app.selectbox[0].proto.help
        matches.assert_not_called()
        tracks.assert_not_called()
        results.assert_not_called()
        app.selectbox[0].select("Old").run()
        assert not app.exception
        results.assert_called_once()
        app.text_input[0].set_value("Renamed")
        next(button for button in app.button if button.label == "Rename climb").click().run()
        assert not app.exception
        assert list(load_saved_climbs(tmp_path / "saved-climbs.yaml")) == ["Renamed"]
        assert app.selectbox[0].value == "Renamed"


def create_tracks(path, rows):
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE tracks (_id INTEGER, session_id INTEGER, lat INTEGER, "
            "lon INTEGER, elev INTEGER, time INTEGER)"
        )
        db.executemany("INSERT INTO tracks VALUES (?, ?, ?, ?, ?, ?)", rows)


def test_sections_measure_gradient_and_do_not_join_ride_boundaries(tmp_path):
    path = tmp_path / "tracks.db"
    create_tracks(path, [
        (1, 1, 53000000, -1000000, 100, 1000),
        (2, 1, 53001000, -1000000, 105, 30000),
        (3, 1, 53002000, -1000000, 110, 59000),
        (4, 2, 53002000, -1000000, 1000, 59000),
        (5, 2, 53003000, -1000000, 1005, 88000),
    ])
    sections = climb_sections(path, (1, 2))
    assert len(sections) == 1
    session_id, band, speed = sections[0]
    assert (session_id, band) == (1, "4% to <6%")
    assert speed == pytest.approx(13.8, abs=0.1)


@pytest.mark.parametrize("bad_point", [
    (53001000, -1000000, 105, 31001),
    (53001000, -1000000, 105, 1000),
    (53001000, -1000000, None, 10000),
    (53010000, -1000000, 105, 2000),
])
def test_invalid_or_discontinuous_track_does_not_make_section(tmp_path, bad_point):
    path = tmp_path / "tracks.db"
    create_tracks(path, [
        (1, 1, 53000000, -1000000, 100, 1000),
        (2, 1, *bad_point),
        (3, 1, 53002000, -1000000, 110, 59000),
    ])
    assert climb_sections(path, (1,)) == []


def test_comparison_weights_rides_equally_and_keeps_low_sample_counts():
    sections = [(1, "4% to <6%", 10), (1, "4% to <6%", 12), (1, "4% to <6%", 14),
                (2, "4% to <6%", 20), (3, "4% to <6%", 15)]
    periods = {"Recent": [1, 2], "Previous": [3], "Same time last year": [1]}
    row = next(item for item in compare_climbing(sections, periods) if item["Gradient"] == "4% to <6%")
    assert row["Recent speed (km/h)"] == 16
    assert (row["Recent rides"], row["Recent sections"]) == (2, 4)
    assert row["Previous speed (km/h)"] == 15
    assert row["Same time last year speed (km/h)"] == 12


def test_comparison_periods_keep_same_length_across_leap_days():
    periods = comparison_periods(date(2024, 2, 29), 28, date(2022, 1, 1))
    assert periods["Recent"] == (date(2024, 2, 2), date(2024, 2, 29))
    assert periods["Previous"] == (date(2024, 1, 5), date(2024, 2, 1))
    assert periods["Same time 2023"] == (date(2023, 2, 1), date(2023, 2, 28))
    assert all((end - start).days == 27 for start, end in periods.values())


@pytest.mark.parametrize("days", [28, 84, 365])
def test_summer_comparison_periods_center_on_july_first_for_each_available_year(days):
    periods = comparison_periods(date(2024, 8, 1), days, date(2022, 1, 1))

    for year in (2024, 2023, 2022):
        start, end = periods[f"Summer {year}"]
        july_first = date(year, 7, 1)
        assert start == july_first - timedelta(days=days // 2)
        assert end == july_first + timedelta(days=days - 1 - days // 2)
        assert (end - start).days == days - 1


def test_chart_breaks_lines_at_under_sampled_bands():
    sections = [
        (ride, band, 10)
        for ride in (1, 2, 3)
        for band in ("0% to <2%", "4% to <6%", "6% to <8%")
    ]
    rows = climbing_chart_rows(compare_climbing(sections, {"Recent": [1, 2, 3]}), ["Recent"])
    assert [row["Gradient midpoint (%)"] for row in rows] == [1, 5, 7]
    assert rows[0]["Run"] != rows[1]["Run"] == rows[2]["Run"]


@pytest.mark.parametrize(("gradient", "expected"), [
    (-20, "-20% to <-18%"),
    (-18, "-18% to <-16%"),
    (-0.01, "-2% to <0%"),
    (0, "0% to <2%"),
    (15, "14% to <16%"),
    (16, "16% to <18%"),
    (19.99, "18% to <20%"),
    (20, None),
    (-20.01, None),
])
def test_gradient_band_boundaries(gradient, expected):
    assert gradient_band(gradient) == expected


def test_descending_speed_and_slow_steep_sections_are_retained(tmp_path):
    path = tmp_path / "tracks.db"
    create_tracks(path, [
        (1, 1, 53000000, -1000000, 110, 1000),
        (2, 1, 53001000, -1000000, 105, 8000),
        (3, 1, 53002000, -1000000, 100, 15000),
        *[(100 + i, 2, 53000000 + i * 100, -1000000, 100 + i * 2, 1000 + i * 29000)
          for i in range(20)],
        (201, 3, 53000000, -1000000, 100, 1000),
        (202, 3, 53001000, -1000000, 105, 8000),
        (203, 3, 53002000, -1000000, 110, 15000),
    ])
    sections = climb_sections(path, (1, 2, 3))
    assert [(session, band) for session, band, _ in sections] == [
        (1, "-6% to <-4%"),
        (2, "16% to <18%"),
    ]
    assert sections[0][2] == pytest.approx(57.2, abs=0.1)
    assert sections[1][2] < 2


def test_missing_track_schema_has_explicit_error(tmp_path):
    path = tmp_path / "missing.db"
    with sqlite3.connect(path):
        pass
    with pytest.raises(ValueError, match="track fields"):
        climb_sections(path, (1,))


def test_recurring_climbs_match_repeated_ascents_and_reject_reverse_and_partial_tracks(tmp_path):
    path = tmp_path / "tracks.db"
    rows = []
    for session_id, indexes in (
        (1, list(range(13)) + list(range(11, -1, -1)) + list(range(1, 13))),
        (2, list(range(13))),
        (3, list(range(12, -1, -1))),
        (4, list(range(8))),
    ):
        for index, value in enumerate(indexes):
            rows.append((
                session_id * 1000 + index, session_id,
                53000000 + value * 250, -1000000,
                100 + value * 2, 100000 + index * 10000,
            ))
    create_tracks(path, rows)

    tracks = recorded_tracks(path, (1, 2, 3, 4))
    climbs = detect_climbs(1, tracks[1])
    assert len(climbs) == 2
    efforts = matching_efforts(climbs[0], tracks)
    assert [effort.session_id for effort in efforts].count(1) == 2
    assert [effort.session_id for effort in efforts].count(2) == 1
    assert not {3, 4} & {effort.session_id for effort in efforts}
    assert all(effort.duration_ms > 0 for effort in efforts)


def test_recurring_climbs_do_not_cross_track_gaps(tmp_path):
    path = tmp_path / "tracks.db"
    create_tracks(path, [
        (index, 1, 53000000 + index * 250, -1000000, 100 + index * 2,
         100000 + index * 10000 + (60000 if index >= 6 else 0))
        for index in range(13)
    ])
    tracks = recorded_tracks(path, (1,))
    assert len(tracks[1]) == 2
    assert detect_climbs(1, tracks[1]) == []


def test_recurring_climbs_reject_different_route_with_same_endpoints(tmp_path):
    path = tmp_path / "tracks.db"
    rows = []
    for session_id in (1, 2):
        for index in range(17):
            deviation = 0 if session_id == 1 else min(index, 16 - index) * 250
            rows.append((
                session_id * 100 + index, session_id, 53000000 + index * 250,
                -1000000 + deviation, 100 + index * 3, 100000 + index * 15000,
            ))
    create_tracks(path, rows)
    tracks = recorded_tracks(path, (1, 2))
    reference = detect_climbs(1, tracks[1])[0]
    assert {attempt.session_id for attempt in matching_efforts(reference, tracks)} == {1}


def test_recurring_climbs_allow_larger_gps_offsets(tmp_path):
    path = tmp_path / "tracks.db"
    create_tracks(path, [
        (session_id * 100 + index, session_id, 53000000 + index * 250,
         -1000000 + (1000 if session_id == 2 else 0), 100 + index * 2,
         100000 + index * 10000)
        for session_id in (1, 2) for index in range(13)
    ])
    tracks = recorded_tracks(path, (1, 2))
    reference = detect_climbs(1, tracks[1])[0]
    assert {attempt.session_id for attempt in matching_efforts(reference, tracks)} == {1, 2}


def test_similar_climbs_compare_profile_separately_from_same_route(tmp_path):
    path = tmp_path / "tracks.db"
    create_tracks(path, [
        (
            session_id * 100 + index, session_id,
            53000000 + index * (400 if session_id == 4 else 250),
            -1000000 + (10000 if session_id in (2, 3, 4) else 0),
            100 + index * (4 if session_id == 3 else 3 if session_id == 4 else 2),
            100000 + index * 10000,
        )
        for session_id in (1, 2, 3, 4, 5) for index in range(13)
    ])
    tracks = recorded_tracks(path, (1, 2, 3, 4, 5))
    reference = detect_climbs(1, tracks[1])[0]
    attempts = matching_efforts(reference, tracks)
    assert {attempt.session_id for attempt in attempts} == {1, 5}
    assert [climb.session_id for climb in similar_climbs(reference, tracks, attempts)] == [2]


def test_climb_progress_compares_latest_with_earlier_attempts():
    assert rolling_medians([10, 14, 12, 20, 8, 9], window=3) == [None, None, 12, 14, 12, 9]
    assert latest_standing([10, 14, 12]) == {
        "latest": 12, "earlier_typical": 12, "rank": 2, "best_index": 1,
    }
    assert latest_standing([10])["earlier_typical"] is None
    assert latest_standing([]) is None


def test_compare_climbs_shows_attempts_from_selected_ride_and_history(tmp_path, monkeypatch):
    data = tmp_path / "data" / "cycle-training-planner"
    data.mkdir(parents=True)
    path = data / "backuped_sessions.db"
    today = date.today()
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE tabs (tab_index INTEGER, title TEXT)")
        db.execute("INSERT INTO tabs VALUES (0, 'Training')")
        db.execute(
            "CREATE TABLE sessions (_id INTEGER, title TEXT, cat INTEGER, starttime INTEGER, "
            "overalltime INTEGER, distance FLOAT, meters INTEGER)"
        )
        for ride_id in (1, 2, 3):
            start = datetime.combine(today - timedelta(days=ride_id), datetime.min.time())
            db.execute("INSERT INTO sessions VALUES (?, ?, 0, ?, 3600000, ?, 100)",
                       (ride_id, f"Ride {ride_id}", int(start.timestamp() * 1000),
                        None if ride_id == 3 else 10000))
    rows = []
    for session_id in (1, 2, 3):
        start = int(datetime.combine(today - timedelta(days=session_id), datetime.min.time()).timestamp() * 1000)
        for index in range(13):
            rows.append((
                session_id * 100 + index, session_id, 53000000 + index * 250,
                -1000000 + (10000 if session_id == 3 else 0),
                100 + index * 2, start + index * 10000,
            ))
    create_tracks(path, rows)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(tmp_path / "plans"))
    suggestions = []
    def suggest(reference):
        suggestions.append(reference.session_id)
        return "Suggested hill"

    monkeypatch.setattr("cycle_training_planner.dashboard.suggest_climb_name", suggest)
    app = AppTest.from_file(
        str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30
    )
    app.session_state["planner_tabs"] = "Compare climbs"
    app.run()
    assert not app.exception
    ride_options = app.selectbox(key="repeat_climb_ride").options
    assert any("Ride 1" in option and "10.0 km" in option for option in ride_options)
    assert any("Ride 3" in option and "distance unavailable" in option for option in ride_options)
    assert not app.get("deck_gl_json_chart")
    assert app.selectbox[1].label == "Detected climb"
    assert app.selectbox[1].value is None
    assert "7.2% average gradient" in app.selectbox[1].options[0]
    app.selectbox[1].select(0).run()
    assert not app.exception
    assert app.get("deck_gl_json_chart")
    assert not suggestions
    next(button for button in app.button if button.label == "Suggest climb name").click().run()
    assert not app.exception
    name_field = next(field for field in app.text_input if field.label == "Name this climb")
    assert name_field.value == "Suggested hill"
    assert len(suggestions) == 1
    original_ride = app.selectbox(key="repeat_climb_ride").value
    other_ride = next(ride_id for ride_id in (1, 2, 3) if ride_id != original_ride)
    app.selectbox(key="repeat_climb_ride").select(other_ride).run()
    assert not app.exception
    assert not [field for field in app.text_input if field.label == "Name this climb"]
    app.selectbox[1].select(0).run()
    assert not app.exception
    assert next(field for field in app.text_input if field.label == "Name this climb").value == ""
    app.selectbox(key="repeat_climb_ride").select(original_ride).run()
    assert not app.exception
    app.selectbox[1].select(0).run()
    assert not app.exception
    next(button for button in app.button if button.label == "Find climb comparisons").click().run()
    assert not app.exception
    table = next(frame for frame in app.dataframe if frame.proto.alt.startswith("Recorded attempts"))
    assert set(table.value["Ride"]) == {"Ride 1", "Ride 2"}
    assert len(table.value) == 2
    similar = next(frame for frame in app.dataframe if frame.proto.alt.startswith("Other detected climbs"))
    assert list(similar.value["Ride"]) == ["Ride 3"]
    assert app.get("vega_lite_chart")
    assert next(item for item in app.metric if item.label == "Latest ranks").value.endswith("of 2")
    app.toggle(key="climb_progress_similar").set_value(True).run()
    assert not app.exception
    assert next(item for item in app.metric if item.label == "Latest ranks").value.endswith("of 3")

    def save(name):
        next(field for field in app.text_input if field.label == "Name this climb").input(name)
        next(button for button in app.button if button.label == "Save climb").click().run()
        assert not app.exception

    save("Test hill")
    assert app.success
    save("test HILL")
    assert any("already saved" in item.value for item in app.error)

    with (
        patch("cycle_training_planner.dashboard.cached_recorded_tracks") as tracks,
        patch("cycle_training_planner.dashboard.cached_climb_matches") as matches,
        patch("cycle_training_planner.dashboard.cached_similar_climbs") as similar_climbs,
    ):
        fresh_app = AppTest.from_file(
            str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30
        )
        fresh_app.session_state["planner_tabs"] = "Compare climbs"
        fresh_app.run()
        assert not fresh_app.exception
        assert fresh_app.session_state["climb_source"] == "Saved climbs"
        assert fresh_app.selectbox(key="saved_climb_name").value is None
        tracks.assert_not_called()
        matches.assert_not_called()
        similar_climbs.assert_not_called()

    app.session_state["climb_source"] = "Saved climbs"
    app.run()
    assert not app.exception
    overview = next(frame for frame in app.dataframe if frame.proto.alt.startswith("Saved climbs"))
    assert list(overview.value["Climb"]) == ["Test hill"]
    assert app.selectbox(key="saved_climb_name").value is None
    assert not any(frame.proto.alt.startswith("Recorded attempts") for frame in app.dataframe)
    app.selectbox(key="saved_climb_name").select("Test hill").run()
    assert not app.exception
    assert any(frame.proto.alt.startswith("Recorded attempts") for frame in app.dataframe)

    app.button(key="remove_saved_climb").click().run()
    assert not app.exception
    assert any("No climbs saved yet" in item.value for item in app.info)


def test_climbing_comparison_in_recent_climbs_tab(tmp_path, monkeypatch):
    data = tmp_path / "data" / "cycle-training-planner"
    data.mkdir(parents=True)
    path = data / "backuped_sessions.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE tabs (tab_index INTEGER, title TEXT)")
        db.execute("INSERT INTO tabs VALUES (0, 'Training')")
        db.execute(
            "CREATE TABLE sessions (_id INTEGER, title TEXT, cat INTEGER, starttime INTEGER, "
            "overalltime INTEGER, distance FLOAT, meters INTEGER)"
        )
        periods = comparison_periods(date.today(), 84, date(date.today().year - 2, 1, 1))
        ends = [periods[label][1] for label in (
            "Recent", "Previous", f"Same time {date.today().year - 1}", f"Same time {date.today().year - 2}",
        )]
        ride_dates = {ride_id: ends[(ride_id - 1) // 3] - timedelta(days=(ride_id - 1) % 3 + 1)
                      for ride_id in range(1, 13)}
        for ride_id, ride_date in ride_dates.items():
            start = datetime.combine(ride_date, datetime.min.time())
            db.execute("INSERT INTO sessions VALUES (?, ?, 0, ?, 3600000, 10000, 100)",
                       (ride_id, f"Ride {ride_id}", int(start.timestamp() * 1000)))
    rows = []
    for ride_id, ride_date in ride_dates.items():
        start = int(datetime.combine(ride_date, datetime.min.time()).timestamp() * 1000)
        interval = 20000 if ride_id <= 3 else 29000
        rows.extend([
            (ride_id * 10, ride_id, 53000000, -1000000, 100, start),
            (ride_id * 10 + 1, ride_id, 53001000, -1000000, 105, start + interval),
            (ride_id * 10 + 2, ride_id, 53002000, -1000000, 110, start + 2 * interval),
            (ride_id * 10 + 3, ride_id, 53003000, -1000000, 105, start + 3 * interval),
            (ride_id * 10 + 4, ride_id, 53004000, -1000000, 100, start + 4 * interval),
        ])
    create_tracks(path, rows)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("CYCLE_PLANNER_PLANS_DIR", str(tmp_path / "plans"))
    app = AppTest.from_file(
        str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30,
    )
    app.session_state["planner_tabs"] = "Recent climbs"
    app.run()
    assert not app.exception
    frame = next(item.value for item in app.dataframe if "Recent sections" in item.value.columns)
    row = frame[frame["Gradient"] == "4% to <6%"].iloc[0]
    assert row["Recent rides"] == 3
    assert row["Recent sections"] == 3
    assert row["Previous rides"] == 3
    assert row["Previous speed (km/h)"] == pytest.approx(13.8, abs=0.1)
    assert row["Recent speed (km/h)"] == pytest.approx(20.0, abs=0.1)
    downhill = frame[frame["Gradient"] == "-6% to <-4%"].iloc[0]
    assert downhill["Recent rides"] == 3
    assert downhill["Previous rides"] == 3
    assert downhill["Recent speed (km/h)"] == pytest.approx(20.0, abs=0.1)
    assert frame.index[frame["Gradient"] == "-6% to <-4%"][0] < row.name
    assert app.get("vega_lite_chart")
    chosen = ["Recent", "Previous", f"Same time {date.today().year - 1}", f"Same time {date.today().year - 2}"]
    app.multiselect(key="climbing_comparison_periods").set_value(chosen).run()
    assert not app.exception
    frame = next(item.value for item in app.dataframe if f"{chosen[-1]} sections" in item.value.columns)
    row = frame[frame["Gradient"] == "4% to <6%"].iloc[0]
    assert all(row[f"{period} rides"] == 3 for period in chosen)
    charts = [json.loads(chart.proto.spec) for chart in app.get("vega_lite_chart")]
    assert any([layer["mark"]["type"] for layer in chart.get("layer", [])] == ["line", "point"]
               for chart in charts)
    app.multiselect(key="climbing_comparison_periods").set_value([]).run()
    assert not app.exception
    assert any("Select at least one period" in item.value for item in app.info)
