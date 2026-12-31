import gzip

from cycle_training_planner.route_profile import (
    band_speeds, build_profile, hilly_speed_kph, needed_tiles, profile_climbs, speed_for_gradient,
)


def _write_tile(directory, height_at_row):
    size = 1201
    data = b"".join(
        height_at_row(row).to_bytes(2, "big", signed=True) * size for row in range(size)
    )
    (directory / "N53W002.hgt.gz").write_bytes(gzip.compress(data))


def test_gradient_speed_is_upper_quartile_without_outlier_rides():
    sections = [(ride, "0% to <2%", speed) for ride, speed in enumerate((14, 16, 18, 20, 60))]
    assert band_speeds(sections) == {"0% to <2%": 18.5}


def test_climb_gradient_uses_matching_or_nearest_recorded_band():
    speeds = {"0% to <2%": 20, "4% to <6%": 10}
    assert speed_for_gradient(5, speeds) == 10
    assert speed_for_gradient(7, speeds) == 10
    assert speed_for_gradient(5, {}) is None


def test_profile_finds_a_climb_from_terrain_heights(tmp_path):
    # Row 0 is the north edge; a 100 m rise over about 1.85 km heading north.
    _write_tile(tmp_path, lambda row: max(0, min(100, (600 - row) * 5)))
    points = [(53_480_000, -1_500_000), (53_540_000, -1_500_000)]

    assert needed_tiles(points) == ["N53W002"]
    profile = build_profile(points, tmp_path)
    [climb] = profile_climbs(profile, 6.7)

    assert 90 <= climb["gain_m"] <= 101
    # The climb finder can include a few hundred metres of flat before the hill at 2.2 km.
    assert 1.6 < climb["km"] < 2.4
    fast = hilly_speed_kph(profile, {"0% to <2%": 20, "4% to <6%": 10})
    assert 10 < fast < 20
