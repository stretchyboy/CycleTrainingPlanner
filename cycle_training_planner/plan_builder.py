from datetime import date

from . import Plan
from .cycle_training_planner import DEFAULT_ASCENT_PERCENTAGE


FRACTIONAL_SETTINGS = {
    "currentWeeklyDistance", "currentLRDistance", "targetWeekPercentage",
    "targetRidePercentage", "secondRidePercentageOfL", "minSecondRide",
    "restPercentage", "currentStandardCommute", "longCommute", "ascentPercentage",
}


def build_plan(settings, route):
    start = date.fromisoformat(settings["start_date"])
    event = date.fromisoformat(settings["event_date"])
    if event < start:
        raise ValueError("The event date must be on or after the plan start date.")
    if settings["maxLongCommutes"] > settings["commutesPerWeek"]:
        raise ValueError("Long commutes cannot exceed the number of weekly commutes.")

    plan = Plan()
    plan.startDate = start
    plan.targetDate = event
    plan.targetDistance = route["distance_km"]
    plan.targetTotalAscent = route["ascent_m"]
    plan.planName = settings["planName"]
    for key in (
        "currentWeeklyDistance",
        "currentLRDistance",
        "targetWeekPercentage",
        "targetRidePercentage",
        "secondRidePercentageOfL",
        "minSecondRide",
        "restCycleWeeks",
        "restPercentage",
        "restWeeks",
        "taperWeeks",
        "plateauWeeks",
        "week1Step",
        "stepAfterRest",
        "commutesPerWeek",
        "commutesPerRestWeek",
        "currentStandardCommute",
        "longCommute",
        "maxLongCommutes",
        "nonCommuteWeeks",
    ):
        setattr(plan, key, settings[key])
    plan.ascentPercentage = settings.get("ascentPercentage", DEFAULT_ASCENT_PERCENTAGE)
    if plan.targetDistance <= 0:
        raise ValueError("The event route distance must be greater than zero.")
    if plan.restCycleWeeks <= 0:
        raise ValueError("The rest cycle must be at least one week.")
    if any(week < 1 or week > plan.totalWeeks for week in plan.restWeeks + plan.nonCommuteWeeks):
        raise ValueError("Rest and no-commute weeks must be within the plan.")
    if plan.taperWeeks + plan.plateauWeeks >= plan.totalWeeks:
        raise ValueError("The plan needs weeks before its plateau and taper.")
    if plan.steps == 0:
        raise ValueError("The plan has no progression weeks; adjust its dates or rest settings.")

    weeks = plan.plan()
    return [
        {
            "week": week.week,
            "start": week.weekStart.date().isoformat(),
            "end": week.weekEnd.date().isoformat(),
            "distance_km": week.distance,
            "commute_km": week.commute,
            "standard_commute_count": week.standardCommutes,
            "standard_commute_km": plan.currentStandardCommute,
            "long_commute_count": week.longCommutes,
            "long_commute_km": plan.longCommute,
            "long_ride_km": week.longRide,
            "long_ride_ascent_m": week.longRideAscent,
            "second_ride_ascent_m": week.secondRideAscent,
            "weekly_ascent_target_m": week.weeklyAscentTarget,
            "hill_repeat_ascent_m": week.hillRepeatAscent,
            "second_ride_km": week.secondRide,
            "other_riding_km": week.otherRiding,
            "reduced": week.reduced,
        }
        for week in weeks
    ]
