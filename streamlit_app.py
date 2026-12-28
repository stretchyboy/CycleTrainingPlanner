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
from cycle_training_planner.dashboard import show_dashboard, show_event_prediction
from cycle_training_planner.drive import drive_service, refresh_routes_backup, refresh_sessions_backup, tasks_service
from cycle_training_planner.plan_builder import FRACTIONAL_SETTINGS, build_plan
from cycle_training_planner.prediction import DEFAULT_LUNCH_STOP_MINUTES
from cycle_training_planner.routes import (
    Route, Session, combine_sessions, overlapping_sessions, route_from_gpx,
    routes_from_backup, sessions_from_backup,
)
from cycle_training_planner.sessions import recent_weekly_distance
from cycle_training_planner.storage import list_plans, load_plan, save_plan
from cycle_training_planner.tasks import planned_tasks, sync_tasks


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
st.caption("Review rides and progress, or create a plan for an event.")

try:
    plans = list_plans(PLANS_DIR)
except (OSError, ValueError, yaml.YAMLError) as exc:
    st.error(f"Could not read the plan files: {exc}")
    st.stop()

with st.sidebar:
    st.header("Saved plans")
    if plans:
        plan_ids = [row[0] for row in plans]
        labels = {row[0]: f"{row[1]} — {row[2]} (#{row[0]})" for row in plans}
        selected_plan = st.selectbox("Choose a plan", plan_ids, format_func=labels.get)
        if st.button("Load for editing"):
            name, status, payload = load_plan(PLANS_DIR, selected_plan)
            st.session_state["loaded_plan"] = {
                "id": selected_plan, "name": name, "status": status, "payload": payload
            }
            st.session_state["form_version"] = st.session_state.get("form_version", 0) + 1
            st.session_state.pop("pending_plan", None)
            st.rerun()
    else:
        st.info("No saved plans yet.")
    if st.button("New draft"):
        st.session_state.pop("loaded_plan", None)
        st.session_state.pop("pending_plan", None)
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
dashboard_tab, plan_tab = st.tabs(["Daily review", "Training plan"])
with dashboard_tab:
    show_dashboard(DATA_DIR, PLANS_DIR, plans, credentials_json)

with plan_tab:
    loaded = st.session_state.get("loaded_plan")
    previous = loaded["payload"] if loaded else {}
    defaults = previous.get("settings", {})
    saved_route = previous.get("route")
    version = st.session_state.get("form_version", 0)
    if loaded:
        st.info(f"Editing: {loaded['name']} ({loaded['status']}). Changes take effect only when saved.")
    with st.expander("Sync active plan to Google Tasks"):
        st.caption(
            "Creates or updates weekly total, long-ride, second-ride, commute and Hill Repeat targets "
            "in the Cycle Training task list. Each non-commute ride task has its own ascent target; "
            "unassigned weekly distance is context, not a required Hill Repeat distance. Tasks appear "
            "on the last day of each window. Completion is not changed."
        )
        active_plan_id = next((row[0] for row in plans if row[2] == "active"), None)
        if st.button("Sync active plan to Google Tasks", disabled=active_plan_id is None):
            try:
                _, _, active_payload = load_plan(PLANS_DIR, active_plan_id)
                weeks = build_plan(active_payload["settings"], active_payload["route"])
                targets = planned_tasks(active_plan_id, active_payload["settings"]["planName"], weeks)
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
        if (DATA_DIR / "tasks-token.json").exists() and st.button("Forget Google Tasks authorization"):
            try:
                (DATA_DIR / "tasks-token.json").unlink()
                st.success("Local Tasks token removed. Revoke access in your Google account to fully disconnect.")
            except OSError as exc:
                st.error(f"Could not remove the Google Tasks token: {exc}")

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
                route = route_from_gpx(upload, upload.name)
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
        excluded_session_ids = {
            int(session.source_id) for session in selected_sessions
            if session.source_id is not None and session.source_id.isdigit()
        }
        if route.source == "BikeComputer sessions backup" and route.source_id and route.source_id.isdigit():
            excluded_session_ids.add(int(route.source_id))
        show_event_prediction(
            route,
            DATA_DIR / "backuped_sessions.db",
            excluded_session_ids,
            st.session_state.get(
                f"lunchStopMinutes_{version}",
                defaults.get("lunchStopMinutes", DEFAULT_LUNCH_STOP_MINUTES),
            ),
        )

    st.header("2. Plan settings")
    st.caption(
        "Distances are in kilometres. The event is shown separately; the existing planner's "
        "reduced-week calculations are retained."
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
            with right:
                rest_text = st.text_input(
                    "Explicit rest weeks (optional, comma-separated)",
                    value=", ".join(map(str, default("restWeeks"))), key=f"rest_weeks_{version}",
                    help="Plan-relative week numbers; overrides the rest cycle.",
                )
                st.caption("The existing planner applies the reduced-week percentage to taper weeks too.")
        with st.expander("Route prediction stops"):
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
        st.dataframe(
            pending["weeks"],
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
            if loaded and loaded["status"] == "active":
                st.caption("Saving a draft creates a copy and leaves the active plan unchanged.")
            save_draft = st.button("Save draft")
        with active_col:
            save_active = st.button("Set active (not synced)", disabled=not confirmed)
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
                st.session_state.pop("pending_plan")
                st.success("Plan saved." if save_draft else "Active plan saved. Sync its targets to Google Tasks when ready.")
            except (OSError, ValueError, yaml.YAMLError) as exc:
                st.error(f"Could not save the plan: {exc}")
