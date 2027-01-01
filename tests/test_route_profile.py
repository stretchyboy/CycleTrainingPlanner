import gzip

from cycle_training_planner.route_profile import (
    band_speeds, build_profile, densify, hilly_speed_kph, needed_tiles, profile_climbs,
    speed_for_gradient,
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


def test_densify_ignores_repeated_route_points():
    points = [(53_480_000, -1_500_000), (53_480_000, -1_500_000),
              (53_490_000, -1_500_000), (53_490_000, -1_500_000)]
    dense = densify(points)
    assert dense == densify([points[0], points[2]])
    assert all(first[1] < second[1] for first, second in zip(dense, dense[1:]))


def test_profile_splits_climbs_at_a_sustained_near_flat_section():
    heights = (
        [100 + 3 * i for i in range(21)]
        + [160, 160, 159.5, 159, 159, 159]
        + [159 + 3 * i for i in range(1, 21)]
    )
    profile = [(i * 50, height, (53_000_000 + i * 450, -1_000_000))
               for i, height in enumerate(heights)]
    climbs = profile_climbs(profile, profile[-1][0] / 1000)
    assert len(climbs) == 2
    assert climbs[0]["km"] + climbs[0]["length_km"] < climbs[1]["km"] + 0.1
    assert all(climb["gain_m"] > 45 for climb in climbs)


def test_profile_keeps_a_climb_together_over_a_short_dip_or_gentle_ramp():
    heights = (
        [100 + 3 * i for i in range(21)]
        + [159, 158, 158, 159]
        + [160 + i for i in range(1, 8)]
        + [167 + 3 * i for i in range(1, 21)]
    )
    profile = [(i * 50, height, (53_000_000 + i * 450, -1_000_000))
               for i, height in enumerate(heights)]
    climbs = profile_climbs(profile, profile[-1][0] / 1000)
    assert len(climbs) == 1
    assert climbs[0]["gain_m"] > 100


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
