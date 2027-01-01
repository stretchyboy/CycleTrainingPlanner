import json
import os
import sqlite3
import webbrowser
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path

import gpxpy
import streamlit as st
import yaml
from google.auth.exceptions import GoogleAuthError
from googleapiclient.errors import HttpError

from cycle_training_planner import Plan
from cycle_training_planner.dashboard import (
    _route_recorded_features, _show_route_climb_names, _show_route_profile,
    show_compare_climbs_page, show_dashboard, show_recent_climbs_page, show_route_suggestions_page,
    show_target_event_page,
)
from cycle_training_planner.drive import drive_service, refresh_routes_backup, refresh_sessions_backup, tasks_service
from cycle_training_planner.plan_builder import (
    DEFAULT_PRE_EVENT_DISTANCE, FRACTIONAL_SETTINGS, build_plan,
)
from cycle_training_planner.prediction import (
    DEFAULT_LUNCH_STOP_MINUTES, DEFAULT_SLOWDOWN_PERCENT,
)
from cycle_training_planner.routes import (
    Route, Session, combine_sessions, overlapping_sessions, route_and_track_from_gpx,
    routes_from_backup, sessions_from_backup,
)
from cycle_training_planner.sessions import recent_weekly_distance
from cycle_training_planner.storage import list_plans, load_plan, save_plan
from cycle_training_planner.tasks import (
    inspect_task_duplicates, planned_tasks, repair_task_duplicates, sync_tasks,
)


DATA_DIR = Path(
    os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))
) / "cycle-training-planner"
PLANS_DIR = Path(os.environ.get("CYCLE_PLANNER_PLANS_DIR", Path(__file__).parent / "plans"))


def parse_weeks(value):
    if not value.strip():
        return []
    try:
        return sorted(set(int(part.strip()) for part in value.split(",")))
    except ValueError as exc:
        raise ValueError("Week lists must contain comma-separated whole numbers.") from exc


def _show_plan_table(weeks):
    st.dataframe(
        weeks,
        alt="Weekly training plan with distances, commutes, and per-ride ascent targets.",
        hide_index=True,
        column_order=(
            "week", "start", "end", "distance_km", "commute_km",
            "long_commute_count", "long_ride_km", "long_ride_ascent_m",
            "second_ride_km", "second_ride_ascent_m",
            "hill_repeat_ascent_m", "weekly_ascent_target_m",
            "other_riding_km", "reduced",
        ),
        column_config={
            "long_commute_count": "Long commutes",
            "other_riding_km": "Other riding (km)",
            "second_ride_ascent_m": st.column_config.NumberColumn(
                "Second ride ascent (m)",
                format="%.0f",
                help="Second-ride ascent target, scaled by the configured climb target percentage.",
            ),
            "weekly_ascent_target_m": st.column_config.NumberColumn(
                "Weekly ascent target (m)",
                format="%.0f",
                help="Sum of the Long Ride, Second Ride, and Hill Repeat ascent targets.",
            ),
            "long_ride_ascent_m": st.column_config.NumberColumn(
                "Long ride ascent (m)",
                format="%.0f",
                help="Long-ride ascent target, scaled by the configured climb target percentage.",
            ),
            "hill_repeat_ascent_m": st.column_config.NumberColumn(
                "Hill Repeat ascent (m)",
                format="%.0f",
                help="Hill Repeat ascent target, scaled by the configured climb target percentage.",
            ),
        },
    )


def toggle_session(selection_key, widget_key, session_id):
    selected = set(st.session_state[selection_key])
    if st.session_state[widget_key]:
        selected.add(session_id)
    else:
        selected.discard(session_id)
    st.session_state[selection_key] = sorted(selected)


def clear_sessions(selection_key, widget_prefix):
    st.session_state[selection_key] = []
    for key in st.session_state:
        if key.startswith(widget_prefix):
            st.session_state[key] = False


def apply_recent_average(widget_key, message_key):
    try:
        backup = DATA_DIR / "backuped_sessions.db"
        if not backup.is_file():
            raise FileNotFoundError("Refresh the sessions backup from Google Drive first.")
        average, count, start, end = recent_weekly_distance(backup)
        st.session_state[widget_key] = round(average, 1)
        st.session_state[message_key] = (
            "success",
            f"Applied {average:.1f} km/week from {count} sessions ({start} to {end}).",
        )
    except (OSError, sqlite3.Error, ValueError) as exc:
        st.session_state[message_key] = ("error", str(exc))


st.set_page_config(page_title="Cycle Training Planner", layout="wide")
st.title("Cycle Training Planner")
st.caption("Review rides, climbs, route ideas and event estimates, or create a training plan.")

try:
    plans = list_plans(PLANS_DIR)
except (OSError, ValueError, yaml.YAMLError) as exc:
    st.error(f"Could not read the plan files: {exc}")
    st.stop()

active_plan_row = next((row for row in plans if row[2] == "active"), None)
active_plan_id = active_plan_row[0] if active_plan_row else None
if (
    active_plan_id is not None
    and "loaded_plan" not in st.session_state
    and not st.session_state.get("new_draft_mode")
):
    try:
        name, status, payload = load_plan(PLANS_DIR, active_plan_id)
        st.session_state["loaded_plan"] = {
            "id": active_plan_id, "name": name, "status": status, "payload": payload
        }
    except (OSError, ValueError, yaml.YAMLError) as exc:
        st.error(f"Could not load the active plan for editing: {exc}")

with st.sidebar:
    st.header("Saved plans")
    if plans:
        plan_ids = [row[0] for row in plans]
        labels = {row[0]: f"{row[1]} — {row[2]} (#{row[0]})" for row in plans}
        default_plan_id = active_plan_id or plan_ids[0]
        selected_plan = st.selectbox(
            "Choose a plan",
            plan_ids,
            index=plan_ids.index(default_plan_id),
            format_func=labels.get,
        )
        if active_plan_id:
            st.caption("The active plan is selected by default. Choose a draft to edit another plan.")
        if st.button("Load for editing"):
            name, status, payload = load_plan(PLANS_DIR, selected_plan)
            st.session_state["loaded_plan"] = {
                "id": selected_plan, "name": name, "status": status, "payload": payload
            }
            st.session_state["new_draft_mode"] = False
            st.session_state["form_version"] = st.session_state.get("form_version", 0) + 1
            st.session_state.pop("pending_plan", None)
            st.rerun()
    else:
        st.info("No saved plans yet.")
    if st.button("New draft"):
        st.session_state.pop("loaded_plan", None)
        st.session_state.pop("pending_plan", None)
        st.session_state["new_draft_mode"] = True
        st.session_state["form_version"] = st.session_state.get("form_version", 0) + 1
        st.rerun()
    with st.expander("Google connection"):
        st.caption("One Desktop OAuth client JSON is used for Drive, Tasks and Calendar.")
        credentials_file = st.file_uploader(
            "Google Desktop OAuth credentials JSON", type=["json"], key="google_credentials_file",
            help="Choose the JSON file downloaded for your Google Desktop app OAuth client.",
        )
        st.caption("Each service may request separate authorization. Saved tokens can be used without the JSON.")
    st.caption(f"Plan configurations: {PLANS_DIR}")
    st.caption(f"Cached backups and authorization: {DATA_DIR}")

credentials_json = credentials_file.getvalue() if credentials_file else None
(
    recent_rides_tab, recent_climbs_tab, compare_climbs_tab,
    suggest_ride_tab, target_event_tab, plan_tab,
) = st.tabs(
    [
        "Recent rides", "Recent climbs", "Compare climbs",
        "Suggest a ride", "Target event", "Training plan",
    ],
    on_change="rerun",
    key="planner_tabs",
)
if recent_rides_tab.open:
    with recent_rides_tab:
        show_dashboard(DATA_DIR, PLANS_DIR, plans, credentials_json)
if recent_climbs_tab.open:
    with recent_climbs_tab:
        show_recent_climbs_page(DATA_DIR)
if compare_climbs_tab.open:
    with compare_climbs_tab:
        show_compare_climbs_page(DATA_DIR)
if suggest_ride_tab.open:
    with suggest_ride_tab:
        show_route_suggestions_page(DATA_DIR, PLANS_DIR, plans)
if target_event_tab.open:
    with target_event_tab:
        show_target_event_page(DATA_DIR, PLANS_DIR, plans)

with plan_tab:
    loaded = st.session_state.get("loaded_plan")
    previous = loaded["payload"] if loaded else {}
    defaults = previous.get("settings", {})
    saved_route = previous.get("route")
    version = st.session_state.get("form_version", 0)
    if loaded:
        if loaded["status"] == "active":
            st.info(
                f"You are editing the active plan: **{loaded['name']}**. "
                "Choose “Save changes to active plan” to keep this same plan active, or "
                "“Save as draft copy” to leave it unchanged. Google Tasks are only synced "
                "after saving."
            )
        else:
            st.info(
                f"You are editing the saved {loaded['status']}: **{loaded['name']}**. "
                "The active plan stays unchanged unless you choose “Set as active plan”."
            )
    elif st.session_state.get("new_draft_mode") and active_plan_id is not None:
        st.info("You are creating a new draft. The active plan below is shown for reference and will not be changed.")
    st.header("1. Choose an event route")
    source_options = ["Google Drive routes backup", "Google Drive sessions backup", "Upload route GPX"]
    if saved_route:
        source_options.insert(0, "Saved route")
    source = st.radio("Route source", source_options, horizontal=True, key=f"route_source_{version}")
    route = None
    route_data = None
    selected_sessions = []

    if source in ("Google Drive routes backup", "Google Drive sessions backup"):
        is_sessions = source == "Google Drive sessions backup"
        kind = "sessions" if is_sessions else "routes"
        backup_name = "backuped_sessions.db" if is_sessions else "backup_routes.db"
        refresh_backup = refresh_sessions_backup if is_sessions else refresh_routes_backup
        read_backup = sessions_from_backup if is_sessions else routes_from_backup
        st.caption(
            f"Refresh reads the latest backup named {backup_name}. Google sign-in opens "
            "on the computer running Streamlit; this flow is for local use."
        )
        if is_sessions:
            st.caption("Select one or more recorded sessions to use as the event target.")
        token_file = DATA_DIR / "drive-token.json"
        if st.button(f"Refresh {kind} from Google Drive"):
            if credentials_json is None and not token_file.exists():
                st.error("Choose your Google desktop OAuth credentials JSON file in Google connection.")
            else:
                try:
                    with st.spinner(f"Checking Google Drive and refreshing the {kind} backup..."):
                        service = drive_service(credentials_json, DATA_DIR)
                        _, metadata, changed = refresh_backup(service, DATA_DIR)
                    st.success(
                        f"{'Downloaded' if changed else 'Already up to date'}; "
                        f"Drive modified time: {metadata['modifiedTime']}"
                    )
                except (OSError, ValueError, sqlite3.Error, GoogleAuthError, HttpError, webbrowser.Error) as exc:
                    st.error(f"Could not refresh the {kind} backup: {exc}")
        if token_file.exists() and st.button("Forget Google Drive authorization"):
            try:
                token_file.unlink()
                st.success("Local token removed. Revoke access in your Google account to fully disconnect.")
            except OSError as exc:
                st.error(f"Could not remove Google Drive authorization: {exc}")
        backup = DATA_DIR / backup_name
        if backup.exists():
            try:
                metadata_file = DATA_DIR / f"{kind}-backup.json"
                if metadata_file.exists():
                    metadata = json.loads(metadata_file.read_text())
                    st.caption(f"Cached backup modified in Drive: {metadata['modifiedTime']}")
                options = read_backup(backup)
                if options:
                    if is_sessions:
                        selection_key = f"selected_sessions_{version}"
                        widget_prefix = f"session_pick_{version}_"
                        if selection_key not in st.session_state:
                            saved_sessions = saved_route.get("sessions", []) if saved_route else []
                            saved_ids = [item["source_id"] for item in saved_sessions]
                            if not saved_ids and saved_route and saved_route["source"] == "BikeComputer sessions backup":
                                saved_ids = [saved_route["source_id"]] if saved_route.get("source_id") else []
                            st.session_state[selection_key] = saved_ids
                        selected_ids = st.session_state[selection_key]
                        st.caption(f"{len(selected_ids)} session(s) selected.")
                        if selected_ids:
                            st.button(
                                "Clear selected sessions", on_click=clear_sessions,
                                args=(selection_key, widget_prefix),
                            )
                    search = st.text_input(f"Search {kind}", key=f"{kind}_search_{version}")
                    matches = [item for item in options if search.strip().casefold() in item.name.casefold()]
                    if matches:
                        if is_sessions and len(matches) > 100:
                            page_count = (len(matches) + 99) // 100
                            page = st.number_input(
                                f"Sessions page (of {page_count})",
                                min_value=1, max_value=page_count, value=1, step=1,
                            )
                            matches = matches[(page - 1) * 100:page * 100]
                        with st.container(height=300):
                            if is_sessions:
                                for item in matches:
                                    widget_key = f"{widget_prefix}{item.source_id}"
                                    st.checkbox(
                                        f"{item.name} — {item.distance_km:.1f} km (#{item.source_id})",
                                        value=item.source_id in selected_ids, key=widget_key,
                                        on_change=toggle_session,
                                        args=(selection_key, widget_key, item.source_id),
                                    )
                            else:
                                route = st.radio(
                                    "Route", matches,
                                    format_func=lambda item: f"{item.name} — {item.distance_km:.1f} km (#{item.source_id})",
                                    key=f"backup_{kind}_{version}",
                                )
                    else:
                        st.info(f"No {kind} match your search.")
                    if is_sessions and selected_ids:
                        selected_sessions = [item for item in options if item.source_id in selected_ids]
                        if len(selected_sessions) != len(selected_ids):
                            st.warning("Some selected sessions are missing from the backup. Clear the selection and choose again.")
                            selected_sessions = []
                        else:
                            route_data = combine_sessions(selected_sessions)
                            route = Route(**{key: route_data[key] for key in (
                                "name", "distance_km", "ascent_m", "source", "source_id"
                            )})
                else:
                    st.warning(f"The backup has no {kind} with a positive distance.")
            except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                st.error(f"Could not read the cached {kind} backup: {exc}")
        else:
            st.info(f"Refresh the {kind} backup, or upload a GPX file.")
    elif source == "Upload route GPX":
        upload = st.file_uploader("Route GPX", type=["gpx"], key=f"gpx_{version}")
        if upload is not None:
            try:
                route, track = route_and_track_from_gpx(upload, upload.name)
                route_data = {**asdict(route), "track": track}
                if not track:
                    st.warning("The GPX segments are disconnected, so no route line will be exported.")
            except (ValueError, gpxpy.gpx.GPXException) as exc:
                st.error(f"Could not read the GPX route: {exc}")
    elif saved_route:
        route = Route(
            name=saved_route["name"], distance_km=saved_route["distance_km"],
            ascent_m=saved_route["ascent_m"], source=saved_route["source"],
            source_id=saved_route.get("source_id"),
        )
        route_data = saved_route
        selected_sessions = [Session(**item) for item in saved_route.get("sessions", [])]

    if route:
        if selected_sessions:
            st.write("**Selected sessions**")
            for session in selected_sessions:
                st.write(f"- {session.name} — {session.distance_km:.1f} km (#{session.source_id})")
            if len(selected_sessions) > 1:
                for first, second in overlapping_sessions(selected_sessions):
                    st.warning(f"Possible overlap: {first.name} (#{first.source_id}) and {second.name} (#{second.source_id}). Distances are added without removing overlap.")
                if any(session.start_ms is None or session.elapsed_ms is None for session in selected_sessions):
                    st.warning("Overlap cannot be checked for sessions with missing start or elapsed time.")
        if route.ascent_m is not None:
            ascent_label = f"{route.ascent_m:.0f} m"
        elif selected_sessions and len(selected_sessions) > 1:
            ascent_label = "incomplete (one or more sessions have no recorded ascent)"
        else:
            ascent_label = "not available"
        st.write(f"**{route.name}** · {route.distance_km:.1f} km · ascent: {ascent_label}")
        if plan_tab.open and route.source in ("BikeComputer routes backup", "BikeComputer sessions backup"):
            with st.expander("Name climbs on this route", on_change="rerun") as climb_editor:
                if climb_editor.open:
                    if route.source == "BikeComputer routes backup" and route.source_id:
                        _show_route_profile(DATA_DIR, route, set(), "editing")
                    elif selected_sessions:
                        try:
                            _, climbs, _ = _route_recorded_features(
                                DATA_DIR, [asdict(item) for item in selected_sessions],
                            )
                            if climbs:
                                _show_route_climb_names(DATA_DIR, route, climbs, "editing_sessions")
                            else:
                                st.info("No climbs were found in the selected rides.")
                        except (OSError, ValueError, sqlite3.Error) as exc:
                            st.error(f"Could not load climbs from the selected rides: {exc}")
    st.header("2. Plan settings")
    st.caption(
        "Distances are in kilometres. The target-event estimate is in the Target event tab; "
        "the existing planner's reduced-week calculations are retained."
    )
    st.caption(
        "If the plan starts without commuting, the starting weekly distance is treated as "
        "other riding and the standard commute is added when commuting resumes. "
        "The first no-commute week after a commuting week pauses progression."
    )
    today = date.today()
    default_plan = Plan()


    def default(key):
        return defaults.get(key, getattr(default_plan, key))


    def number(label, key, minimum=0, maximum=None, step=1):
        fractional = key in FRACTIONAL_SETTINGS
        return st.number_input(
            label, min_value=float(minimum) if fractional else minimum, max_value=maximum,
            value=float(default(key)) if fractional else default(key),
            step=float(step) if fractional else step, key=f"{key}_{version}",
        )


    with st.form("plan_settings"):
        name = st.text_input("Plan name", value=defaults.get("planName", "Training plan"), key=f"name_{version}")
        first, second = st.columns(2)
        with first:
            start = st.date_input(
                "Plan start date",
                value=date.fromisoformat(defaults["start_date"]) if "start_date" in defaults else today,
                key=f"start_{version}",
            )
        with second:
            event = st.date_input(
                "Event date",
                value=date.fromisoformat(defaults["event_date"]) if "event_date" in defaults else today + timedelta(weeks=16),
                key=f"event_{version}",
            )
        settings = {}
        with st.expander("Current fitness and ride targets", expanded=True):
            st.caption(
                "The 28-day average uses cached sessions, including today. "
                "Refresh the sessions backup first; all recorded activities are included."
            )
            session_metadata = DATA_DIR / "sessions-backup.json"
            if session_metadata.is_file():
                try:
                    modified = json.loads(session_metadata.read_text())["modifiedTime"]
                    st.caption(f"Sessions backup modified in Google Drive: {modified}")
                except (OSError, ValueError, KeyError) as exc:
                    st.warning(f"Could not read the sessions backup timestamp: {exc}")
            elif (DATA_DIR / "backuped_sessions.db").is_file():
                st.warning("The cached sessions backup has no timestamp; its freshness is unknown.")
            st.form_submit_button(
                "Use average from last 4 weeks", on_click=apply_recent_average,
                args=(f"currentWeeklyDistance_{version}", f"average_message_{version}"),
            )
            average_message = st.session_state.get(f"average_message_{version}")
            if average_message:
                if average_message[0] == "error":
                    st.error(average_message[1])
                else:
                    st.success(average_message[1])
            left, right = st.columns(2)
            with left:
                settings["currentWeeklyDistance"] = number("Current weekly distance (km)", "currentWeeklyDistance")
                settings["currentLRDistance"] = number("Current long ride distance (km)", "currentLRDistance")
                settings["targetWeekPercentage"] = number("Target week (% of event distance)", "targetWeekPercentage")
                settings["targetRidePercentage"] = number("Maximum long ride (% of event distance)", "targetRidePercentage")
                settings["ascentPercentage"] = number(
                    "Climb target (% of each task's route-based ascent)", "ascentPercentage"
                )
            with right:
                settings["secondRidePercentageOfL"] = number("Second ride (% of long ride)", "secondRidePercentageOfL")
                settings["minSecondRide"] = number("Minimum second ride (km)", "minSecondRide")
                settings["week1Step"] = st.checkbox("Progress in the first week", value=default("week1Step"), key=f"week1_{version}")
                settings["stepAfterRest"] = st.checkbox("Progress immediately after a rest week", value=default("stepAfterRest"), key=f"after_rest_{version}")
        with st.expander("Rest, plateau and taper"):
            left, right = st.columns(2)
            with left:
                settings["restCycleWeeks"] = number("Rest cycle (weeks)", "restCycleWeeks", minimum=1)
                settings["restPercentage"] = number("Reduced week distance (%)", "restPercentage")
                settings["plateauWeeks"] = number("Plateau weeks", "plateauWeeks")
                settings["taperWeeks"] = number("Taper weeks", "taperWeeks")
                settings["preEventDistance"] = st.number_input(
                    "Most riding in the 7 days before the event (km)",
                    min_value=0.0,
                    value=float(defaults.get("preEventDistance", DEFAULT_PRE_EVENT_DISTANCE)),
                    step=5.0,
                    key=f"preEventDistance_{version}",
                    help=(
                        "Each of the last two plan weeks is limited to this distance, with no "
                        "long ride if the week would otherwise exceed it."
                    ),
                )
            with right:
                rest_text = st.text_input(
                    "Explicit rest weeks (optional, comma-separated)",
                    value=", ".join(map(str, default("restWeeks"))), key=f"rest_weeks_{version}",
                    help="Plan-relative week numbers; overrides the rest cycle.",
                )
                st.caption("The existing planner applies the reduced-week percentage to taper weeks too.")
        with st.expander("Route prediction stops and pace"):
            settings["lunchStopMinutes"] = st.number_input(
                "Lunch stop length (minutes)",
                min_value=0,
                value=defaults.get("lunchStopMinutes", DEFAULT_LUNCH_STOP_MINUTES),
                step=5,
                key=f"lunchStopMinutes_{version}",
                help=(
                    "Applies to the planned lunch around 80 km. The additional meal stop "
                    "around 160 km remains 30 minutes."
                ),
            )
            settings["slowdownPercent"] = st.number_input(
                "Slowdown per 10 km after 100 km (%)",
                min_value=0.0,
                value=float(defaults.get("slowdownPercent", DEFAULT_SLOWDOWN_PERCENT)),
                step=0.1,
                key=f"slowdownPercent_{version}",
                help=(
                    "Reduces the predicted moving speed on long rides, up to 20% in total. "
                    "Set to 0 to turn off."
                ),
            )
            st.caption("The default lunch is 30 minutes; increase it for rides with a longer café stop.")
        with st.expander("Commuting"):
            left, right = st.columns(2)
            with left:
                settings["commutesPerWeek"] = number("Commutes per week", "commutesPerWeek")
                settings["commutesPerRestWeek"] = number("Commutes per reduced week", "commutesPerRestWeek")
                settings["maxLongCommutes"] = number("Maximum long commutes", "maxLongCommutes")
            with right:
                settings["currentStandardCommute"] = number("Standard commute distance (km)", "currentStandardCommute")
                settings["longCommute"] = number("Long commute distance (km)", "longCommute")
                no_commute_text = st.text_input(
                    "No-commute weeks (optional, comma-separated)",
                    value=", ".join(map(str, default("nonCommuteWeeks"))), key=f"no_commute_{version}",
                    help="Plan-relative week numbers.",
                )
        generate = st.form_submit_button("Generate plan")

    if generate:
        try:
            if route is None:
                raise ValueError("Choose a route before generating a plan.")
            if not name.strip():
                raise ValueError("Enter a plan name.")
            settings.update(
                planName=name.strip(), start_date=start.isoformat(), event_date=event.isoformat(),
                restWeeks=parse_weeks(rest_text), nonCommuteWeeks=parse_weeks(no_commute_text),
            )
            route_data = route_data if route_data is not None else asdict(route)
            weeks = build_plan(settings, route_data)
            st.session_state["pending_plan"] = {
                "settings": settings, "route": route_data, "weeks": weeks,
                "plan_id": loaded["id"] if loaded else None,
            }
        except ValueError as exc:
            st.error(str(exc))

    pending = st.session_state.get("pending_plan")
    if pending:
        st.header("3. Review and save")
        st.caption("This review uses the last generated settings. Generate again after changing them.")
        target_ascent = pending["route"]["ascent_m"]
        ascent_label = f"{target_ascent:.0f} m" if target_ascent is not None else "not available"
        st.write(
            f"**{pending['settings']['planName']}** · Event: {pending['settings']['event_date']} · "
            f"Route: {pending['route']['name']} · Target ascent: {ascent_label}"
        )
        _show_plan_table(pending["weeks"])
        st.caption(
            "Each non-commute riding task gets an ascent target from its own planned distance and "
            "the event route's ascent per kilometre, scaled by the climb target percentage. Weekly "
            "ascent is the sum of those targets; commutes are assumed flat. Unassigned distance is "
            "context only for Hill Repeats."
        )
        active_plan = next((row for row in plans if row[2] == "active"), None)
        replacing = active_plan and active_plan[0] != pending["plan_id"]
        confirmed = True
        if replacing:
            confirmed = st.checkbox(
                f"Replace the active plan “{active_plan[1]}” (it will become a draft)",
                key="confirm_active_replacement",
            )
        draft_col, active_col = st.columns(2)
        with draft_col:
            save_draft_label = (
                "Save as draft copy" if loaded and loaded["status"] == "active" else "Save draft"
            )
            save_draft = st.button(save_draft_label)
        with active_col:
            save_active_label = (
                "Save changes to active plan"
                if loaded and loaded["status"] == "active"
                else "Set as active plan"
            )
            save_active = st.button(save_active_label, disabled=not confirmed)
        if save_draft or save_active:
            try:
                payload = {key: pending[key] for key in ("settings", "route", "weeks")}
                plan_id = save_plan(
                    PLANS_DIR, pending["settings"]["planName"], payload,
                    active=save_active, plan_id=pending["plan_id"],
                )
                st.session_state["loaded_plan"] = {
                    "id": plan_id, "name": pending["settings"]["planName"],
                    "status": "active" if save_active else "draft", "payload": payload,
                }
                st.session_state["new_draft_mode"] = False
                plans = list_plans(PLANS_DIR)
                active_plan_row = next((row for row in plans if row[2] == "active"), None)
                active_plan_id = active_plan_row[0] if active_plan_row else None
                st.session_state.pop("pending_plan")
                st.success("Plan saved." if save_draft else "Active plan saved. Sync its targets to Google Tasks when ready.")
            except (OSError, ValueError, yaml.YAMLError) as exc:
                st.error(f"Could not save the plan: {exc}")

    display_plan = st.session_state.get("loaded_plan")
    if not pending and not st.session_state.get("pending_plan"):
        if display_plan is None:
            if active_plan_id is not None:
                try:
                    name, status, payload = load_plan(PLANS_DIR, active_plan_id)
                    display_plan = {
                        "id": active_plan_id, "name": name, "status": status, "payload": payload
                    }
                except (OSError, ValueError, yaml.YAMLError) as exc:
                    st.error(f"Could not load the active plan: {exc}")
        if display_plan is not None:
            try:
                payload = display_plan["payload"]
                weeks = payload.get("weeks") or build_plan(payload["settings"], payload["route"])
                route = payload["route"]
                target_ascent = route["ascent_m"]
                ascent_label = f"{target_ascent:.0f} m" if target_ascent is not None else "not available"
                heading = "Active plan" if display_plan["status"] == "active" else "Loaded draft"
                if st.session_state.get("new_draft_mode") and display_plan["status"] == "active":
                    heading = "Active plan (reference)"
                st.header(heading)
                st.write(
                    f"**{display_plan['name']}** · Event: {payload['settings']['event_date']} · "
                    f"Route: {route['name']} · Target ascent: {ascent_label}"
                )
                _show_plan_table(weeks)
            except (KeyError, TypeError, ValueError) as exc:
                st.error(f"Could not display the saved plan: {exc}")

    pending_unsaved = st.session_state.get("pending_plan")
    loaded_plan = st.session_state.get("loaded_plan")
    sync_plan_is_active = (
        not pending_unsaved
        and active_plan_id is not None
        and loaded_plan is not None
        and loaded_plan["id"] == active_plan_id
        and loaded_plan["status"] == "active"
    )
    if sync_plan_is_active:
        try:
            active_payload = loaded_plan["payload"]
            weeks = build_plan(active_payload["settings"], active_payload["route"])
            targets = planned_tasks(
                active_plan_id, active_payload["settings"]["planName"], weeks
            )
        except (KeyError, TypeError, ValueError) as exc:
            targets = {}
            st.error(f"Could not prepare active-plan Google Tasks: {exc}")
        st.header("Sync the active plan")
        st.caption(
            "This plan is active. Create or update its weekly total, long-ride, second-ride, "
            "commute and Hill Repeat targets in Google Tasks. Existing completion status is preserved."
        )
        if st.button("Sync active plan to Google Tasks", disabled=not targets):
            try:
                service = tasks_service(credentials_json, DATA_DIR)
                created, updated, stale = sync_tasks(service, DATA_DIR, targets)
                st.success(f"Google Tasks synced: {created} created, {updated} updated.")
                if stale:
                    st.warning(
                        f"{stale} previously synced target(s) are not in the active plan. "
                        "They were not deleted; review them in Google Tasks."
                    )
            except (OSError, ValueError, GoogleAuthError, HttpError, webbrowser.Error) as exc:
                st.error(f"Could not sync Google Tasks: {exc}. Some targets may already have been synced.")
        review_key = "task_duplicate_review"
        review = st.session_state.get(review_key)
        if review and review["active_plan_id"] != active_plan_id:
            st.session_state.pop(review_key, None)
            review = None
        with st.expander("Review duplicate Google Tasks"):
            st.caption(
                "This check only reads Google Tasks. Repair keeps completed tasks, removes only "
                "unfinished duplicates after confirmation, and syncs the kept tasks to this active plan. "
                "Do not edit your Google Tasks while repair is running."
            )
            if st.button("Scan active plan for duplicates", disabled=not targets):
                st.session_state.pop(review_key, None)
                try:
                    service = tasks_service(credentials_json, DATA_DIR)
                    groups, snapshots = inspect_task_duplicates(service, DATA_DIR, targets)
                    st.session_state[review_key] = {
                        "active_plan_id": active_plan_id,
                        "groups": groups,
                        "snapshots": snapshots,
                    }
                    st.session_state["confirm_duplicate_task_repair"] = False
                except (OSError, ValueError, GoogleAuthError, HttpError, webbrowser.Error) as exc:
                    st.error(f"Could not inspect Google Tasks: {exc}")

            review = st.session_state.get(review_key)
            if review and review["active_plan_id"] == active_plan_id:
                groups = review["groups"]
                if not groups:
                    st.success("No duplicate tasks were found for this active plan.")
                else:
                    rows = [
                        {
                            "Target": group["title"],
                            "Task ID": task["id"],
                            "Task title": task["title"],
                            "Notes": task["notes"],
                            "Status": task["status"],
                            "Due": task["due"],
                            "Active plan mapping": task["active_mapped"],
                            "Other saved mapping": task["mapped"] and not task["active_mapped"],
                            "Plan marker": task["marker"],
                        }
                        for group in groups
                        for task in group["tasks"]
                    ]
                    st.warning(
                        f"Found duplicates for {len(groups)} active-plan target(s). "
                        "Nothing has been changed yet."
                    )
                    st.dataframe(
                        rows,
                        alt="Duplicate Google Tasks and their completion status.",
                        hide_index=True,
                    )
                    keep_ids = {}
                    blocked = False
                    for index, group in enumerate(groups):
                        task_labels = {
                            task["id"]: (
                                f"{task['id']} — {task['status']} — "
                                f"{task['due'] or 'no due date'}"
                                f"{' — active plan mapping' if task['active_mapped'] else ''}"
                                f"{' — other saved mapping' if task['mapped'] and not task['active_mapped'] else ''}"
                            )
                            for task in group["tasks"]
                        }
                        if group["completed_count"] > 1:
                            st.error(
                                f"{group['title']}: multiple copies are completed. "
                                "Repair will not delete a completed task; resolve this target manually."
                            )
                            blocked = True
                            continue
                        if group["completed_count"] == 1:
                            keep_id = next(
                                task["id"] for task in group["tasks"]
                                if task["status"] == "completed"
                            )
                            st.caption(f"{group['title']}: keeping completed task {keep_id}.")
                        else:
                            options = [task["id"] for task in group["tasks"]]
                            recommendation = group["recommended_keep_id"]
                            if recommendation is None:
                                options.insert(0, "")
                                task_labels[""] = "Choose which task to keep"
                            keep_id = st.selectbox(
                                f"Keep for {group['title']}",
                                options,
                                index=options.index(recommendation) if recommendation else 0,
                                format_func=task_labels.get,
                                key=f"duplicate_task_keep_{group['identity'].replace('|', '_')}",
                            )
                            if not keep_id:
                                blocked = True
                        if keep_id:
                            keep_ids[group["identity"]] = keep_id

                    if not blocked and len(keep_ids) == len(groups):
                        to_delete = sum(
                            len(group["tasks"]) - 1
                            for group in groups
                        )
                        confirmed = st.checkbox(
                            f"I reviewed the list. Delete the {to_delete} unfinished duplicate task(s), "
                            "keep completed tasks, and sync the kept tasks to this active plan.",
                            key="confirm_duplicate_task_repair",
                        )
                        if st.button(
                            "Repair duplicates and sync active plan",
                            disabled=not confirmed,
                        ):
                            try:
                                service = tasks_service(credentials_json, DATA_DIR)
                                deleted, created, updated, stale = repair_task_duplicates(
                                    service, DATA_DIR, targets, keep_ids, review["snapshots"]
                                )
                                st.session_state.pop(review_key, None)
                                st.success(
                                    f"Duplicate repair complete: {deleted} removed, "
                                    f"{created} created, {updated} updated."
                                )
                                if stale:
                                    st.warning(
                                        f"{stale} older target(s) remain outside the active plan; "
                                        "they were not deleted."
                                    )
                            except (OSError, ValueError, GoogleAuthError, HttpError, webbrowser.Error) as exc:
                                st.session_state.pop(review_key, None)
                                st.error(
                                    f"Could not complete duplicate repair: {exc}. "
                                    "Some deletions may already have succeeded; scan again before syncing."
                                )
        if (DATA_DIR / "tasks-token.json").exists() and st.button("Forget Google Tasks authorization"):
            try:
                (DATA_DIR / "tasks-token.json").unlink()
                st.success("Local Tasks token removed. Revoke access in your Google account to fully disconnect.")
            except OSError as exc:
                st.error(f"Could not remove the Google Tasks token: {exc}")
