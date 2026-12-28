# CycleTrainingPlanner

CycleTrainingPlanner creates week-by-week cycling training plans from a
starting weekly distance to a target distance for a target event week.

The planner calculates:

- weekly distance
- commuting distance
- a long ride
- a configurable weekly climb target based on route ascent per kilometre and
  the planned distances of non-commute riding tasks
- an optional second ride
- rest, plateau, and taper weeks
- weeks without commuting
- target dates for each week
- VeloHero goal URLs

The core implementation is in
[`cycle_training_planner/cycle_training_planner.py`](cycle_training_planner/cycle_training_planner.py).

## Streamlit app

The app separates work into **Recent rides**, **Recent climbs**, **Compare
climbs**, **Suggest a ride**, **Target event**, and **Training plan** tabs. Ride refresh, review,
Calendar sync and completion of met Google Tasks stay with Recent rides;
active-plan task sync stays with Training plan. Create a plan for an event
route or date in Training plan. Choose a route or recorded session from the
BikeComputer backups in Google Drive, or upload a GPX route. The app supports
multiple drafts and one active plan. Target event estimates use the active
saved plan.

With Python 3.10 or later:

```bash
python -m pip install -r streamlit-requirements.txt
python -m streamlit run streamlit_app.py
```

For Google Drive access, enable the Drive API in a Google Cloud project and
create a Desktop app OAuth client. Configure the consent screen and add your
account as a test user if required. Keep its credentials JSON outside the
repository. In the app's sidebar, open **Google connection** and choose the
JSON file once for Drive, Tasks and Calendar. Each service may request separate
authorization. The selected JSON is held in memory for the session, not saved
by the app; an existing valid token does not require the file to be selected.
Select **Refresh routes from Google Drive** to authorize read-only Drive access.
The app searches for `backup_routes.db`, checks the latest matching file and
caches a verified copy. Refresh again to check for newer data. Use **Search
routes** to filter the route list by name, then select a matching route.
Alternatively, choose **Google Drive sessions backup** and refresh
`backuped_sessions.db`. Search by session name or date and select one or more
recordings to use their combined distance and ascent as the target. Selections
remain checked when searching or changing pages. Overlapping recordings are
flagged but their distances are not deduplicated; ascent is incomplete if any
selected session lacks it. The saved plan retains the selected session
details. This uses session summaries, not GPS tracks.

The **Target event** tab shows an estimated elapsed finish time for the active
saved plan's route. When a terrain profile and enough gradient-speed data are
available, it estimates the pace hill by hill, using your upper-quartile speed
for each gradient over the last 90 days after removing outlier rides. Each
gradient band needs at least three rides; where a band has too little data, the
nearest available band's speed is used. Without recent gradient sections, it
uses a more cautious historical pace when enough older data is available.

Otherwise, the estimate matches whole rides by distance and ascent. It uses the
lower-quartile gradient-section speed from the last 90 days, prioritizing rides
within 5% of the route distance and within the larger of 50 m or 10% of its
ascent; if none match, it compares rides with at least the route's total ascent
per kilometre. With no recent gradient sections, it falls back to a
lower-decile historical gradient speed. If no gradient sections are
available, it uses lower-decile recent or historical elapsed speed instead.
Both cases are marked low confidence. This fallback does not account for where
the hills are.
The estimate also slows the moving speed on long rides: 1.5% for every 10 km
after 100 km, up to 20% in total. The rate is configurable per saved plan (0 turns
it off). It is a cautious allowance rather than a rate measured from rides.
The stop allowance includes a discrete five-minute stop at each whole
moving-hour point, except within 15 minutes of the finish or shortly before
and during a meal stop. Rides of 100 km or more include a lunch stop around
80 km, set to 30 minutes by default and configurable per saved plan. Rides of
200 km or more also include a 30-minute meal stop around 160 km.
When the estimate uses elapsed-speed fallback because gradient data is
unavailable, routine stops are already reflected in that pace, so no extra
hourly short stops are added. Event rides can inform speed estimates but do
not increase the planned stop allowance. The selected recording is excluded
from the prediction; overlapping rides are excluded from whole-ride matching.

Below the estimate, **Route card** makes a portrait, credit-card sized card in
route order. It uses one side if everything fits, otherwise two matching faces:
turn it over at lunch, or choose another stop. The text is as large as fits. Each
line shows km done, km to go, what is there (a stop, or a climb's length and
gradient) and when to expect it. The biggest climbs fill the space left by the
stops. For a route built from sessions, stops of four minutes or more and climbs of at
least 40 m come from the recordings; lunch and tea are added or lengthened.
Edit the start time, stops and controls, then select **Save and update card**
(stored in the app data folder). Times use the estimate's moving pace, the
listed stops and a five-minute drink break each hour. Download the HTML file,
print at 100% (actual size), cut round it and, if it has two faces, fold down the
middle. **Download route data (JSON)** produces a compact `audax_routes.json`
for the audax-e-ink app: it contains the stops and climbs, but not their
arrival times or the route line. Replacing a
device's existing routes may leave old ride progress associated with the new
route; back up the device's data first. The existing Badger app needs a
navigation fix before this export can be relied on during a ride. Neither
export nor the card accounts for route changes, control closing times or place
names.

For a route chosen from the BikeComputer routes backup, which has no heights,
**Elevation profile** adds them from public SRTM terrain squares (AWS Terrain
Tiles). **Download terrain heights** requests only the one-degree square names
and keeps the files in the app data folder. Heights are smoothed to remove
spikes from trees and buildings, so the total climbing can differ from the route
planner's and short, sharp ramps are approximate. The page lists climbs of at
least 25 m and adds them to the route card. When gradient-speed data is
available, the estimate uses the profile in roughly 200 m sections.

In the plan settings, **Use average from last 4 weeks** fills the current
weekly distance from the cached sessions backup. It sums all recorded
activities in the last 28 local calendar days, including today, and divides
by four. Refresh the sessions backup first; the calculation does not
deduplicate overlaps or filter activity types.

The desktop OAuth flow opens a browser on the machine running Streamlit; a
hosted deployment needs a different authentication setup. Cached backup data
and the authorization token are stored under
`$XDG_DATA_HOME/cycle-training-planner/`, or
`~/.local/share/cycle-training-planner/` when `XDG_DATA_HOME` is unset.
Calendar sync state, including the last-used Calendar ID, is kept in a private
local `calendar-sync.json` there and is not committed to the repository. After
the first sync, the Calendar ID is restored in the Recent rides tab.

### Recent rides and sync

Refresh the sessions backup from Recent rides. The backup timestamp shows how
current the displayed rides are. Each ride belongs to its local plan
week, Monday through Sunday; task dates and their original windows are
reminders, not ride-matching restrictions.

### Suggest a ride

**Suggest a route for the next target** finds a saved route that fits the next
upcoming Long Ride or Second Ride distance and ascent. It maps frequent
non-commute starts and morning commute origins and destinations; choose one and
confirm it before searching. The point is not saved by the planner; Carto
receives the approximate map area to provide tiles. The nearby-start radius
defaults to 0.5 km and is adjustable. Saved routes with titles starting
“Home” get a small ranking preference, and matching recorded sessions appear
as possible BikeComputer guide rides. Route data comes from local backups,
without triggering a Drive refresh. Each suggestion also shows the current
finish-time model's moving-time, break allowance and elapsed-time estimates,
with confidence and speed basis. A suggested session is excluded from the
data used to predict its own time.

### Ride reporting

**Ride reporting** filters the cached rides by period, category and bike. It
shows weekly distance and ascent, a four-week average over complete weeks,
elapsed speed by ride, and a table with duration, source-recorded maximum
speed, available heart-rate summaries, and the bike's recorded weight.
Aggregate elapsed speed is total distance divided by elapsed time for rides
with both values; it includes stops. Current bike weights come from the
backup's bike records and are not historical or loaded-weight snapshots.
Maximum speed and heart rate are shown only when their source values are
plausible. Power summaries are omitted until their measurement provenance is
clear, and moving time is not inferred from unverified session and pause
durations.
Missing values and overlapping recordings are reported rather than silently
treated as complete data. A week without matching recordings does not prove
there was no activity.

### Compare climbs

The **Compare climbs** tab tracks climbs you have named, or finds climb
candidates in any ride and searches the local sessions backup. Under **A ride**,
choose a ride and candidate; a map shows where the climb is, from Start to Top,
with the rest of the ride for context. Then select **Find climb comparisons**. To keep a
climb, give it a name and select **Save climb**. **Saved climbs** shows the
latest, typical and best speed for each one, with full results for the selected
climb, without searching again. Saved climbs (name and GPS line) are stored in
`saved-climbs.yaml` in the app data folder, outside the repository.

Results separate possible attempts on the same GPS path
(including the selected attempt and repeats within a ride) from other detected
climbs within 25% of its distance and 2 percentage points of its average
gradient. Similar profiles can be different hills, or repeats that GPS
matching missed; they are not necessarily the same route. Candidates are at
least 250 m long, gain 15 m and average 3% using smoothed elevations. GPS
matching allows up to 75 m at checkpoints, so nearby roads can be confused.
Matches and boundaries are approximate; review them before comparing elapsed
times. Gaps over 30 seconds can split an attempt, and overlapping recordings
can appear separately. The start GPS kilometre sums valid track points and may
exclude gaps. The first search over a large backup may take some time; track
data is cached while the backup is unchanged.

After a search, **Your progress** plots speed or climbing rate (vertical metres
per hour) by date, with a line showing the median of the last five points. It
also shows the latest attempt against the median of earlier ones, your best,
and where the latest ranks. **Include similar climbs** adds those to the chart
and figures; climbing rate is usually the fairer measure across different hills.

### Recent climbs

The **Recent climbs** tab compares typical speed at different gradients over selected 28-, 84-
or 365-day periods. Choose consecutive
periods, the same time in previous years, summer periods centered on July 1
for each available year, or any combination. Every period uses the selected
number of days. Year-on-year periods end on the same month and day; 29 February
maps to 28 February in non-leap years. Overlapping periods can include the
same ride. The comparison uses bike and category filters independently of the
reporting-period filter. Each
sample is an approximately 200 m GPS section, grouped into two-percentage-point
gradient bands, with negative gradients for descents; each
ride's median section speed contributes equally to its period's median. The
chart shows speed in km/h, not distance, against each gradient band's midpoint.
The table shows ride and section counts. Points require at least three rides;
lines break where a band has fewer. Each band includes its lower bound but not
its upper bound.
Rides with overlapping recordings, missing durations or unfinished timestamps
are excluded.

The analysis drops sections with invalid track points, time gaps over 30
seconds, GPS jumps over 100 km/h, section speeds over 40 km/h uphill or on the
flat, section speeds over 80 km/h downhill, and gradients outside −20% to
under 20%. These limits can also exclude valid data. Shorter remaining fragments
are not used. Slow sections are retained, but walking cannot be identified.
The samples are estimates, not complete climbs: elevation and GPS noise,
stops, weather, traffic, terrain and bicycle load affect comparisons. The
chart is not a fitness score or a route-time prediction; a faster descent is
not necessarily better or safer.

- **Commuting** contributes to commute and weekly totals. A ride is a long
  commute when its distance is strictly greater than 80% of the planned
  long-commute distance; other commutes are normal.
- **Long ride** and **Event** contribute to the long-ride and weekly targets.
- **Training** contributes to the second-ride and weekly targets.
- Other categories contribute to the weekly total only.

A long-ride or second-ride task is met when a single matching ride reaches its
distance target. Ascent is shown but is not required for completion. The
commute task requires its total distance and both planned normal and long
commute counts. A ride counts once towards the weekly total. Missing dates,
distances or durations and overlapping recordings are reported; affected weeks
are not automatically completed. Correct the source backup and refresh it
before syncing those weeks.

**Sync targets and complete met tasks** explicitly syncs the active plan to
Google Tasks and completes met targets. It preserves manually completed tasks
and does not automatically reopen them if the backup or plan changes. Check
the backup timestamp and any warnings before syncing.

To create past ride events, enable the Google Calendar API in the same Google
Cloud project and use **Sync completed rides to Google Calendar**. Authorize
Calendar separately, select the calendar ID (`primary` is the default), and
choose the first ride date to include. It defaults to today on the first sync
and is remembered for that calendar; select an earlier date to backfill.
Sync is explicit. Events are private and marked free, and include recorded
ride details and the target contributions known when created. Existing events
are never changed. Missing or conflicting mapped events are reported rather
than silently recreated. Local Calendar mappings and its separate token are
stored in the private data directory; keep the mappings when moving the app.

### Google Tasks targets

Enable the Google Tasks API in the same Google Cloud project and create a
Google Tasks list named `Cycle Training`. After saving an active plan, open
**Sync active plan to Google Tasks** and sync. The first sync requests separate
permission to manage Tasks, using the same JSON selected in **Google connection**.
The active plan is selected and loaded for editing by default. Its weekly table
stays visible; task sync appears only while editing the active plan. Loading a
draft hides sync, and editing the active plan lets you save changes without
changing which plan is active.
Weekly totals, long rides, second rides, commutes, and Hill Repeats appear on
the final day of their window. The configurable climb percentage (default
150%) is applied to each non-commute task's planned distance using the event
route's ascent per kilometre. Long Ride, Second Ride, and Hill Repeat tasks
show their own ascent targets; the weekly target is their sum. Commutes are
assumed flat and excluded. Unassigned weekly distance is context for Hill
Repeats, not a required distance for the short session. Weekly climb tasks
complete when recorded non-commute ascent meets the target.

Sync is manual and affects only the active plan. Repeating it updates existing
app-managed tasks while preserving completion status, including across saved
plan ID changes. If multiple Google Tasks match one target, sync stops and
reports the duplicate IDs. Under the active plan, **Review duplicate Google
Tasks** scans without changing anything. Its repair action keeps completed
tasks, lets you choose which unfinished copy to keep when needed, then requires
confirmation before deleting unfinished extras and syncing the kept tasks.
Targets with multiple completed copies or tasks assigned from another Google
service are left for manual review. Do not edit Google Tasks while repair is
running. If repair stops, scan again to review remaining duplicates; some
deletions may already have succeeded. Tasks edited in Google or deleted since
sync are reported as conflicts rather than overwritten.
Targets no longer in the active plan are reported but not deleted; review
them manually. Local sync mappings and the separate Tasks token are stored
privately in the data directory. Keep both when moving the app. The separate
daily sync can also complete tasks based on recorded rides as described above.

Saved plans are YAML configuration files under `plans/`. `plans/default.yaml`
points to the active plan; the remaining plan files are drafts. Saving a
draft from an active plan creates a copy. Plan settings and the selected route
are saved, not the generated weekly output; regenerate a plan after editing
its YAML. Set `CYCLE_PLANNER_PLANS_DIR` to use another directory.

Other Python code can read the default configuration and calculate its weeks:

```python
from cycle_training_planner.plan_builder import build_plan
from cycle_training_planner.storage import load_default_plan

config = load_default_plan("plans")
weeks = build_plan(config["settings"], config["route"])
```

These YAML files can be committed to Git, but they contain route names, dates
and training settings. Review them before sharing. Backup files and
credentials should not be committed.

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
| `longRideAscent` | Climb target for the long-ride task |
| `secondRide` | Optional additional ride distance |
| `secondRideAscent` | Climb target for the second-ride task |
| `hillRepeatAscent` | Climb target for unassigned non-commute riding |
| `weeklyAscentTarget` | Sum of the climb targets for all non-commute riding tasks |
| `reduced` | Whether it is a rest or taper week |
| `commuting` | Whether commuting is included in this week |

## Planning settings

The `Plan` class provides defaults and accepts these commonly used settings:

| Setting | Purpose |
| --- | --- |
| `planName` | Name used in VeloHero goal names |
| `currentWeeklyDistance` | Starting total weekly distance |
| `targetDistance` | Target event or ride distance |
| `targetYear` | Year used by the legacy week-number date calculation |
| `startWeek` / `targetWeek` | First and final Monday-based week numbers in the legacy API |
| `startDate` / `targetDate` | Optional date-based bounds, including across years |
| `targetWeekPercentage` | Target weekly distance as a percentage of `targetDistance` |
| `targetRidePercentage` | Maximum long-ride distance as a percentage of `targetDistance` |
| `ascentPercentage` | Climb target percentage applied to each non-commute riding task's route-profile ascent; defaults to 150 |
| `secondRidePercentageOfL` | Maximum second ride as a percentage of the long ride |
| `minSecondRide` | Minimum distance required to add a second ride |
| `restCycleWeeks` | Number of weeks between automatic rest weeks |
| `restWeeks` | Explicit list of rest week numbers, when not using the cycle |
| `restPercentage` | Distance percentage applied during rest weeks |
| `plateauWeeks` | Number of plateau weeks before the taper |
| `taperWeeks` | Number of taper weeks |
| `taperPercentage` | Defined but not used; taper weeks use `restPercentage` |
| `preEventDistance` | Most riding in the 7 days before the event, 60 km by default. Because plans are weekly, each of the last two weeks is limited to it, and a week over it gets no long ride |
| `stepAfterRest` | Continue progression after a rest week instead of pausing |
| `week1Step` | Whether the first week starts as a progression step |
| `commutesPerWeek` | Total commutes expected per week |
| `currentStandardCommute` | Distance of a standard commute |
| `longCommute` | Distance of a long commute |
| `maxLongCommutes` | Maximum number of long commutes per week |
| `commutesPerRestWeek` | Commutes expected during rest weeks |
| `nonCommuteWeeks` | Explicit no-commute weeks; a reduced week may split ride distance into a second ride when it meets `minSecondRide` |

Weekly progression starts at least at the normal commuting distance. If the
plan starts with no-commute weeks, the starting weekly distance is treated as
other riding, and the normal commute is added when commuting resumes. Later
no-commute weeks retain the planned weekly distance; the first such week after
a commuting week pauses progression. Distance not allocated to commuting or
the long and second rides is shown as unassigned weekly distance. If ascent
data is available, each non-commute riding task gets an ascent target based on
its own planned distance, and the weekly target is their sum. Commuting is
assumed flat and excluded from both the target and recorded climb progress.
The Hill Repeat's short-session distance is not forced to equal the remaining
weekly distance.

## VeloHero goals

VeloHero has closed. The legacy code can still generate its former goal URLs,
but these are no longer a usable integration:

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
planner can load a route GPX through the Streamlit app.

For a privacy-focused overview of replacing VeloHero, importing GPX rides,
adapting plans, tracking progress, and publishing calendar goals, see
[Future Planning and Ride-Tracking Options](docs/future-options.md).

## Installation and development

Python 3.7 or newer is declared by `setup.py`.

Install runtime dependencies:

```bash
python -m pip install -r requirements.txt
```

Install test dependencies:

```bash
python -m pip install -r streamlit-requirements.txt
python -m pip install -r test-requirements.txt
```

Run the tests with:

```bash
python -m pytest -q
```

## Current limitations

The package is in a beta/refactoring state:

- [`cycle_training_planner/__main__.py`](cycle_training_planner/__main__.py)
  contains an invalid `CycleTrainingPlanner` import and does not run as a
  module.
- `setup.py` declares a `cycle_training_planner:main` console entry point, but
  no `main()` function is currently implemented.
- The older PySimpleGUI and standalone scripts are legacy interfaces.
