# CycleTrainingPlanner

CycleTrainingPlanner creates week-by-week cycling training plans from a
starting weekly distance to a target distance for a target event week.

The planner calculates:

- weekly distance
- commuting distance
- a long ride
- an optional second ride
- rest, plateau, and taper weeks
- weeks without commuting
- target dates for each week
- VeloHero goal URLs

The core implementation is in
[`cycle_training_planner/cycle_training_planner.py`](cycle_training_planner/cycle_training_planner.py).

## Using the Python API

Create a `Plan`, set the planning fields, and call `plan()`:

```python
from cycle_training_planner.cycle_training_planner import Plan

p = Plan()
p.planName = "Century Plan"
p.startWeek = 25
p.targetWeek = 35
p.targetYear = 2026
p.currentWeeklyDistance = 129
p.targetDistance = 200
p.currentStandardCommute = 8
p.longCommute = 13
p.maxLongCommutes = 2
p.commutesPerWeek = 10
p.targetWeekPercentage = 125

p.plan()

for week in p.weeks:
    print(
        week.week,
        week.weekStart.strftime("%d/%m/%Y"),
        week.distance,
        week.commute,
        week.longRide,
        week.secondRide,
    )
```

`plan()` returns a list of `Week` objects. Important fields on each week are:

| Field | Meaning |
| --- | --- |
| `week` | Number within the plan, starting at 1 |
| `step` | Progression step used to calculate the planned increase |
| `weekStart` / `weekEnd` | Start and end dates |
| `distance` | Total planned distance for the week |
| `rides` | Planned ride count |
| `commute` | Distance assigned to commuting |
| `longRide` | Main non-commute ride distance |
| `secondRide` | Optional additional ride distance |
| `reduced` | Whether it is a rest or taper week |
| `commuting` | Whether commuting is included in this week |

## Planning settings

The `Plan` class provides defaults and accepts these commonly used settings:

| Setting | Purpose |
| --- | --- |
| `planName` | Name used in VeloHero goal names |
| `currentWeeklyDistance` | Starting total weekly distance |
| `targetDistance` | Target event or ride distance |
| `targetYear` | Year used to calculate ISO week dates |
| `startWeek` / `targetWeek` | First and final ISO weeks in the plan |
| `targetWeekPercentage` | Target weekly distance as a percentage of `targetDistance` |
| `targetRidePercentage` | Maximum long-ride distance as a percentage of `targetDistance` |
| `secondRidePercentageOfL` | Maximum second ride as a percentage of the long ride |
| `minSecondRide` | Minimum distance required to add a second ride |
| `restCycleWeeks` | Number of weeks between automatic rest weeks |
| `restWeeks` | Explicit list of rest week numbers, when not using the cycle |
| `restPercentage` | Distance percentage applied during rest weeks |
| `plateauWeeks` | Number of plateau weeks before the taper |
| `taperWeeks` | Number of taper weeks |
| `taperPercentage` | Distance percentage applied during taper weeks |
| `stepAfterRest` | Continue progression after a rest week instead of pausing |
| `week1Step` | Whether the first week starts as a progression step |
| `commutesPerWeek` | Total commutes expected per week |
| `currentStandardCommute` | Distance of a standard commute |
| `longCommute` | Distance of a long commute |
| `maxLongCommutes` | Maximum number of long commutes per week |
| `commutesPerRestWeek` | Commutes expected during rest weeks |
| `nonCommuteWeeks` | Explicit list of week numbers with no commuting |

## VeloHero goals

A plan can generate the query parameters for VeloHero goal pages:

```python
from cycle_training_planner.cycle_training_planner import Plan

p = Plan()
p.planName = "Century Plan"
p.startWeek = 25
p.targetWeek = 35
p.targetYear = 2026
p.plan()

p.requests(echo=True)
```

`echo=True` prints each goal URL.

`do=True` opens each URL in a new browser tab:

```python
p.requests(do=True)
```

Goals are generated for the week total and, when appropriate, for long rides,
second rides, and commutes.

## GUI

The PySimpleGUI application is in
[`cycle_training_planner/gui.py`](cycle_training_planner/gui.py).

Run it with:

```bash
python cycle_training_planner/gui.py
```

The window provides controls for the plan name, target year, week range,
distances, rest and taper settings, commuting, and ride proportions.

Click **Run** to calculate and display the plan. Click **VeloHero** to open
the generated goal pages in the browser.

## Standalone scripts

The following top-level scripts are older fixed-plan examples:

- [`planner2.py`](planner2.py)
- [`planner_old.py`](planner_old.py)
- [`The Longest Day.py`](The%20Longest%20Day.py)

They can be run directly, for example:

```bash
python planner2.py
python "The Longest Day.py"
```

They configure `Plan` or plan variables directly rather than accepting command
line arguments.

## Example GPX data

The [`exampledata/rides/`](exampledata/rides/) and
[`exampledata/routes/`](exampledata/routes/) directories contain example
cycling activity and route GPX files. They are reference data; the current
planner implementation does not load them when calculating plans.

## Installation and development

Python 3.7 or newer is declared by `setup.py`.

Install runtime dependencies:

```bash
python -m pip install -r requirements.txt
```

Install test dependencies:

```bash
python -m pip install -r test-requirements.txt
```

Run the tests with:

```bash
python -m pytest -q
```

## Current limitations

The package is in a beta/refactoring state:

- The package root in
  [`cycle_training_planner/__init__.py`](cycle_training_planner/__init__.py)
  does not currently export `Plan`.
- The tests import `Plan` from the package root and therefore currently fail
  during collection.
- [`cycle_training_planner/__main__.py`](cycle_training_planner/__main__.py)
  contains an invalid `CycleTrainingPlanner` import and does not run as a
  module.
- The GUI also imports `Plan` from the package root and needs the export or an
  explicit implementation-module import.
- `setup.py` declares a `cycle_training_planner:main` console entry point, but
  no `main()` function is currently implemented.

Until those package entry points are repaired, use the direct implementation
import:

```python
from cycle_training_planner.cycle_training_planner import Plan
```
