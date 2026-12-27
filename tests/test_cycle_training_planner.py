import pytest
from cycle_training_planner import Plan
from cycle_training_planner.cycle_training_planner import Week

'''
 planName                = "Test Plan"
    currentWeeklyMileage    = 0
    targetDistance          = 100
    targetTotalTime         = 10
    targetTotalClimb        = 1000
    targetMaxInclinePercentage = 10
    startWeek               = 1
    targetWeek              = 20
    targetYear              = 2022
    restCycleWeeks          = 4
    restPercentage          = 50
    taperWeeks              = 2
    plateauWeeks            = 3
    taperPercentage         = 75
    targetRidePercentage    = 75
    targetWeekPercentage    = 150
    currentStandardCommute  = 10
    longCommute             = 20
    maxLongCommutes         = 2
    commutesPerWeek         = 10
    secondRidePercentage    = 20
    stepAfterRest           = False
    '''

class TestPlanner():
    def test__planname(self):
        p = Plan()
        #p.plan()
        assert p.planName == "Test Plan"

    def test_reduced_no_commute_week_can_split_distance_across_two_rides(self):
        p = Plan()
        p._weeks = []
        p._steps = 1
        p.currentWeeklyDistance = 100
        p.currentLRDistance = 40
        p.targetDistance = 100
        p.targetRidePercentage = 75
        p.secondRidePercentageOfL = 50
        p.minSecondRide = 10
        p.restPercentage = 50
        p.commutesPerRestWeek = 3
        p.currentStandardCommute = 10
        p.maxLongCommutes = 0
        p.stepDistance = 0
        p.defaultLRStep = 0

        week = Week(week=1, reduced=True, commuting=False)
        week.plan = p

        assert week.longRide == 34
        assert week.secondRide == 16
        assert week.longRide + week.secondRide == week.distance
        assert week.rides == 2

    def test_reduced_commute_week_keeps_single_long_ride(self):
        p = Plan()
        p._weeks = []
        p._steps = 1
        p.currentWeeklyDistance = 100
        p.currentLRDistance = 40
        p.targetDistance = 100
        p.restPercentage = 50
        p.commutesPerRestWeek = 3
        p.currentStandardCommute = 10
        p.maxLongCommutes = 0
        p.stepDistance = 0
        p.defaultLRStep = 0

        week = Week(week=1, reduced=True, commuting=True)
        week.plan = p

        assert week.secondRide == 0

    @pytest.mark.parametrize(("reduced", "expected"), [(False, 220), (True, 110)])
    def test_long_ride_ascent_is_shared_with_goal_request(self, reduced, expected):
        p = Plan()
        p._weeks = []
        p._steps = 4
        p.targetDistance = 200
        p.targetTotalAscent = 1000
        p.ascentPercentage = 100
        p.restPercentage = 50
        week = Week(week=2, step=2, reduced=reduced)
        week._plan = p
        week.longRide = 88
        week.secondRide = 0
        week.commute = 0
        week.distance = 88
        week.rides = 1

        assert week.longRideAscent == expected
        assert week.getRequests()[0]["goal_workout_asc_m"] == expected

        p.targetTotalAscent = None
        assert week.longRideAscent is None
        assert "goal_workout_asc_m" not in week.getRequests()[0]