import json
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from cycle_training_planner.climbing import (
    climb_sections, climbing_chart_rows, compare_climbing, comparison_periods, gradient_band,
)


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


def test_climbing_comparison_in_dashboard(tmp_path, monkeypatch):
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
    app = AppTest.from_file(str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=30).run()
    app.checkbox(key="show_climbing").check().run()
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
    assert any("Matching rides" in item.value for item in app.markdown)
