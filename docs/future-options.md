# Future Planning and Ride-Tracking Options

## Goal

Replace VeloHero with a private, adaptable system centred on daily ride review:

1. Refresh BikeComputer backups and review recent rides and progress.
2. Record new rides in Google Calendar and complete the relevant Google Tasks.
3. Predict progress around a route and prepare a simple guide and stop plan.
4. Create a progressive training plan when an event is chosen, and change it
   only when needed.
5. Keep ride data under the user's control and avoid Strava.

VeloHero should be treated as a retired calendar and goals integration, not as
a required component of the new system.

## Core principle

The existing data is already split between Google Drive SQLite backups and
GPX exports:

- [BikeComputer session database backup](https://drive.google.com/file/d/1n_FCzS5O6XeVZnKg4hX_nC9nlkIkCIz-/view?usp=drive_link)
- [BikeComputer routes database backup](https://drive.google.com/file/d/1MJFrOhBUK2J02vR5LLSQkJEFwAx2zd3a/view?usp=drive_link)

These backups are good starting sources because they are already available
and do not require adding another sync service. A local copy should be
downloaded for analysis; the Drive copies remain read-only source data. GPX
files should also be accepted for rides or
routes that are not represented clearly in the SQLite backups.

Use Streamlit for the interface from the start. It can run on a laptop and,
if useful later, be hosted online. Keep planning, data import and dashboard
calculations separate from the UI so useful pieces can be reused. Local
operation is an option, not a requirement; online deployment will need
authentication, persistent storage and careful backup handling.

- A plan should remain reproducible and should not be silently changed by new
  rides. Save alternatives as drafts and use Git history to retain revisions.
- Only one plan can be active at a time. Other plans can be created and
  edited as drafts; only the active plan's targets are synced to Google Tasks.
- Database and GPX files should not be sent to a third-party service
  automatically.

## Recommended starting point

For a single-user application, the most practical starting architecture is:

- Streamlit for the web interface
- The BikeComputer session SQLite backup imported as read-only source data
- The BikeComputer routes SQLite backup used as the route library
- GPX parsing with `gpxpy`
- Git-trackable YAML configurations for plans, with a default-plan selector
- Original session and route database copies retained outside the repository
- Optional GPX files retained for supplied or newly recorded activities
- Charting with Plotly or Matplotlib
- Google Tasks for plan targets and Google Calendar for completed rides

This can run locally, uses data already backed up to Google Drive, and does
not require another ride account or sync service.

## Application phases

### Phase 1: Streamlit plan builder (implemented)

The app currently lets the rider:

1. Select an existing route from the latest available BikeComputer routes
   backup in Google Drive, or upload a route GPX file.
2. Review the route name, distance and ascent where available, and choose
   the date of the target event or ride. Recorded sessions can also be used
   as the route target.
3. Set a plan start date and the existing planner's relevant options:
   current weekly and long-ride distances, weekly and long-ride target
   percentages, rest and taper weeks, plateau, commuting and second rides.
4. Generate, inspect and save a dated weekly plan, including total distance,
   commute, long ride, second ride and reduced weeks. Save multiple drafts
   while keeping at most one plan active.

The saved plan retains route summary, event date and settings; the dated
preview includes ascent targets for the Long Ride, Second Ride, and Hill
Repeat tasks when route elevation is available. The configurable climb
percentage defaults to 150% and applies to each non-commute task's planned
distance. The weekly ascent target is the sum of those per-task targets;
commutes are assumed flat and excluded. The plan supports year boundaries,
handles no-commute weeks, and can split a reduced no-commute week across two
rides. `taperPercentage` remains defined but unused.

The app can manually sync active-plan weekly, long-ride, second-ride, commute,
and Hill Repeat targets to the existing `Cycle Training` Google Tasks list.
Each non-commute ride task has its own ascent target; weekly climb is their
sum, while commute distance is treated as flat. Leftover weekly distance is
shown only as context so the short Hill Repeat session can remain short.
Repeated syncs preserve completion, detect edits and report stale targets
without deleting them. Recorded non-commute ascent can complete the Hill
Repeat target when it meets the weekly climb goal. The daily workflow below
adds ride-based completion and completed-ride Calendar events.

### Phase 2: Daily dashboard and ride sync (implemented)

The main screen is a daily dashboard using the BikeComputer **sessions**
backup. Plan creation and editing remain available on a separate tab:

- Show the backup's timestamp or freshness information and allow a refresh.
- Match rides to plan weeks by date and show planned versus actual weekly
  distance, ride count and remaining distance.
- Show individual rides and useful trends such as distance and ascent when
  those data are available.
- Distinguish no rides from missing, stale or failed imports; do not imply
  that an unavailable metric is zero.

Dashboard calculations use saved plan dates, local ride dates and consistent
units. They compare rides with the active plan without changing it.

The daily review can suggest a saved route for the next upcoming Long Ride or
Second Ride target. It maps frequent non-commute starts and morning commute
origins and destinations; choose one and confirm it before searching. The
nearby-start radius defaults to 0.5 km and is adjustable. The inferred point
is not saved by the planner; Carto receives the approximate map area to provide
tiles. Routes with titles starting “Home” get a small ranking preference, and
matching recorded sessions are also offered as possible BikeComputer guide
rides. Route data comes from local backups; the feature does not refresh or
modify them. Suggestions include moving-time, break-allowance and elapsed-time
estimates from the event prediction model, along with confidence and speed
basis. A recorded session is excluded from the data used to predict its own
guide-ride time.

#### Ride matching and task completion

Match rides to their plan week using their BikeComputer category:

- **Commuting** contributes to commute and weekly targets. A single commute
  is a long commute when its distance is **greater than 80%** of that week's
  planned long-commute distance.
- **Long ride** and **Event** contribute to the long-ride and weekly targets.
- **Training** can contribute to the second-ride target and other riding, as
  well as the weekly total.
- Other categories contribute to the weekly total only.

A long ride can count on any day of its plan week, Monday through Sunday.
The dates on Google Tasks are reminders, not restrictions on the day of a
ride. Each ride counts once towards the weekly total, even if it also
contributes to a specific target. Long-ride and second-ride tasks require one
matching ride to reach the distance target. The Hill Repeat task completes
when recorded non-commute ascent meets its target; ascent from commutes is
excluded. The commute task requires the planned distance and both normal and
long commute counts.
Explicit daily sync completes met tasks while preserving manual completions;
missing or overlapping recordings block completion for
affected weeks.

#### Completed-ride Calendar events

The explicit Calendar sync creates a past event for a newly detected ride with
its actual distance, ascent where available, and contribution to relevant targets.
Once a ride event exists, **do not update it again**; later task progress is
handled in Google Tasks, not by editing older ride events. Calendar events do
not have task-style checkboxes.

Private mappings and event identity checks prevent duplicate creation on
repeated syncs. Deleted events are not silently recreated and manual changes
are not overwritten. The initial cutoff defaults to today and is remembered;
an earlier date can be selected to backfill. Sync failures and incomplete
imports are reported.

### Phase 3: Ride reporting and visualisation

The daily dashboard now provides period, category and bike filters; weekly
distance and ascent charts; a four-week average over complete weeks; elapsed
speed trends; and a ride table with bike weights, source-recorded maximum
speed and available heart-rate summaries. A gradient-banded uphill and
downhill speed comparison uses track sections and equal ride weighting across
selected consecutive, year-on-year and equal-length summer periods centered on
July 1 for each available year.
Missing or overlapping data is flagged, and recorded bike weights are not
assumed to be historical.

Only values within plausible ranges are shown. Moving time is deferred until
the source's session and pause durations can be validated; power is deferred
until the source distinguishes measured from estimated summaries.

Recurring-climb comparison is separate from gradient-band reporting. Select a
ride and a detected climb to search GPS tracks, including individual repeats
in one ride. The most recent ride is selected by default. Possible attempts
on the same route are separated from other climbs with a similar length and
average gradient. Detection and matching are approximate, and gaps or GPS
noise can exclude real efforts.

Consider further metrics as the available data supports them:

- Moving time
- Average climbing speed
- Power, when sensor provenance is available
- Rider weight, if entered
- Resting pulse or perceived effort, if entered manually

The contents of the session backup and any GPX files should determine what
metrics are available. The app should not invent data that is absent.

### Phase 4: Route prediction and guide

The planner now provides an initial elapsed finish-time estimate for the
selected route. It uses recent gradient-section speeds where available,
prioritizes completed rides with similar distance and ascent, falls back to a
conservative ascent-per-kilometre comparison otherwise, and uses a conservative
speed fallback when gradient data is stale or unavailable. The
planned stop allowance includes discrete five-minute stops at whole moving-hour
points, skipping stops near a meal or finish, and meal stops around 80 km and
160 km on rides of at least 100 km and 200 km respectively. The 80 km lunch
defaults to 30 minutes and can be overridden per saved plan; the later meal
remains 30 minutes. When elapsed-speed fallback is used, routine stops are
already included in the pace and no additional hourly short stops are added;
Event rides do not increase the stop allowance.

Default to the active plan's route, with the option to choose another. Use
relevant past rides to estimate progress and arrival times, showing uncertainty
and allowing for planned stops, including lunch. Produce a simple guide such
as `08:00 start - 150 km remaining` and `10:00 climb summit - 40 km ridden`.

Include the bike and its weight, and ask for the rider's weight in kilograms,
as inputs to ride analysis and predictions. Allow the user to correct these
inputs and make missing or uncertain values clear rather than assuming
precision. Rider weight should be entered for the analysis or stored privately
with consent, not added to Git-trackable plan files or synced to Google.

Add a bike selection to saved plans, defaulting new plans to Cannondale when it
can be uniquely identified. Preserve an existing selection; if the default
bike is missing or ambiguous, ask the user to choose instead. Use the plan's
selected bike by default for its route predictions.

The current importer and saved plan retain route summaries, not the route
geometry needed for this guide. Preserve or recover route points and verify
their elevation and ordering; clearly report missing data. The backups contain
track-point tables, but data completeness and suitability still need checking.

[audax-e-ink](https://github.com/stretchyboy/audax-e-ink) provides a
route-feature JSON format and e-ink display, while
[BikeComputerAnalysis](https://github.com/stretchyboy/BikeComputerAnalysis)
contains exploratory climb analysis, not a finished prediction model. Assess
reuse and validation before relying on either.

### Phase 5: Adaptive planning (later)

Let the planner revise a plan from actual activity:

- Compare completed distance with the weekly target.
- Compare recent four-week training load with planned training load.
- Detect missed, partial, or unusually long weeks.
- Let the user choose conservative, maintain, or aggressive recovery.
- Preserve rest, plateau, and taper rules.
- Create a new plan revision instead of overwriting the old plan.

Suggested adjustment policy:

- If progress is close to target, retain the existing progression.
- If a week is significantly below target, reduce the following increase rather
  than attempting to catch up immediately.
- If the rider is ahead of target, consider a plateau or only a limited
  increase.
- If several weeks are consistently low or high, ask the user to choose the
  adjustment before applying it.

The first adaptive implementation should use simple rules and user-visible
explanations. It should not claim to predict injury risk or optimal training
from basic mileage alone.

### Phase 6: Optional integrations

Only add integrations that provide a clear benefit:

- A folder watcher for GPX files
- GPX activity upload or watched-folder import
- Backup and restore of the application's own data
- Komoot export/import
- Rennrad-News or MTB-News export/import
- Google Calendar export
- Garmin or FIT support, if future imports justify it

Route GPX upload and access to the Drive backups are part of the initial
workflow, not optional later integrations. Before adding other integrations,
verify their formats and terms.

## Hosting options

### Streamlit on a small server

Pros:

- Fast to develop
- Suitable for charts and interactive review
- Easy local or private server deployment
- Good first choice for one user

Considerations:

- Persistent storage must be mounted on the server.
- SQLite is best for a single application process, not several concurrent
  writers.
- Uploaded files and database backups need a retention policy.
- Authentication is required for public internet access.

Use Streamlit when the main need is a private personal application and
development speed matters more than a public API.

### FastAPI or Django API with a separate frontend

Pros:

- Clear API for web or mobile clients
- Better access control
- Easier future migration to PostgreSQL
- Better separation of import and planning services

Considerations:

- More development and deployment work
- Authentication and backup are more complex
- More files and infrastructure are required

Use this if multiple people or devices will use the service, or if a mobile
application is likely.

### Static site plus generated files

Pros:

- Very low hosting cost
- Simple calendar and report hosting
- No server needed for already generated plans

Considerations:

- No reliable private upload or database interface
- Ride processing and interactive adjustment would need another tool
- OAuth and sensitive data should not be handled by a static browser app

Use this mainly for read-only reports or as a supplement to another system.

## Data storage options

### YAML plans

Store one editable YAML configuration per plan under `plans/`, with
`plans/default.yaml` identifying the active plan. The configuration contains
the route snapshot, event and start dates, and planner settings. Generate weeks
from those settings rather than keeping a separate copy of the results.

These files can be committed, but their route names, dates and training
settings are visible to anyone with repository access. Use Git history or
drafts to retain previous versions.

### Activity and sync data

The BikeComputer backups are SQLite files and can be read from cached,
read-only copies. The storage approach for future activity summaries and
calendar sync mappings is not yet decided; it does not need to be the same as
plan storage. Store credentials, backup files and private sync state separately
from Git-trackable plan configurations.

### PostgreSQL

Use PostgreSQL if:

- The app will support multiple users.
- Multiple processes need concurrent database writes.
- GPX imports may run in the background.
- Hosted database backups are required.

PostgreSQL is an option, not a requirement for the first version.

### Google Drive backup

The BikeComputer session and route databases are already held as Google Drive
backups. A copy of each backup can be downloaded into the application or
restored manually. Google Drive should not be the live database: it can become
stale or be replaced while the application is running.

The available sources are:

- [Session database](https://drive.google.com/file/d/1n_FCzS5O6XeVZnKg4hX_nC9nlkIkCIz-/view?usp=drive_link)
- [Routes database](https://drive.google.com/file/d/1MJFrOhBUK2J02vR5LLSQkJEFwAx2zd3a/view?usp=drive_link)

The app already searches Drive for the latest matching backup filename,
downloads a verified local copy and offers explicit refresh. It reports access
or import errors and uses read-only Drive authorization. Confirm that the
backup timestamp is clear on the future dashboard. A manually selected backup
copy remains a possible fallback if direct Drive access is unavailable.

Prefer:

- Copy the database only when the application is idle.
- Include a timestamp in backup names.
- Test restore periodically.
- Keep GPX files and database backups in the same backup set.

## Ride ingestion options

### GPX folder or upload

The initial plan builder should support uploading a route GPX file directly.
For activity files, a possible later interface is:

1. BikeComputer Pro writes or transfers a GPX file.
2. The application imports it manually or from a watched folder.
3. It parses summary metrics.
4. It checks the file hash against previous imports.
5. It stores the ride and links it to the week and plan.

This works without BikeComputer account integration.

### BikeComputer Pro SQLite backup

The existing source databases provide two separate types of information:

- [The session backup](https://drive.google.com/file/d/1n_FCzS5O6XeVZnKg4hX_nC9nlkIkCIz-/view?usp=drive_link)
  is the starting point for completed ride history.
- [The routes backup](https://drive.google.com/file/d/1MJFrOhBUK2J02vR5LLSQkJEFwAx2zd3a/view?usp=drive_link)
  provides a route library suitable for comparing possible events and planned
  rides with known routes.

Use these databases read-only:

- Download a copy before importing.
- Confirm the database format and whether it is stable.
- Inspect the schema and identify stable IDs, timestamps, route IDs, distance,
  ascent, duration, and sensor fields.
- Never open or modify the live database.
- Keep any normalized ride and route summaries separate from the source
  backups; decide their storage format when needed.
- Preserve source database and file hashes so repeated imports can be detected.
- Prefer GPX when both sources describe the same ride or route but differ.

The session database links `sessions.used_bike` to `bikes._id`; bike records
include a name and a weight in kilograms. These are useful for comparing
past rides, but the weight belongs to the current bike record rather than a
per-ride snapshot and the source data may be inaccurate. Do not treat it as
the exact bike or loaded weight on every historical ride.

Database syncing is not guaranteed to be immediate or complete. The
application should expose manual GPX upload and a watched-folder option for
new ride data.

### FIT or TCX conversion

Support these formats only if GPX proves insufficient. FIT may contain power,
heart rate, cadence, and more detailed sensor records. TCX may provide similar
structured workout information.

The useful first implementation is to normalize every supported format into a
small set of ride and sample fields:

- timestamp
- distance
- elevation
- heart rate
- cadence
- power
- speed
- longitude and latitude

## Google Calendar options

The app can manually sync active-plan weekly, ride, and commute targets to the
existing `Cycle Training` Google Tasks list. They are scheduled on the last
day of their reminder window. Notes distinguish that window from the full
ride-matching week and include normal and long commute counts and distances.
The daily sync can complete met tasks and create Calendar events for rides.

### `.ics` import or subscription

Create an `.ics` file or calendar feed containing, for example:

- Weekly total goal
- Long ride window
- Second ride window
- Commute window
- Optional rest or taper week
- Event date

Google Calendar can import an `.ics` file from the laptop without hosting it
online. This is a one-off copy: later plan changes do not update the imported
events, and repeated imports can create duplicates.

Alternatively, Google Calendar can subscribe to a feed at a URL accessible to
Google. This requires hosting the feed online and is a good fit for read-only
generated goals without a Google OAuth integration.

Advantages:

- Simple export
- No Google account permissions in the application
- Revised plans can update a hosted feed

Limitations:

- Access and refresh behavior depend on the calendar client.
- Google Calendar subscription may not update immediately.
- Anyone with access to a secret feed URL may be able to read it; ordinary
  interactive login cannot be assumed to work for Google's fetch.

### Google Calendar API: completed rides

The application can run on a laptop and create completed-ride events directly
in Google Calendar using OAuth. It needs internet access while syncing, but
does not need an always-on server. A dedicated training calendar can keep
rides separate from personal events.

Advantages:

- Create a past event when a new ride is detected, without changing it later.
- Keep target progress and completion in Google Tasks.
- No hosted calendar feed is required.

Limitations:

- Requires Google account consent, OAuth configuration, and secure local
  storage of authorization tokens.
- Sync must avoid duplicates and must not overwrite manually edited events.
- Public hosting would add authentication and security responsibilities.

#### Sync design

- Save the chosen calendar ID and a mapping from each verified ride identity
  to its Google event ID in private sync state.
- Mark application-created events with app-specific metadata so they can be
  identified and mappings recovered if local state is lost.
- Create events for newly detected rides only; never update existing ride
  events as task progress changes. Preserve unrelated events and report
  failures explicitly.
- Handle uncertain identities and deleted events explicitly rather than
  silently creating duplicates or recreating a deliberately deleted event.
- Back up calendar mappings and store OAuth tokens separately and securely.

## Plan and ride data model

A plan revision should include the original target and the following data:

```text
Plan
  id
  name
  event date
  target distance
  selected bike
  status (draft or active; at most one active plan)
  created from revision

PlanRevision
  id
  plan id
  created at
  reason
  source ride date range

PlannedWeek
  id
  revision id
  week number
  start date
  end date
  planned distance
  planned ride count
  commute distance
  long ride distance
  second ride distance
  reduced / rest
  commuting

Ride
  id
  source file
  file hash
  start date
  duration
  distance
  ascent
  recorded bike reference
  average speed
  moving time

Measurement
  id
  date
  type
  value
  unit
```

The application should show whether a ride was imported, linked to a plan week,
and included in an adaptive revision.

## Analytics to recreate

Start with a small set of reliable views:

- Actual and planned weekly mileage
- Rolling four-week mileage
- Completed percentage of the event plan
- Actual ascent
- Average ride distance
- Ride count
- Climbing speed or ascent per hour
- Weight trend
- Longest ride trend

Avoid turning single ride values into overconfident training recommendations.
Add context, such as weather or perceived effort, before applying health or
fatigue interpretations.

Useful encouragement can be descriptive:

- "Three of four weekly targets have been met."
- "Recent climbing distance is 8% above the previous four-week average."
- "You are 12 km below this week's target."

It should not promise optimal or injury-free training.

## Privacy and security

- Do not send ride data to Strava or an unspecified analytics provider.
- Encrypt hosted database backups when practical.
- Use HTTPS and authentication for public or hosted deployments.
- Keep GPX and database files out of the source repository.
- Add no credentials, API keys, OAuth tokens, or database dumps to Git.
- Provide export and delete controls.
- Retain only the ride fields the application needs.
- Make third-party sync explicitly opt-in.

The application should distinguish its own data from third-party exports:

- BikeComputer session and routes databases remain read-only source history.
- BikeComputer GPX remains an optional source for an activity or route.
- Komoot, Rennrad-News, and MTB-News imports are optional mirrors.
- Google Drive is only a backup or file source.
- Google Calendar receives completed-ride details only when its sync is
  enabled; Google Tasks receives generated plan targets.

## Comparison of approaches

| Approach | Complexity | Privacy | Best use |
| --- | --- | --- | --- |
| Streamlit + BikeComputer backups + YAML plans | Low | High | Single-user private app |
| FastAPI/Django + PostgreSQL | Medium/high | High | Multi-device or future multi-user app |
| Static report + generated files | Low | High | Read-only reporting |
| Read-only BikeComputer database import | Medium | High, with format risk | Existing ride and route history |
| Google Calendar API | Medium | Google account consent required | Laptop-based creation of completed-ride events |
| `.ics` file import | Low | Imported events stored by Google | One-off calendar goals |
| `.ics` calendar feed | Low | Depends on hosting and URL access | Read-only calendar goals |

## Recommended sequence

- [x] Repair the package API and add tests.
- [x] Access the latest named Drive backups and read local copies.
- [x] Import route summaries and route GPX uploads; read session summaries.
- [x] Build the dated Streamlit plan builder and save drafts and an active plan.
- [x] Add configurable ascent targets per Long Ride, Second Ride and Hill Repeat; exclude commute distance from the weekly climb target.
- [x] Manually sync active-plan weekly, long-ride, second-ride and commute
  targets to Google Tasks.
- [x] Make recent rides and planned-versus-actual progress the main screen.
- [x] Suggest a nearby saved route for the next ride target, with confirmation
  of the inferred recent ride-start area.
- [x] Match rides by week and category; complete met tasks on explicit sync.
- [x] Create one Calendar event per new ride without updating existing events.
- [x] Add ride reporting and visualisation before building predictions.
- [x] Add source-validated maximum speed and available heart-rate summaries to ride reporting.
- [x] Add initial route finish-time predictions with close ride matching and
  configurable planned meal stops.
- [x] Match recurring climbs across GPS rides, compare repeated efforts, and
  surface newly encountered climbs for review.
- [ ] Retain route geometry and build a route-specific guide with climb and
  stop locations, reusing the climb matching where useful.
- [ ] Save a bike selection on plans, defaulting new plans to Cannondale, and
  use bike and rider weight as optional analysis and prediction inputs.
- [ ] Verify source semantics/provenance before adding moving-time or power summaries.
- [ ] Add an explicit plan revision workflow as needed.
- [ ] Much later: create attractive maps of training rides and progress
  visualisations suitable for sharing in social media posts, such as charity
  ride updates.
- [ ] Consider activity GPX import, hosting, an API or PostgreSQL only if
  needed after the single-user workflow is proven.
