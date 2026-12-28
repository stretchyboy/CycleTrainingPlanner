# Future Planning and Ride-Tracking Options

## Goal

Replace VeloHero with a private, adaptable system that can:

1. Create a progressive training plan aimed at a target event.
2. Import rides recorded with BikeComputer Pro or supplied as GPX files.
3. Compare completed activity with the plan.
4. Use recent actual rides to revise future training weeks.
5. Display progress, mileage, climbing, and other trends.
6. Publish goal or ride windows to Google Calendar.
7. Keep ride data under the user's control and avoid Strava.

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
- Only one plan can be active and synced to Google Calendar at a time.
  Other plans can be created and edited as drafts.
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
- Google Calendar API sync from the laptop to a dedicated training calendar,
  with `.ics` export as a simpler alternative

This is the best first phase because it can run locally, uses data already
backed up to Google Drive, and does not require another ride account or
sync service.

## Application phases

### Phase 1: Streamlit plan builder

The first UI should let the rider:

1. Select an existing route from the latest available BikeComputer routes
   backup in Google Drive, or upload a route GPX file.
2. Review the route name, distance and ascent where available, and choose
   the date of the target event or ride.
3. Set a plan start date and the existing planner's relevant options:
   current weekly and long-ride distances, weekly and long-ride target
   percentages, rest and taper weeks, plateau, commuting and second rides.
4. Generate, inspect and save a dated weekly plan, including total distance,
   commute, long ride, second ride and reduced weeks. Save multiple drafts
   while keeping at most one plan active.

The route distance and ascent should inform the target; missing or unreliable
route data should be shown clearly rather than guessed. The route choice,
event date and planning settings need to be retained with the saved plan.
Investigate the original planner before exposing each option: for example,
`taperPercentage` is defined but is not currently used by its calculations.
Date handling should cover plans spanning calendar years; the current planner
uses week numbers and a single target year.

### Phase 2: Progress dashboard

The second UI should use the latest available BikeComputer **sessions** backup
from Google Drive to compare completed rides with the saved plan:

- Show the backup's timestamp or freshness information and allow a refresh.
- Match rides to plan weeks by date and show planned versus actual weekly
  distance, ride count and remaining distance.
- Show individual rides and useful trends such as distance and ascent when
  those data are available.
- Distinguish no rides from missing, stale or failed imports; do not imply
  that an unavailable metric is zero.

Dashboard calculations should use saved plan dates and consistent units and
time zones. By default, compare rides with the active plan. Start with
comparison and review, not automatic plan changes.

Future integration: record a completed ride as a past Calendar event with its
actual distance, ascent where available, and contribution to relevant targets.
Use reviewed ride matches to update progress on the app-managed weekly and
ride targets in Google Tasks, completing a task when its target is met, and
update the associated Calendar events. Prevent duplicate ride events and
double-counted rides; surface uncertain matches and incomplete data. Calendar
events have no task-style completion checkbox, so show their progress or
completion in their title or description instead.

### Phase 3: Adaptive planning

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

### Phase 4: Additional historical tracking

Add optional metrics:

- Weekly and rolling mileage
- Elevation gain
- Moving time
- Average and maximum speed
- Average climbing speed
- Ride duration
- Heart rate, if present in GPX extensions
- Power, if present in supported future file formats
- Weight
- Resting pulse or perceived effort, if entered manually

The contents of the session backup and any GPX files should determine what
metrics are available. The app should not invent data that is absent.

### Phase 5: Optional integrations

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

Before implementation, inspect both backups and verify how BikeComputer
updates them: the links might identify files that are updated in place, or
new backups might receive new file IDs. Choose a method that actually finds
the latest available backup; do not assume the linked file is always current.
Check Drive permissions and whether account authorization is needed. The
app should show the source and backup timestamp, offer an explicit refresh,
and report access or import errors. A manually selected backup copy is a
useful fallback if direct Drive access is unavailable.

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

The current app can manually sync active-plan weekly, ride, and commute targets
to the existing `Cycle Training` Google Tasks list. They are scheduled on the
last day of each window, with the full window in their notes. Commute tasks
include normal and long commute counts and distances. Completion and ride
analysis are not yet automated; Calendar events described below are future work.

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

### Google Calendar API: recommended for plan revisions

The application can run on a laptop and push events directly to Google
Calendar using OAuth. It needs internet access while syncing, but does not
need an always-on server. Use a dedicated training calendar so the plan
stays separate from personal events.

Advantages:

- Create, update, and remove individual goal and ride-window events when a
  plan is revised.
- Updates are pushed when the user runs sync rather than waiting for a feed
  refresh.
- No hosted calendar feed is required.

Limitations:

- Requires Google account consent, OAuth configuration, and secure local
  storage of authorization tokens.
- Calendar changes made manually may conflict with the next sync; the app
  should detect conflicts and ask before overwriting them.
- Public hosting would add authentication and security responsibilities.

#### Sync design

- Save the dedicated calendar ID and a mapping from each stable planned
  activity ID to its Google event ID in private sync state. A planned
  activity's ID should persist across revisions when it represents the same
  goal or ride window.
- Sync only the active plan; creating or editing a draft must not change the
  calendar. When activating a different plan, preview and confirm replacement
  of the previous active plan's app-managed events. Preserve the old plan and
  its history, and make any incomplete sync or failure visible rather than
  presenting the switch as complete.
- Mark application-created events with app-specific metadata so they can be
  identified and mappings recovered if local state is lost.
- Preview additions, changes, and removals, then sync only after user
  confirmation. Create new events, update changed events, and remove obsolete
  app-managed events. Preserve unrelated events and report failures explicitly.
- Track the last synced revision and remote event version so manual changes
  can be detected; let the user choose how to resolve conflicts.
- Offer full replacement only as an explicit, confirmed operation. It can list
  and delete the app-managed events in the dedicated calendar and recreate
  them without stored event IDs, but may discard manual edits and trigger
  notifications.
- Back up calendar mappings and store OAuth tokens separately and securely.

## Plan and ride data model

A plan revision should include the original target and the following data:

```text
Plan
  id
  name
  event date
  target distance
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
- Google Calendar receives only generated goals or dates.

## Comparison of approaches

| Approach | Complexity | Privacy | Best use |
| --- | --- | --- | --- |
| Streamlit + BikeComputer backups + YAML plans | Low | High | Single-user private app |
| FastAPI/Django + PostgreSQL | Medium/high | High | Multi-device or future multi-user app |
| Static report + generated files | Low | High | Read-only reporting |
| Read-only BikeComputer database import | Medium | High, with format risk | Existing ride and route history |
| Google Calendar API | Medium | Google account consent required | Laptop-based sync of plan revisions |
| `.ics` file import | Low | Imported events stored by Google | One-off calendar goals |
| `.ics` calendar feed | Low | Depends on hosting and URL access | Read-only calendar goals |

## Recommended sequence

1. Repair the package API and add tests.
2. Verify Drive access and inspect copies of both BikeComputer backups,
   including how to identify the latest backup.
3. Build the route backup importer and route GPX upload.
4. Build the Streamlit plan builder, handle event dates across years, and
   persist generated plans.
5. Import the sessions backup and build the planned-versus-actual progress
   dashboard.
6. Add additional reliable analytics as the data supports them.
7. Add an explicit plan revision workflow.
8. Add a dedicated Google Calendar integration with event mappings and
   revision-aware sync; offer `.ics` export as a simpler alternative.
9. Consider GPX activity import and hosted deployment if needed.
10. Consider an API or PostgreSQL migration only after the single-user workflow
    is proven.
