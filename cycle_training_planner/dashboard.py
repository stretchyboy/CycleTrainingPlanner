import json
import sqlite3
import webbrowser
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
from pathlib import Path

import altair as alt
import pandas as pd
import pydeck as pdk
import streamlit as st
import yaml
from google.auth.exceptions import GoogleAuthError
from googleapiclient.errors import HttpError

from .calendar_sync import calendar_start_date, last_calendar_id, sync_ride_events
from .climbing import (
    ANALYSIS_VERSION, climb_sections, climbing_chart_rows, compare_climbing, comparison_periods,
)
from .drive import calendar_service, drive_service, refresh_sessions_backup, tasks_service
from .plan_builder import build_plan
from .prediction import (
    DEFAULT_LUNCH_STOP_MINUTES, DEFAULT_SLOWDOWN_PERCENT, RECENT_DAYS, predict_elapsed_time,
)
from .progress import completed_target_keys, overlapping_rides, rides_from_backup, week_progress
from .recurring_climbs import (
    climb_category, detect_climbs, latest_standing, matching_efforts, recorded_tracks, rolling_medians,
    similar_climbs,
)
from .reporting import bikes_from_backup, weekly_history
from .route_suggestions import (
    StartArea,
    infer_start_areas,
    next_riding_target,
    route_start_points_from_backup,
    session_start_points_from_backup,
    suggest_routes,
)
from .route_card import (
    FACE_ROWS, Timetable, badger_route_json, card_faces, card_html, default_stops, event_features,
    face_line_count, printable_document, recorded_route_track, turn_stop,
)
from .route_geometry import simplify_track
from .route_card_settings import load_card_settings, save_card_settings
from .route_profile import (
    band_speeds, build_profile, download_tiles, hilly_speed_kph, needed_tiles, profile_climbs,
    route_points, speed_for_gradient, total_ascent,
)
from .routes import Route, routes_from_backup, sessions_from_backup, waypoints_from_backup
from .saved_climbs import (
    load_saved_climbs, named_route_climbs, remove_climb, rename_climb, save_climb,
    suggest_climb_name,
)
from .storage import load_plan
from .tasks import complete_tasks, planned_tasks, sync_tasks


@st.cache_data(ttl=3600, show_spinner=False)
def cached_climbing_sections(path, backup_version, session_ids):
    def version():
        stat = Path(path).stat()
        return stat.st_ino, stat.st_size, stat.st_mtime_ns, ANALYSIS_VERSION

    if version() != backup_version:
        raise ValueError("The sessions backup changed; run the analysis again.")
    sections = climb_sections(path, session_ids)
    if version() != backup_version:
        raise ValueError("The sessions backup changed during analysis; run it again.")
    return sections


@st.cache_data(ttl=3600, show_spinner=False)
def cached_recorded_tracks(path, backup_version, session_ids):
    def version():
        stat = Path(path).stat()
        return stat.st_ino, stat.st_size, stat.st_mtime_ns

    if version() != backup_version:
        raise ValueError("The sessions backup changed; run the analysis again.")
    tracks = recorded_tracks(path, session_ids)
    if version() != backup_version:
        raise ValueError("The sessions backup changed during analysis; run it again.")
    return tracks


@st.cache_data(ttl=3600, show_spinner=False)
def cached_climb_matches(path, backup_version, session_ids, reference):
    return matching_efforts(reference, cached_recorded_tracks(path, backup_version, session_ids))


@st.cache_data(ttl=3600, show_spinner=False)
def cached_similar_climbs(path, backup_version, session_ids, reference):
    attempts = cached_climb_matches(path, backup_version, session_ids, reference)
    return similar_climbs(reference, cached_recorded_tracks(path, backup_version, session_ids), attempts)


def _format_duration(hours):
    minutes = round(hours * 60)
    return f"{minutes // 60} h {minutes % 60:02d} min"


def _prediction_sections(backup, rides, excluded_session_ids=()):
    initial_stat = backup.stat()
    today = date.today()
    cutoff = today - timedelta(days=RECENT_DAYS - 1)
    excluded = set(excluded_session_ids)
    session_ids = tuple(sorted({
        ride.source_id for ride in rides
        if ride.source_id not in excluded
        and ride.start is not None
        and ride.distance_km is not None
        and ride.elapsed_ms is not None
        and (ride.start.date() >= cutoff or ride.category.casefold() == "event")
    }))
    current_stat = backup.stat()
    backup_version = (
        initial_stat.st_ino, initial_stat.st_size, initial_stat.st_mtime_ns, ANALYSIS_VERSION,
    )
    current_version = (
        current_stat.st_ino, current_stat.st_size, current_stat.st_mtime_ns, ANALYSIS_VERSION,
    )
    if current_version != backup_version:
        raise ValueError("The sessions backup changed while loading prediction data; run it again.")
    if not session_ids:
        return [], None
    try:
        return cached_climbing_sections(str(backup), backup_version, session_ids), None
    except ValueError as exc:
        if "track fields needed for climbing analysis" in str(exc):
            return [], f"GPS gradient data is unavailable; using a conservative ride-speed fallback. {exc}"
        raise


def _prediction_columns(
    suggestion,
    rides,
    sections,
    unavailable_reason=None,
    lunch_stop_minutes=DEFAULT_LUNCH_STOP_MINUTES,
    slowdown_percent=DEFAULT_SLOWDOWN_PERCENT,
):
    if unavailable_reason is not None:
        return {
            "Estimated moving time": "Unavailable",
            "Break allowance": "Unavailable",
            "Break basis": "Unavailable",
            "Estimated elapsed time": "Unavailable",
            "Confidence": "Unavailable",
            "Speed basis": unavailable_reason,
        }
    excluded_session_ids = ()
    if suggestion.route.source == "BikeComputer sessions backup":
        try:
            excluded_session_ids = (int(suggestion.route.source_id),)
        except (TypeError, ValueError):
            return {
                "Estimated moving time": "Unavailable",
                "Break allowance": "Unavailable",
                "Break basis": "Unavailable",
                "Estimated elapsed time": "Unavailable",
                "Confidence": "Unavailable",
                "Speed basis": "Session ID is invalid; its estimate was not calculated.",
            }

    try:
        prediction = predict_elapsed_time(
            {
                "distance_km": suggestion.route.distance_km,
                "ascent_m": suggestion.route.ascent_m,
            },
            rides,
            sections,
            excluded_session_ids=excluded_session_ids,
            lunch_stop_minutes=lunch_stop_minutes,
            slowdown_percent=slowdown_percent,
        )
    except ValueError as exc:
        return {
            "Estimated moving time": "Unavailable",
            "Break allowance": "Unavailable",
            "Break basis": "Unavailable",
            "Estimated elapsed time": "Unavailable",
            "Confidence": "Unavailable",
            "Speed basis": f"Prediction error: {exc}",
        }
    if prediction is None:
        return {
            "Estimated moving time": "Unavailable",
            "Break allowance": "Unavailable",
            "Break basis": "Unavailable",
            "Estimated elapsed time": "Unavailable",
            "Confidence": "Unavailable",
            "Speed basis": "Insufficient completed ride-speed data.",
        }
    return {
        "Estimated moving time": _format_duration(prediction.moving_hours),
        "Break allowance": _format_duration(prediction.stop_hours),
        "Break basis": prediction.stop_basis,
        "Estimated elapsed time": _format_duration(prediction.elapsed_hours),
        "Confidence": prediction.confidence,
        "Speed basis": prediction.speed_basis,
    }


def _choose_plan_ride_route(source_id):
    st.session_state["plan_ride_selected_route"] = source_id
    st.session_state["planner_tabs"] = "Plan Ride"


def _show_route_suggestions(
    data_dir,
    plan_id,
    weeks,
    rides,
    progress,
    lunch_stop_minutes=DEFAULT_LUNCH_STOP_MINUTES,
    slowdown_percent=DEFAULT_SLOWDOWN_PERCENT,
):
    st.subheader("Route for the next ride target")
    if weeks is None:
        st.info("Save an active plan to suggest a route for its next ride target.")
        return
    if rides is None:
        st.info("Refresh the sessions backup to infer a recent ride-start area.")
        return

    today = date.today()
    completed = [
        (item["week"]["start"], kind)
        for item in progress
        for kind in item["met"]
        if kind in ("long", "second")
    ]
    target = next_riding_target(weeks, today, completed)
    if target is None:
        st.info("There are no upcoming Long Ride or Second Ride targets in the active plan.")
        return

    target_key = (
        f"{plan_id}|{target['start']}|{target['kind']}|"
        f"{target['distance_km']}|{target['ascent_m']}"
    )
    ascent_label = (
        f"{target['ascent_m']:,.0f} m"
        if target["ascent_m"] is not None
        else "not specified"
    )
    st.caption(
        f"{target['label']}, week of {target['start']}: "
        f"{target['distance_km']:g} km, {ascent_label} ascent."
    )

    sessions_backup = data_dir / "backuped_sessions.db"
    routes_backup = data_dir / "backup_routes.db"
    if not sessions_backup.is_file():
        st.info("The local sessions backup is unavailable.")
        return
    if not routes_backup.is_file():
        st.info("Refresh the routes backup before looking for a saved route.")
        return

    if st.button("Suggest a route for the next target", key="suggest_next_target_route"):
        try:
            areas = infer_start_areas(sessions_backup, rides, today)
        except (OSError, ValueError, sqlite3.Error) as exc:
            st.error(f"Could not infer recent ride-start areas: {exc}")
            areas = []
        st.session_state["route_suggestion_areas"] = [asdict(area) for area in areas]
        st.session_state["route_suggestion_start_index"] = 0
        st.session_state["route_suggestion_confirmed"] = False
        st.session_state["route_suggestion_confirmed_area"] = None
        st.session_state["route_suggestion_result"] = None
        if not areas:
            st.info("No usable recent non-commute or morning-commute GPS starts were found.")

    area_options = st.session_state.get("route_suggestion_areas", [])
    if not area_options:
        return

    selected_index = st.selectbox(
        "Choose a start area",
        range(len(area_options)),
        format_func=lambda index: (
            f"{area_options[index]['label']} "
            f"({area_options[index]['ride_count']} of "
            f"{area_options[index]['sample_count']} recent GPS starts)"
        ),
        key="route_suggestion_start_index",
    )
    area = area_options[selected_index]
    if st.session_state.get("route_suggestion_confirmed_area") != area["label"]:
        st.session_state["route_suggestion_confirmed"] = False
        st.session_state["route_suggestion_result"] = None

    st.info(
        f"{area['label']}: {area['ride_count']} of {area['sample_count']} "
        f"recent GPS starts in this area; last used {area['last_used']}. "
        "Check the map before confirming."
    )
    st.map(
        [{"lat": area["latitude"], "lon": area["longitude"]}],
        zoom=15,
        height=350,
        alt="Inferred frequent ride-start area, shown so you can check whether it is near home.",
    )
    st.caption(
        "Carto provides the map tiles and receives the approximate map area. "
        "The point is not saved by the planner."
    )
    if not st.session_state.get("route_suggestion_confirmed"):
        if st.button("Use this mapped area as my start", key="confirm_route_start_area"):
            st.session_state["route_suggestion_confirmed"] = True
            st.session_state["route_suggestion_confirmed_area"] = area["label"]
        else:
            return

    with st.form("nearby_route_suggestions"):
        radius_km = st.number_input(
            "Route start within (km)",
            min_value=0.1,
            max_value=25.0,
            value=0.5,
            step=0.1,
        )
        submitted = st.form_submit_button("Find nearby saved routes")

    if submitted:
        route_suggestions = []
        session_suggestions = []
        try:
            route_suggestions = suggest_routes(
                routes_from_backup(routes_backup),
                route_start_points_from_backup(routes_backup),
                StartArea(**area),
                target["distance_km"],
                target["ascent_m"],
                radius_km,
            )
        except (OSError, ValueError, sqlite3.Error) as exc:
            st.error(f"Could not search saved routes: {exc}")
        try:
            session_suggestions = suggest_routes(
                sessions_from_backup(sessions_backup),
                session_start_points_from_backup(sessions_backup),
                StartArea(**area),
                target["distance_km"],
                target["ascent_m"],
                radius_km,
            )
        except (OSError, ValueError, sqlite3.Error) as exc:
            st.error(f"Could not search recorded sessions: {exc}")
        prediction_sections = None
        prediction_warning = None
        prediction_error = None
        if route_suggestions or session_suggestions:
            try:
                prediction_sections, prediction_warning = _prediction_sections(
                    sessions_backup, rides
                )
            except (OSError, ValueError, sqlite3.Error) as exc:
                prediction_error = f"Prediction data could not be loaded: {exc}"
                st.error(f"Could not load data for route time estimates: {exc}")
        if prediction_warning:
            st.warning(prediction_warning)
        st.session_state["route_suggestion_result"] = {
            "target_key": target_key,
            "area_label": area["label"],
            "route_choices": [
                {"name": item.route.name, "source_id": item.route.source_id}
                for item in route_suggestions
            ],
            "route_rows": [
                {
                    "Route": item.route.name,
                    "Distance (km)": round(item.route.distance_km, 1),
                    "Distance difference (km)": round(item.distance_delta_km, 1),
                    "Ascent (m)": item.route.ascent_m,
                    "Ascent difference (m)": item.ascent_delta_m,
                    "Start distance (km)": round(item.start_distance_km, 1),
                    **_prediction_columns(
                        item, rides, prediction_sections, prediction_error,
                        lunch_stop_minutes, slowdown_percent,
                    ),
                }
                for item in route_suggestions
            ],
            "session_rows": [
                {
                    "BikeComputer session guide": item.route.name,
                    "Distance (km)": round(item.route.distance_km, 1),
                    "Distance difference (km)": round(item.distance_delta_km, 1),
                    "Ascent (m)": item.route.ascent_m,
                    "Ascent difference (m)": item.ascent_delta_m,
                    "Start distance (km)": round(item.start_distance_km, 1),
                    **_prediction_columns(
                        item, rides, prediction_sections, prediction_error,
                        lunch_stop_minutes, slowdown_percent,
                    ),
                }
                for item in session_suggestions
            ],
        }

    result = st.session_state.get("route_suggestion_result")
    if (
        result
        and result["target_key"] == target_key
        and result["area_label"] == area["label"]
    ):
        if result["route_rows"]:
            st.subheader("Saved routes")
            st.dataframe(
                result["route_rows"],
                hide_index=True,
                alt="Saved routes ranked by target fit and start proximity, with predicted elapsed times.",
            )
            for item in result.get("route_choices", []):
                st.button(
                    f"Plan this route: {item['name']}",
                    key=f"plan_suggested_route_{item['source_id']}",
                    on_click=_choose_plan_ride_route,
                    args=(item["source_id"],),
                )
        if result["session_rows"]:
            st.subheader("Recorded sessions you can use as BikeComputer guides")
            st.dataframe(
                result["session_rows"],
                hide_index=True,
                alt="Possible BikeComputer guide sessions ranked by target fit and start proximity, with predicted elapsed times.",
            )
            st.caption(
                "These are recorded rides, not saved routes; use a session as a guide in BikeComputer if it looks suitable."
            )
        if not result["route_rows"] and not result["session_rows"]:
            st.info("No saved route or recorded session with a GPS start was found within that radius.")
        elif result["route_rows"] or result["session_rows"]:
            st.caption(
                "Time estimates use the event prediction model; session-guide estimates exclude that "
                "recording from its own training data. Confidence and speed basis are shown per suggestion."
            )


def show_event_prediction(
    route,
    backup,
    excluded_session_ids=(),
    lunch_stop_minutes=DEFAULT_LUNCH_STOP_MINUTES,
    slowdown_percent=DEFAULT_SLOWDOWN_PERCENT,
    profile_speed_kph=None,
):
    st.subheader("Estimated event finish time")
    if not backup.is_file():
        st.info("Refresh the sessions backup to estimate a finish time.")
        return

    try:
        rides = rides_from_backup(backup)
        sections, warning = _prediction_sections(backup, rides, excluded_session_ids)
        if warning:
            st.warning(warning)
    except ValueError as exc:
        st.error(f"Could not load data for the finish-time estimate: {exc}")
        return
    except (OSError, sqlite3.Error) as exc:
        st.error(f"Could not load data for the finish-time estimate: {exc}")
        return

    try:
        prediction = predict_elapsed_time(
            {"distance_km": route.distance_km, "ascent_m": route.ascent_m},
            rides,
            sections,
            excluded_session_ids=excluded_session_ids,
            lunch_stop_minutes=lunch_stop_minutes,
            slowdown_percent=slowdown_percent,
            profile_speed_kph=profile_speed_kph,
        )
    except ValueError as exc:
        st.error(f"Could not estimate an event finish time: {exc}")
        return
    if prediction is None:
        st.info("There is not enough completed ride-speed data to estimate a finish time.")
        return

    moving_col, stops_col, elapsed_col = st.columns(3)
    moving_col.metric("Estimated moving time", _format_duration(prediction.moving_hours))
    stops_col.metric("Break and meal allowance", _format_duration(prediction.stop_hours))
    elapsed_col.metric("Estimated elapsed time", _format_duration(prediction.elapsed_hours))
    st.caption(
        f"Approximate moving pace: {prediction.moving_speed_kph:.1f} km/h; "
        f"{prediction.confidence.lower()} confidence. Speed basis: {prediction.speed_basis}. "
        f"Stop basis: {prediction.stop_basis}."
    )
    for note in prediction.notes:
        st.warning(note)
    return prediction


@st.cache_data(ttl=3600, show_spinner=False)
def cached_route_profile(points, terrain_dir, terrain_version):
    return build_profile(points, terrain_dir)


def _show_climb_name_suggestion(reference, name_key, button_key):
    st.caption(
        "Suggest climb name sends this climb's summit coordinates to the public Overpass API. "
        "Suggestions are approximate; check the name before saving. "
        "Map data © OpenStreetMap contributors."
    )
    if st.button("Suggest climb name", key=button_key):
        try:
            suggestion = suggest_climb_name(reference)
        except (OSError, ValueError) as exc:
            st.error(f"Could not suggest a climb name: {exc}")
        else:
            if suggestion:
                st.session_state[name_key] = suggestion
            else:
                st.info("No named feature was found near this summit; enter a name instead.")


def _climb_choice_label(name, distance_km, gain_m, location=None):
    distance = f"{distance_km:.2f} km, " if distance_km is not None else ""
    category = f", {climb_category(distance_km * 1000, gain_m)}" if distance_km is not None else ""
    label = f"{name} — {distance}{gain_m:.0f} m ascent{category}"
    return f"{label} · {location}" if location else label


def _show_route_climb_names(data_dir, route, climbs, context):
    if not climbs:
        return climbs
    saved_path = data_dir / "saved-climbs.yaml"
    try:
        saved = load_saved_climbs(saved_path)
    except (OSError, ValueError) as exc:
        st.error(f"Could not load saved climbs: {exc}")
        return climbs
    climbs = named_route_climbs(climbs, saved)
    st.markdown("#### Name a route climb")
    chosen = st.selectbox(
        "Route climb", range(len(climbs)),
        format_func=lambda i: _climb_choice_label(
            climbs[i].get("name") or f"Climb {i + 1}",
            climbs[i].get(
                "length_km",
                climbs[i]["reference"].distance_m / 1000 if climbs[i].get("reference") else None,
            ),
            climbs[i]["gain_m"], f"at route km {climbs[i]['km']:.1f}",
        ),
        help="Click and type to search climbs by name or details.",
        key=f"route_climb_{context}_{route.source_id}",
    )
    climb = climbs[chosen]
    reference = climb.get("reference")
    if not reference:
        st.info("This climb has no GPS line available for naming.")
        return climbs
    if climb.get("name"):
        st.caption("Already saved in Compare climbs. Rename it there.")
        return climbs
    first, last = reference.points[0], reference.points[-1]
    identity = f"{first.latitude}_{first.longitude}_{last.latitude}_{last.longitude}"
    name_key = f"route_climb_name_{context}_{route.source_id}_{identity}"
    _show_climb_name_suggestion(
        reference, name_key, f"route_climb_suggest_{context}_{route.source_id}_{chosen}",
    )
    name = st.text_input("Name this climb", key=name_key)
    if st.button("Save climb", key=f"route_climb_save_{context}_{route.source_id}_{chosen}"):
        try:
            saved_name = save_climb(saved_path, name, reference)
        except (OSError, ValueError) as exc:
            st.error(f"Could not save this climb: {exc}")
        else:
            st.success(f"Saved {saved_name!r} in Compare climbs.")
            climbs[chosen]["name"] = saved_name
    return climbs


def _show_route_profile(data_dir, route, excluded_session_ids, context="active"):
    """Show the planned route's hills; return its climbs and hill-by-hill pace."""
    routes_backup = data_dir / "backup_routes.db"
    sessions_backup = data_dir / "backuped_sessions.db"
    terrain_dir = data_dir / "terrain"
    st.subheader("Elevation profile")
    try:
        points = route_points(routes_backup, route.source_id) if routes_backup.is_file() else []
        if len(points) < 2:
            st.info("Refresh the routes backup to see this route's hills.")
            return [], None
        tiles = needed_tiles(points)
        missing = [name for name in tiles if not (terrain_dir / f"{name}.hgt.gz").is_file()]
        if missing:
            download = st.empty()
            with download.container():
                st.caption(
                    "The routes backup has no heights. Download public terrain squares (about "
                    f"{len(missing) * 10} MB, kept on this computer) to add them. Only the square "
                    "names are requested, not your route."
                )
                clicked = st.button("Download terrain heights", icon=":material/terrain:")
            if not clicked:
                return [], None
            with st.spinner("Downloading terrain heights..."):
                download_tiles(missing, terrain_dir)
            download.empty()
        profile = cached_route_profile(
            tuple(points), str(terrain_dir),
            tuple((terrain_dir / f"{name}.hgt.gz").stat().st_mtime_ns for name in tiles),
        )
        speed, speeds = None, {}
        if sessions_backup.is_file():
            rides = rides_from_backup(sessions_backup)
            sections, _ = _prediction_sections(sessions_backup, rides, excluded_session_ids)
            cutoff = date.today() - timedelta(days=RECENT_DAYS - 1)
            recent_ids = {
                ride.source_id for ride in rides
                if ride.start is not None and ride.start.date() >= cutoff
            }
            recent = [section for section in sections if section[0] in recent_ids]
            speeds = band_speeds(recent) if recent else band_speeds(sections, 0.10)
            speed = hilly_speed_kph(profile, speeds)
    except (OSError, EOFError, ValueError, sqlite3.Error) as exc:
        st.error(f"Could not build the elevation profile: {exc}")
        return [], None

    if abs(profile[-1][0] / 1000 - route.distance_km) > route.distance_km * 0.05:
        st.warning("The route in the backup no longer matches the plan's distance. Choose it again.")
        return [], None
    heights = [height for _, height, _ in profile]
    step = max(1, len(profile) // 1500)
    st.altair_chart(
        alt.Chart(pd.DataFrame(
            [{"km": metres / 1000, "Height (m)": height} for metres, height, _ in profile[::step]]
        )).mark_area().encode(
            x=alt.X("km:Q", title="Distance (km)"),
            y=alt.Y("Height (m):Q", stack=None),
            tooltip=[alt.Tooltip("km:Q", format=".1f"), alt.Tooltip("Height (m):Q", format=".0f")],
        ),
        width="stretch",
        alt=(
            f"Route height between {min(heights):.0f} and {max(heights):.0f} metres over "
            f"{route.distance_km:.0f} km."
        ),
    )
    planner = f" (the route planner says {route.ascent_m:.0f} m)" if route.ascent_m else ""
    st.caption(
        f"Terrain heights add up to {total_ascent(heights):.0f} m of climbing{planner}. They follow "
        "the ground, so bridges, cuttings and short sharp ramps may be wrong."
    )
    climbs = profile_climbs(profile, route.distance_km)
    if speeds:
        for climb in climbs:
            climb["speed_kph"] = speed_for_gradient(climb["gradient"], speeds)
    if climbs:
        table = st.empty()
        climbs = _show_route_climb_names(data_dir, route, climbs, context)
        table.dataframe(
            pd.DataFrame([
                {"Name": climb.get("name", ""), "At km": climb["km"], "Length (km)": climb["length_km"],
                 "Climb (m)": climb["gain_m"], "Gradient (%)": climb["gradient"],
                 "Category": climb_category(climb["length_km"] * 1000, climb["gain_m"])}
                for climb in climbs
            ]),
            hide_index=True,
            column_config={
                name: st.column_config.NumberColumn(format="%.0f" if name == "Climb (m)" else "%.1f")
                for name in ("At km", "Length (km)", "Climb (m)", "Gradient (%)")
            },
            alt="Route climbs with names, starting points, distance, ascent, gradient and category.",
        )
    return climbs, speed


def _route_recorded_features(data_dir, sessions):
    backup = data_dir / "backuped_sessions.db"
    stat = backup.stat()
    ids = tuple(sorted(int(item["source_id"]) for item in sessions))
    tracks = cached_recorded_tracks(str(backup), (stat.st_ino, stat.st_size, stat.st_mtime_ns), ids)
    recorded, climbs = event_features(tracks, sessions)
    return recorded, climbs, sum(session_id not in tracks for session_id in ids)


def _show_route_card(data_dir, plan_id, payload, route, prediction, route_climbs=()):
    st.subheader("Route card")
    st.caption(
        "Portrait, credit-card sized: one side if everything fits, otherwise two matching faces "
        "turned over at lunch or another stop. "
        "Each entry shows km done, km to go, what is there and elapsed time since the start. "
        "Times use the pace above, the stops below and a 5-minute drink break each "
        "hour, so the finish can differ from the estimate above. Climb durations estimate "
        "moving time, using gradient-speed data when available, otherwise the route's average pace."
    )
    settings_path = data_dir / f"route-card-{Path(plan_id).stem}.yaml"
    sessions = payload["route"].get("sessions", [])
    try:
        recorded, climbs, missing = [], list(route_climbs), 0
        if sessions:
            with st.spinner("Reading stops and climbs from the recorded rides..."):
                recorded, climbs, missing = _route_recorded_features(data_dir, sessions)
            climbs = _show_route_climb_names(data_dir, route, climbs, "active_sessions")
        saved = load_card_settings(settings_path, route.distance_km)
    except (OSError, ValueError, sqlite3.Error) as exc:
        st.error(f"Could not prepare the route card: {exc}")
        return
    waypoints = []
    routes_backup = data_dir / "backup_routes.db"
    if payload["route"].get("source") == "BikeComputer routes backup" and payload["route"].get("source_id"):
        if routes_backup.is_file():
            try:
                waypoints = waypoints_from_backup(
                    routes_backup, payload["route"]["source_id"], route.distance_km,
                )
            except (OSError, ValueError, sqlite3.Error) as exc:
                st.warning(f"Could not load route waypoints: {exc}")
        else:
            st.info("Refresh the routes backup to select waypoints.")
    if not sessions:
        st.info(
            "This route has no recorded rides, so add stops by hand"
            + (" or choose a waypoint." if waypoints else ".")
            + (" Climbs come from the elevation profile." if route_climbs else "")
        )
    elif missing:
        st.warning(f"{missing} of this route's rides have no GPS track in the backup.")

    if saved:
        start_time, stops, turn_km = saved
    else:
        starts = [item["start_ms"] for item in sessions if item["start_ms"]]
        first = datetime.fromtimestamp(min(starts) / 1000) if starts else None
        start_time = first.time().replace(minute=first.minute // 15 * 15, second=0, microsecond=0) if first else time(8)
        stops = default_stops(recorded, route.distance_km, payload["settings"]["lunchStopMinutes"])
        turn_km = None
    stops = sorted(stops, key=lambda stop: stop["km"])
    revision = st.session_state.get("route_card_revision", 0)
    waypoint_options = {
        f"Waypoint {index} ({waypoint['distance_remaining_km']:.1f} km left)": waypoint
        for index, waypoint in enumerate(waypoints)
    }
    if waypoints:
        st.caption(
            "Choose a waypoint to fill At km. The selection clears after applying; "
            "its location and distance remaining are saved with the stop, not its number."
        )
    editor_rows = [
        {**stop, "waypoint": None, "original_row": index}
        for index, stop in enumerate(stops)
    ]
    columns = ["km", "label", "minutes"]
    if waypoints:
        columns.append("waypoint")
    columns += ["lat", "lon", "distance_remaining_km", "original_row"]
    editor_data = pd.DataFrame(editor_rows, columns=columns).astype({
        "km": "float64", "label": "string", "minutes": "float64",
        "lat": "float64", "lon": "float64", "distance_remaining_km": "float64",
        "original_row": "Int64",
        **({"waypoint": "string"} if waypoints else {}),
    })
    draft_key = f"route_card_draft_{plan_id}_{revision}"
    generation_key = f"route_card_editor_generation_{plan_id}_{revision}"
    if draft_key not in st.session_state:
        st.session_state[draft_key] = editor_data
        st.session_state[generation_key] = 0
    chosen_start = st.time_input("Start time", start_time, key=f"route_card_start_{plan_id}_{revision}")
    turn = turn_stop(stops, route.distance_km, turn_km)
    turn_choice = st.selectbox(
        "Turn the card over at", range(len(stops)),
        index=stops.index(turn) if turn else None,
        format_func=lambda index: f"{stops[index]['label']} (km {stops[index]['km']:.0f})",
        key=f"route_card_turn_{plan_id}_{revision}",
    )
    edited = st.data_editor(
        st.session_state[draft_key],
        num_rows="dynamic", hide_index=True,
        key=f"route_card_stops_{plan_id}_{revision}_{st.session_state[generation_key]}",
        column_config={
            "km": st.column_config.NumberColumn(
                "At km", min_value=0.0, max_value=float(route.distance_km), format="%.1f",
            ),
            "label": st.column_config.TextColumn("Stop or control", max_chars=40),
            "minutes": st.column_config.NumberColumn("Minutes", min_value=0, step=1, default=5),
            **({"waypoint": st.column_config.SelectboxColumn(
                "Waypoint", options=list(waypoint_options),
            )} if waypoints else {}),
            "lat": None, "lon": None, "distance_remaining_km": None, "original_row": None,
        },
        disabled=["lat", "lon", "distance_remaining_km", "original_row"],
        alt="Editable list of stops and controls with their distance and length.",
    )
    if waypoints and edited["waypoint"].notna().any():
        for index, row in edited[edited["waypoint"].notna()].iterrows():
            waypoint = waypoint_options.get(row["waypoint"])
            if waypoint is None:
                st.error("The selected waypoint is no longer available. Choose it again.")
                return
            edited.loc[index, "km"] = route.distance_km - waypoint["distance_remaining_km"]
            for field, value in waypoint.items():
                edited.loc[index, field] = value
            edited.loc[index, "waypoint"] = None
        st.session_state[draft_key] = edited
        st.session_state[generation_key] += 1
        st.rerun()
    submitted = st.button("Save and update card", icon=":material/save:")
    if submitted:
        rows = []
        chosen_turn_km = None
        for _, row in edited.iterrows():
            if pd.notna(row["km"]):
                km = float(row["km"])
            else:
                st.error("Enter a distance or choose a waypoint for every stop.")
                return
            if not 0 <= km <= route.distance_km:
                st.error("A stop's distance must be within the route.")
                return
            stop = {
                "km": km,
                "label": str(row["label"]).strip() if pd.notna(row["label"]) else "Stop",
                "minutes": int(row["minutes"]) if pd.notna(row["minutes"]) else 0,
            }
            if (pd.notna(row["distance_remaining_km"]) and pd.notna(row["lat"])
                    and pd.notna(row["lon"])
                    and abs(km - (route.distance_km - row["distance_remaining_km"])) < 1e-8):
                stop.update({
                    "lat": float(row["lat"]), "lon": float(row["lon"]),
                    "distance_remaining_km": float(row["distance_remaining_km"]),
                })
            rows.append(stop)
            if turn_choice is not None and pd.notna(row["original_row"]) and row["original_row"] == turn_choice:
                chosen_turn_km = km
        save_card_settings(
            settings_path, chosen_start, rows, chosen_turn_km,
        )
        del st.session_state[draft_key]
        del st.session_state[generation_key]
        st.session_state["route_card_revision"] = revision + 1
        st.rerun()
    if saved and st.button("Reset to recorded stops", key="reset_route_card"):
        settings_path.unlink(missing_ok=True)
        del st.session_state[draft_key]
        del st.session_state[generation_key]
        st.session_state["route_card_revision"] = revision + 1
        st.rerun()

    track = payload["route"].get("track", [])
    try:
        if sessions:
            backup = data_dir / "backuped_sessions.db"
            stat = backup.stat()
            ids = tuple(sorted(int(item["source_id"]) for item in sessions))
            tracks = cached_recorded_tracks(str(backup), (stat.st_ino, stat.st_size, stat.st_mtime_ns), ids)
            track = recorded_route_track(tracks, sessions)
        elif (payload["route"].get("source") == "BikeComputer routes backup"
              and payload["route"].get("source_id") and routes_backup.is_file()):
            points = route_points(routes_backup, payload["route"]["source_id"])
            track = simplify_track(
                [(lat / 1_000_000, lon / 1_000_000, None) for lat, lon in points],
                route.distance_km, check_distance=True,
            )
            if not track:
                st.info("The routes backup has no usable GPS line for this route.")
        elif payload["route"].get("source") == "GPX upload" and not track:
            st.info("This plan has no GPX line saved. Re-upload a continuous GPX to include it in the download.")
    except (OSError, TypeError, ValueError, sqlite3.Error) as exc:
        st.warning(f"Could not include the route line in the JSON export: {exc}")
        track = []

    event_date = date.fromisoformat(payload["settings"]["event_date"])
    timetable = Timetable(
        datetime.combine(event_date, start_time), stops, route.distance_km,
        prediction.moving_speed_kph, payload["settings"]["slowdownPercent"],
        drink_breaks="elapsed speed" not in prediction.speed_basis,
    )
    faces = card_faces(timetable, climbs, turn_km)
    if any(face_line_count(face) > FACE_ROWS for face in faces):
        st.warning(
            "There are too many stops for one face, so its last rows are cut off. "
            "Remove some or turn the card over at a different stop."
        )
    card = card_html(f"{payload['settings']['planName']} · {event_date:%d %b %Y}", route.distance_km, faces)
    st.html(card)
    st.download_button(
        "Download printable card", printable_document(card), file_name="route-card.html",
        mime="text/html", icon=":material/print:",
    )
    st.download_button(
        "Download route data (JSON)",
        badger_route_json(route, timetable, climbs, track),
        file_name="audax_routes.json", mime="application/json", icon=":material/data_object:",
        help="Compact audax-e-ink format with stops, climbs and available route geometry.",
    )
    st.caption(
        "Open the file in a browser and print at 100% (actual size). Cut round the outer edge"
        f"{' and fold down the middle' if len(faces) > 1 else ''}. Distances are from "
        f"{'the recorded rides' if sessions else 'the planned route'}, so check them against any "
        "route sheet."
    )


def show_ride_reporting(rides, bikes, backup):
    st.subheader("Ride reporting")
    today = date.today()
    dated = [ride for ride in rides if ride.start is not None and ride.start.date() <= today]
    undated = sum(ride.start is None for ride in rides)
    if undated:
        st.warning(f"{undated} ride(s) have no start date and cannot be included in date-based reports.")
    if not dated:
        st.info("No dated rides are available for reporting.")
        return

    periods = {"Last 28 days": 28, "Last 84 days": 84, "Last 365 days": 365, "All recorded rides": None}
    period = st.selectbox("Reporting period", list(periods), index=1, key="report_period")
    days = periods[period]
    first = today - timedelta(days=days - 1) if days is not None else min(ride.start.date() for ride in dated)
    categories = sorted({ride.category for ride in dated}, key=str.casefold)
    selected_categories = st.multiselect("Ride categories", categories, default=categories, key="report_categories")

    bike_options = {}
    if bikes is not None:
        for ride in dated:
            bike = bikes.get(ride.source_id)
            if bike:
                bike_options[str(bike.source_id)] = f"{bike.name} (#{bike.source_id})"
            else:
                bike_options["unknown"] = "Bike unavailable"
        selected_bikes = st.multiselect(
            "Bikes", sorted(bike_options, key=lambda key: bike_options[key].casefold()),
            default=sorted(bike_options, key=lambda key: bike_options[key].casefold()),
            format_func=bike_options.get, key="report_bikes",
        )
    else:
        selected_bikes = []
        st.caption("Bike details are unavailable in this backup.")

    def bike_key(ride):
        bike = bikes.get(ride.source_id) if bikes is not None else None
        return str(bike.source_id) if bike else "unknown"

    selected = [
        ride for ride in dated
        if first <= ride.start.date() <= today and ride.category in selected_categories
        and (bikes is None or bike_key(ride) in selected_bikes)
    ]
    st.caption(
        f"Recorded rides from {first.isoformat()} to {today.isoformat()}; "
        "empty weeks mean no matching rides in the cached backup, not proof of no activity."
    )
    if not selected:
        st.info("No rides match the selected period and filters.")
        return

    selected_ids = {ride.source_id for ride in selected}
    overlaps = [
        (first_ride, second_ride) for first_ride, second_ride in overlapping_rides(dated)
        if first_ride.source_id in selected_ids or second_ride.source_id in selected_ids
    ]
    if overlaps:
        problem_ids = sorted({ride.source_id for pair in overlaps for ride in pair})
        st.warning(
            "Possible overlapping recordings may be counted more than once: "
            + ", ".join(f"#{source_id}" for source_id in problem_ids)
        )
    now = datetime.now().astimezone().timestamp()
    unfinished = [
        ride.source_id for ride in selected
        if ride.elapsed_ms is not None and ride.start.timestamp() + ride.elapsed_ms / 1000 > now
    ]
    if unfinished:
        st.warning(
            "These recordings have not ended according to their timestamps: "
            + ", ".join(f"#{source_id}" for source_id in unfinished)
        )
    distances = [ride.distance_km for ride in selected if ride.distance_km is not None]
    ascents = [ride.ascent_m for ride in selected if ride.ascent_m is not None]
    speeds = [ride for ride in selected if ride.distance_km is not None and ride.elapsed_ms is not None]
    first_col, second_col, third_col, fourth_col = st.columns(4)
    first_col.metric("Recorded rides", len(selected))
    second_col.metric("Known distance", f"{sum(distances):.1f} km" if distances else "Unavailable")
    third_col.metric("Known ascent", f"{sum(ascents):,.0f} m" if ascents else "Unavailable")
    fourth_col.metric(
        "Elapsed average speed",
        f"{sum(ride.distance_km for ride in speeds) * 3600000 / sum(ride.elapsed_ms for ride in speeds):.1f} km/h"
        if speeds else "Unavailable",
    )
    st.caption(
        f"Distance available for {len(distances)}/{len(selected)} rides; "
        f"ascent for {len(ascents)}/{len(selected)}; "
        f"speed uses distance and elapsed time from {len(speeds)}/{len(selected)} rides, including stops."
    )

    weeks = weekly_history(selected, first, today)
    rows = [{
        "Week starting": item["start"].isoformat(), "Rides": item["rides"],
        "Distance (km)": item["distance_km"], "Ascent (m)": item["ascent_m"],
        "4-week average (km)": item["rolling_km"],
        "Partial week": item["partial"],
    } for item in weeks]
    st.write("**Weekly distance**")
    st.bar_chart(rows, x="Week starting", y="Distance (km)")
    if any(item["ascent_m"] is not None and item["rides"] for item in weeks):
        st.write("**Weekly ascent**")
        st.bar_chart(rows, x="Week starting", y="Ascent (m)")
    else:
        st.info("Complete weekly ascent is unavailable for the selected rides.")
    if any(item["rolling_km"] is not None for item in weeks):
        st.write("**Four-week average distance**")
        st.line_chart(rows, x="Week starting", y="4-week average (km)")
    else:
        st.info("A four-week average needs four complete weeks with known distances.")
    st.caption(
        "Weeks are Monday to Sunday. The first and last may be partial; the four-week average "
        "uses complete weeks only. A week's distance or ascent is blank if any ride lacks that value."
    )
    st.dataframe(list(reversed(rows)), hide_index=True)

    if len(speeds) > 1:
        st.write("**Elapsed speed by ride**")
        speed_rows = [{
            "Ride start": ride.start.strftime("%Y-%m-%d %H:%M"),
            "Elapsed average (km/h)": ride.distance_km * 3600000 / ride.elapsed_ms,
        } for ride in sorted(speeds, key=lambda ride: ride.start)]
        st.line_chart(speed_rows, x="Ride start", y="Elapsed average (km/h)")
        st.caption("Elapsed speed includes stops; terrain, bike and conditions also affect comparisons.")

    st.write("**Matching rides**")
    st.caption("Bike weights are current backup values, not verified historical or loaded weights.")
    has_max_speed = any(ride.max_speed_kph is not None for ride in selected)
    has_heart_rate = any(
        ride.average_heart_rate_bpm is not None or ride.max_heart_rate_bpm is not None
        for ride in selected
    )
    ride_rows = []
    for ride in selected:
        bike = bikes.get(ride.source_id) if bikes is not None else None
        row = {
            "Date": ride.start.strftime("%Y-%m-%d %H:%M"),
            "Ride": ride.title, "Category": ride.category, "Bike": bike.name if bike else "Unavailable",
            "Bike weight (kg)": bike.weight_kg if bike else None,
            "Distance (km)": ride.distance_km, "Ascent (m)": ride.ascent_m,
            "Elapsed time (h)": round(ride.elapsed_ms / 3600000, 2) if ride.elapsed_ms is not None else None,
            "Elapsed average (km/h)": (
                round(ride.distance_km * 3600000 / ride.elapsed_ms, 1)
                if ride.distance_km is not None and ride.elapsed_ms is not None else None
            ),
        }
        if has_max_speed:
            row["Max speed (km/h)"] = ride.max_speed_kph
        if has_heart_rate:
            row["Average HR (bpm)"] = ride.average_heart_rate_bpm
            row["Max HR (bpm)"] = ride.max_heart_rate_bpm
        ride_rows.append(row)
    column_config = {}
    if has_max_speed:
        column_config["Max speed (km/h)"] = st.column_config.NumberColumn(format="%.1f")
    if has_heart_rate:
        column_config["Average HR (bpm)"] = st.column_config.NumberColumn(format="%.0f")
        column_config["Max HR (bpm)"] = st.column_config.NumberColumn(format="%.0f")
    st.dataframe(
        ride_rows,
        hide_index=True,
        column_config=column_config,
        alt="Selected ride details including speed, ascent, heart rate, and bike weight.",
    )
    if has_max_speed or has_heart_rate:
        st.caption(
            "Maximum speed and heart rate use source-recorded summary fields; unavailable or "
            "out-of-range values are blank."
        )


def _show_climb_progress(rows, similar_rows):
    st.markdown("#### Your progress")
    measure = st.segmented_control(
        "Measure", ["Speed (km/h)", "Climbing rate (m/h)"], default="Speed (km/h)",
        key="climb_progress_measure",
    ) or "Speed (km/h)"
    include_similar = st.toggle(
        "Include similar climbs", key="climb_progress_similar", disabled=not similar_rows,
        help=(
            "Adds climbs of similar length and gradient. Climbing rate (vertical metres per "
            "hour) usually compares different hills more fairly than speed."
        ),
    )
    plotted = [{**row, "Climb": "Same climb"} for row in rows]
    if include_similar:
        plotted += [{**row, "Climb": "Similar climb"} for row in similar_rows]
    if not plotted:
        st.info("There are no attempts to plot yet.")
        return
    plotted.sort(key=lambda row: row["Date and time"])
    values = [row[measure] for row in plotted]
    standing = latest_standing(values)
    unit = "km/h" if measure == "Speed (km/h)" else "m/h"
    digits = 1 if unit == "km/h" else 0
    best = plotted[standing["best_index"]]

    latest_col, best_col, rank_col = st.columns(3)
    earlier = standing["earlier_typical"]
    latest_col.metric(
        f"Latest ({plotted[-1]['Date and time'][:10]})",
        f"{standing['latest']:.{digits}f} {unit}",
        delta=None if earlier is None else f"{standing['latest'] - earlier:+.{digits}f} {unit} vs typical",
    )
    best_col.metric(f"Best ({best['Date and time'][:10]})", f"{best[measure]:.{digits}f} {unit}")
    rank_col.metric("Latest ranks", f"{standing['rank']} of {len(values)}")

    chart_rows = [
        {
            "Date": row["Date and time"].replace(" ", "T"), "Value": row[measure],
            "Trend": trend, "Climb": row["Climb"], "Ride": row["Ride"],
        }
        for row, trend in zip(plotted, rolling_medians(values))
    ]
    base = alt.Chart(alt.Data(values=chart_rows)).encode(x=alt.X("Date:T", title="Date"))
    points = base.mark_point(filled=True, size=70).encode(
        y=alt.Y("Value:Q", title=measure, scale=alt.Scale(zero=False)),
        color=alt.Color("Climb:N", title=None),
        shape=alt.Shape("Climb:N", title=None),
        tooltip=[
            alt.Tooltip("Date:T"), alt.Tooltip("Ride:N"), alt.Tooltip("Climb:N"),
            alt.Tooltip("Value:Q", title=measure),
        ],
    )
    trend_line = base.transform_filter("isValid(datum.Trend)").mark_line().encode(y="Trend:Q")
    st.altair_chart(
        points + trend_line,
        alt=(
            f"{measure} on this climb by date; latest {standing['latest']:.{digits}f}, "
            f"ranking {standing['rank']} of {len(values)}"
        ),
    )
    st.caption(
        "Higher is faster. The line is the typical (median) of the last five points. "
        "Typical in the latest figure means the median of all earlier points. Stops, wind, "
        "load and how hard you were trying all affect single attempts."
    )


def _climb_result_row(attempt, by_id):
    ride = by_id[attempt.session_id]
    seconds = round(attempt.duration_ms / 1000)
    return {
        "Date and time": datetime.fromtimestamp(attempt.points[0].time_ms / 1000).astimezone().strftime(
            "%Y-%m-%d %H:%M"
        ),
        "Ride": ride.title,
        "Ride ID": ride.source_id,
        "Start GPS km": round(attempt.points[0].distance_m / 1000, 2),
        "Distance (km)": round(attempt.distance_m / 1000, 2),
        "Ascent (m)": round(attempt.gain_m),
        "Average gradient (%)": round(attempt.gain_m * 100 / attempt.distance_m, 1),
        "Category": climb_category(attempt.distance_m, attempt.gain_m),
        "Elapsed time": f"{seconds // 60}:{seconds % 60:02d}",
        "Speed (km/h)": round(attempt.distance_m * 3600 / attempt.duration_ms, 1),
        "Climbing rate (m/h)": round(attempt.gain_m * 3_600_000 / attempt.duration_ms),
    }


def _show_climb_map(climb, ride_chunks):
    def position(point):
        return [point.longitude / 1_000_000, point.latitude / 1_000_000]

    line = [position(point) for point in climb.points]
    ends = [{"position": line[0], "label": "Start"}, {"position": line[-1], "label": "Top"}]
    layers = [
        pdk.Layer(
            "PathLayer", data=[{"path": [position(point) for point in chunk]} for chunk in ride_chunks],
            get_path="path", get_color=[70, 90, 160, 120], width_min_pixels=2,
        ),
        pdk.Layer(
            "PathLayer", data=[{"path": line}], get_path="path",
            get_color=[220, 60, 30], width_min_pixels=5,
        ),
        pdk.Layer(
            "ScatterplotLayer", data=ends, get_position="position",
            get_fill_color=[20, 20, 20], radius_min_pixels=6, radius_max_pixels=6,
        ),
        pdk.Layer(
            "TextLayer", data=ends, get_position="position", get_text="label",
            get_size=15, get_color=[20, 20, 20], get_pixel_offset=[0, -16],
            background=True, get_background_color=[255, 255, 255, 220],
        ),
    ]
    view = pdk.data_utils.compute_view(line)
    view.zoom = max(10, min(view.zoom, 15))
    st.pydeck_chart(
        pdk.Deck(layers=layers, initial_view_state=view, map_style=None),
        height=400,
        alt=(
            f"Map of the {climb.distance_m / 1000:.2f} km climb, from its start to the top, "
            "with the rest of the ride"
        ),
    )
    st.caption(
        "The thick line is the climb, from Start to Top; the thin line is the rest of the ride. "
        "Drag to move and scroll to zoom for place names."
    )


def _climb_results(reference, by_id, backup, backup_version):
    query = (str(backup), backup_version, tuple(sorted(by_id)), reference)
    attempts = sorted(cached_climb_matches(*query), key=lambda item: item.points[0].time_ms, reverse=True)
    return (
        [_climb_result_row(attempt, by_id) for attempt in attempts],
        [_climb_result_row(climb, by_id) for climb in cached_similar_climbs(*query)],
    )


def _show_climb_results(rows, similar_rows):
    _show_climb_progress(rows, similar_rows)
    st.markdown("#### Possible attempts on the same climb")
    if rows:
        st.dataframe(
            rows, hide_index=True,
            alt="Recorded attempts on the selected climb, with elapsed time and speed.",
        )
        st.caption(
            f"{len(rows)} possible attempt(s). Elapsed time includes any recorded "
            "stops; GPS and elevation noise can shift boundaries. Start GPS km is measured "
            "along valid track points and may exclude gaps. Gaps over 30 seconds can split "
            "an attempt; overlapping recordings can appear separately. Review matches before comparing."
        )
    else:
        st.info("No complete matching attempts were found for this climb.")
    st.markdown("#### Other climbs with a similar profile")
    st.caption(
        "Detected climbs within 25% of the selected distance and 2 percentage points "
        "of its average gradient, closest profiles first. These can be different hills "
        "or repeats that GPS matching missed; they are not confirmed as the same route."
    )
    if similar_rows:
        st.dataframe(
            similar_rows, hide_index=True,
            alt="Other detected climbs with similar distance and average gradient.",
        )
    else:
        st.info("No other detected climbs with a similar profile were found.")


def _show_saved_climbs(saved, saved_path, by_id, backup, backup_version):
    if not saved:
        st.info("No climbs saved yet. Choose A ride, pick a detected climb and name it.")
        return
    st.dataframe(
        [
            {
                "Climb": name,
                "Distance (km)": round(climb.distance_m / 1000, 2),
                "Ascent (m)": round(climb.gain_m),
                "Category": climb_category(climb.distance_m, climb.gain_m),
            }
            for name, climb in saved.items()
        ],
        hide_index=True, alt="Saved climbs with their distance, ascent and category.",
    )
    pending_name = st.session_state.pop("renamed_saved_climb", None)
    if pending_name in saved:
        st.session_state["saved_climb_name"] = pending_name
    name = st.selectbox(
        "Saved climb", list(saved), index=None, key="saved_climb_name",
        format_func=lambda name: _climb_choice_label(
            name, saved[name].distance_m / 1000, saved[name].gain_m,
        ),
        placeholder="Search or choose a saved climb",
        help="Click and type to search climbs by name or details.",
    )
    if name is None:
        st.info("Choose a saved climb to search its ride history.")
        return
    with st.form("rename_saved_climb_form", border=False):
        renamed = st.text_input("Rename this climb", value=name, key=f"rename_climb_{name}")
        rename_requested = st.form_submit_button("Rename climb")
    if rename_requested:
        try:
            rename_climb(saved_path, name, renamed)
        except (OSError, ValueError) as exc:
            st.error(f"Could not rename this climb: {exc}")
        else:
            st.session_state["renamed_saved_climb"] = renamed.strip()
            st.rerun()
    source_id = saved[name].session_id
    ride_tracks = cached_recorded_tracks(
        str(backup), backup_version, (source_id,) if source_id in by_id else (),
    )
    _show_climb_map(saved[name], ride_tracks.get(source_id, []))
    with st.spinner("Comparing this climb with recorded GPS tracks..."):
        rows, similar_rows = _climb_results(saved[name], by_id, backup, backup_version)
    _show_climb_results(rows, similar_rows)
    with st.popover("Remove this climb"):
        st.write(f"Remove {name!r} from your saved climbs? Your rides are not changed.")
        if st.button("Yes, remove it", key="remove_saved_climb"):
            remove_climb(saved_path, name)
            st.rerun()


def _show_climb_in_ride(saved_path, by_id, backup, backup_version):
    chosen_id = st.selectbox(
        "Ride containing the climb",
        list(by_id),
        format_func=lambda source_id: (
            f"{by_id[source_id].start:%Y-%m-%d} — {by_id[source_id].title} (#{source_id})"
            + (
                f" — {by_id[source_id].distance_km:.1f} km"
                if by_id[source_id].distance_km is not None
                else " — distance unavailable"
            )
        ),
        key="repeat_climb_ride",
    )
    with st.spinner("Finding climbs in this ride..."):
        tracks = cached_recorded_tracks(str(backup), backup_version, (chosen_id,))
        climbs = detect_climbs(chosen_id, tracks.get(chosen_id, []))
    if not climbs:
        st.info("No climbs meeting the detection thresholds were found in this ride.")
        return
    chosen = st.selectbox(
        "Detected climb",
        list(range(len(climbs))),
        format_func=lambda index: (
            f"Climb {index + 1} — after GPS km {climbs[index].points[0].distance_m / 1000:.1f}, "
            f"{climbs[index].distance_m / 1000:.2f} km, "
            f"{climbs[index].gain_m:.0f} m ascent, "
            f"{climbs[index].gain_m * 100 / climbs[index].distance_m:.1f}% average gradient, "
            f"{climb_category(climbs[index].distance_m, climbs[index].gain_m)}"
        ),
        index=None,
        key=f"repeat_climb_candidate_{chosen_id}",
    )
    if chosen is None:
        st.info("Choose a detected climb to see it and find comparisons.")
        return
    reference = climbs[chosen]
    _show_climb_map(reference, tracks[chosen_id])
    name_key = (
        f"new_climb_name_{chosen_id}_"
        f"{reference.points[0].time_ms}_{reference.points[-1].time_ms}"
    )
    _show_climb_name_suggestion(reference, name_key, f"suggest_{name_key}")
    with st.form("save_climb_form", clear_on_submit=True, border=False):
        name = st.text_input(
            "Name this climb", placeholder="For example, the hill past the pub", key=name_key,
        )
        submitted = st.form_submit_button("Save climb", icon=":material/bookmark_add:")
    if submitted:
        try:
            saved_name = save_climb(saved_path, name, reference)
        except ValueError as exc:
            st.error(str(exc))
        else:
            st.success(f"Saved {saved_name!r}. Find it under Saved climbs.")
    signature = ("progress", backup_version, chosen_id, reference.points[0].time_ms, reference.points[-1].time_ms)
    if st.button("Find climb comparisons", key="find_climb_attempts"):
        with st.spinner("Comparing this climb with recorded GPS tracks..."):
            rows, similar_rows = _climb_results(reference, by_id, backup, backup_version)
        st.session_state["repeat_climb_results"] = {
            "signature": signature, "rows": rows, "similar_rows": similar_rows,
        }
    result = st.session_state.get("repeat_climb_results")
    if result and result["signature"] == signature:
        _show_climb_results(result["rows"], result["similar_rows"])


def show_repeated_climbs(rides, backup):
    st.header("Compare climbs")
    st.caption(
        "Track your saved climbs, or choose any detected climb in a ride, to find attempts "
        "on the same route and other climbs with a similar profile. The first history search "
        "may take a while."
    )
    st.caption(
        "Detected climbs are at least 250 m long, gain at least 15 m, and average "
        "at least 3% using smoothed elevation."
    )
    st.caption("Categories are Strava-style estimates based on net gain; Uncat means uncategorised.")
    dated = [ride for ride in rides if ride.start is not None and ride.start.date() <= date.today()]
    if not dated:
        st.info("No dated rides are available for climb comparisons.")
        return
    by_id = {ride.source_id: ride for ride in dated}
    saved_path = backup.parent / "saved-climbs.yaml"
    try:
        saved = load_saved_climbs(saved_path)
        if "climb_source" not in st.session_state:
            st.session_state["climb_source"] = "Saved climbs" if saved else "A ride"
        source = st.segmented_control(
            "Climb from", ["Saved climbs", "A ride"], key="climb_source", required=True,
        )
        stat = backup.stat()
        backup_version = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        if source == "Saved climbs":
            _show_saved_climbs(saved, saved_path, by_id, backup, backup_version)
        else:
            _show_climb_in_ride(saved_path, by_id, backup, backup_version)
    except (OSError, ValueError, sqlite3.Error) as exc:
        st.error(f"Could not compare individual climbs: {exc}")


def show_recent_climbs(rides, bikes, backup):
    st.header("Recent climbs")
    st.write("**Uphill and downhill speed by gradient**")
    st.caption(
        "Compare equal-length periods. Gradient and speed come from approximately 200 m GPS "
        "sections and are estimates. Negative gradients are downhill; positive gradients are uphill."
    )
    if not rides:
        st.info("No rides are available for climbing analysis.")
        return
    today = date.today()
    now = datetime.now().astimezone().timestamp()
    dated = [ride for ride in rides if ride.start is not None and ride.start.date() <= today]
    if not dated:
        st.info("No dated rides are available for climbing analysis.")
        return

    categories = sorted({ride.category for ride in dated}, key=str.casefold)
    selected_categories = st.multiselect(
        "Ride categories", categories, default=categories, key="climb_categories",
    )
    bike_options = {}
    if bikes is not None:
        for ride in dated:
            bike = bikes.get(ride.source_id)
            if bike:
                bike_options[str(bike.source_id)] = f"{bike.name} (#{bike.source_id})"
            else:
                bike_options["unknown"] = "Bike unavailable"
        selected_bikes = st.multiselect(
            "Bikes", sorted(bike_options, key=lambda key: bike_options[key].casefold()),
            default=sorted(bike_options, key=lambda key: bike_options[key].casefold()),
            format_func=bike_options.get, key="climb_bikes",
        )
    else:
        selected_bikes = []
        st.caption("Bike details are unavailable in this backup.")

    comparison_days = st.selectbox(
        "Comparison period", [28, 84, 365], index=1,
        format_func=lambda days: f"{days} days", key="climbing_period",
    )
    options = comparison_periods(today, comparison_days, min(ride.start.date() for ride in dated))
    chosen = st.multiselect(
        "Periods to compare", list(options), default=["Recent", "Previous"],
        key="climbing_comparison_periods",
    )
    if not chosen:
        st.info("Select at least one period to compare.")
        return

    ranges = {label: options[label] for label in chosen}

    def bike_key(ride):
        bike = bikes.get(ride.source_id) if bikes is not None else None
        return str(bike.source_id) if bike else "unknown"

    matching = [
        ride for ride in dated
        if any(start <= ride.start.date() <= end for start, end in ranges.values())
        and ride.category in selected_categories
        and (bikes is None or bike_key(ride) in selected_bikes)
    ]
    overlapping_ids = {ride.source_id for pair in overlapping_rides(dated) for ride in pair}
    excluded = [
        ride for ride in matching
        if ride.source_id in overlapping_ids or ride.elapsed_ms is None
        or ride.start.timestamp() + ride.elapsed_ms / 1000 > now
    ]
    if excluded:
        st.warning(
            f"Excluded {len(excluded)} ride(s) with overlapping recordings, missing duration, "
            "or an unfinished timestamp from the climbing comparison."
        )
    matching = [ride for ride in matching if ride not in excluded]
    period_ids = {
        label: tuple(ride.source_id for ride in matching if start <= ride.start.date() <= end)
        for label, (start, end) in ranges.items()
    }
    st.caption(
        "; ".join(f"{label}: {start} to {end}" for label, (start, end) in ranges.items()) + ". "
        "Each ride has equal weight within a gradient band."
    )
    try:
        stat = backup.stat()
        with st.spinner("Analysing GPS tracks..."):
            sections = cached_climbing_sections(
                str(backup), (stat.st_ino, stat.st_size, stat.st_mtime_ns, ANALYSIS_VERSION),
                tuple(sorted({ride.source_id for ride in matching})),
            )
        comparison = compare_climbing(sections, period_ids)
        chart_rows = climbing_chart_rows(comparison, chosen)
        if chart_rows:
            base = alt.Chart(alt.Data(values=chart_rows)).encode(
                x=alt.X("Gradient midpoint (%):Q", scale=alt.Scale(domain=[-20, 20])),
                y=alt.Y("Speed (km/h):Q"),
                color=alt.Color("Period:N", sort=chosen),
                tooltip=["Period:N", "Gradient:N", "Speed (km/h):Q", "Rides:Q", "Sections:Q"],
            )
            lines = base.mark_line().encode(detail="Run:N", strokeDash=alt.StrokeDash("Period:N", sort=chosen))
            points = base.mark_point(filled=True).encode(shape=alt.Shape("Period:N", sort=chosen))
            st.altair_chart(
                lines + points,
                alt="Typical uphill and downhill speeds by gradient across the selected periods",
            )
        else:
            st.info("Not enough rides with usable gradient sections to draw a comparison yet.")
        if sections:
            st.dataframe(
                comparison, hide_index=True,
                alt="Uphill and downhill speed and sample counts by gradient for each period",
            )
        else:
            st.info("No usable uphill or downhill sections were found for these rides.")
        st.caption(
            "The vertical axis shows speed (km/h), not distance. Points require at least three rides "
            "in a band; lines break where data is insufficient. The horizontal axis shows each band's "
            "midpoint; the table includes smaller samples. Each value is the median of per-ride median "
            "speeds. Stops, terrain, wind, traffic, bike and GPS elevation errors can affect results; "
            "a faster descent does not necessarily mean better or safer descending. Walking cannot be "
            "identified separately. A band includes its lower bound but not its upper bound."
        )
    except (OSError, ValueError, sqlite3.Error) as exc:
        st.error(f"Could not analyse climbing tracks: {exc}")


def show_dashboard(data_dir, plans_dir, plans, credentials_json):
    st.header("Recent rides")
    st.caption("Refresh and review recent activity, then sync rides and completed targets.")
    if st.button("Refresh sessions"):
        try:
            service = drive_service(credentials_json, data_dir)
            _, metadata, changed = refresh_sessions_backup(service, data_dir)
            st.success(
                f"{'Downloaded' if changed else 'Already up to date'}; "
                f"Drive modified time: {metadata['modifiedTime']}"
            )
        except (OSError, ValueError, sqlite3.Error, GoogleAuthError, HttpError, webbrowser.Error) as exc:
            st.error(f"Could not refresh the sessions backup: {exc}")

    sync_area = st.container()
    backup = data_dir / "backuped_sessions.db"
    rides = None
    if backup.is_file():
        try:
            metadata = data_dir / "sessions-backup.json"
            if metadata.is_file():
                st.caption(f"Sessions backup modified in Google Drive: {json.loads(metadata.read_text())['modifiedTime']}")
            else:
                st.warning("The sessions backup has no timestamp; its freshness is unknown.")
            rides = rides_from_backup(backup)
        except (OSError, ValueError, KeyError, OverflowError, sqlite3.Error) as exc:
            st.error(f"Could not read the sessions backup for daily review: {exc}")
    else:
        st.info("Refresh the sessions backup to review rides.")

    active_id = next((item[0] for item in plans if item[2] == "active"), None)
    weeks = None
    plan_name = None
    lunch_stop_minutes = DEFAULT_LUNCH_STOP_MINUTES
    if active_id:
        try:
            plan_name, _, payload = load_plan(plans_dir, active_id)
            weeks = build_plan(payload["settings"], payload["route"])
            lunch_stop_minutes = payload["settings"]["lunchStopMinutes"]
        except (OSError, ValueError, yaml.YAMLError) as exc:
            st.error(f"Could not build the active plan: {exc}")
    else:
        st.info("Save an active plan to compare rides with targets.")

    progress = week_progress(weeks, rides) if weeks is not None and rides is not None else []
    if progress:
        today = date.today()
        current = next((item for item in progress if item["week"]["start"] <= today.isoformat() <= item["week"]["end"]), None)
        if current:
            week = current["week"]
            st.subheader(f"This week: {current['total_km']:.1f} / {week['distance_km']:g} km")
            st.caption("Recorded in the cached backup; refresh for the latest rides.")
            st.write(
                f"Long ride: {current['long_ride_km']:.1f} / {week['long_ride_km']:g} km · "
                f"Training ride: {current['second_ride_km']:.1f} / {week['second_ride_km']:g} km · "
                f"Commutes: {current['normal_commutes']} normal, {current['long_commutes']} long"
            )
            st.caption(
                f"Commute distance: {current['commute_km']:.1f} / {week['commute_km']:g} km; "
                f"planned: {week['standard_commute_count']} normal and {week['long_commute_count']} long."
            )
            ascent_target = week.get("weekly_ascent_target_m")
            if ascent_target is None:
                st.caption("Weekly ascent target is unavailable because route ascent is not available.")
            elif current["climb_eligible_rides"]:
                st.caption(
                    f"Recorded non-commute ascent: {current['total_ascent_m']:,.0f} / "
                    f"{ascent_target:,.0f} m; ascent recorded for "
                    f"{current['known_ascent_rides']}/{current['climb_eligible_rides']} rides."
                )
            elif current["rides"]:
                st.caption(
                    f"Weekly ascent target: {ascent_target:,.0f} m; no non-commute rides recorded yet."
                )
            else:
                st.caption(f"Weekly ascent target: {ascent_target:,.0f} m; no rides recorded yet.")
            ascent = current["long_ride_ascent_m"]
            target_ascent = week["long_ride_ascent_m"]
            st.caption(
                f"Longest ride ascent: {f'{ascent:g} m' if ascent is not None else 'unavailable'}; "
                f"target: {f'{target_ascent:g} m' if target_ascent is not None else 'unavailable'}. "
                "Commutes are excluded from the weekly climb target and progress."
            )
        else:
            st.info("Today is outside the active plan.")
        if any(item["unplaced"] or item["incomplete"] or item["overlaps"] for item in progress):
            st.warning(
                "Some rides have missing dates, distance or duration, have not ended, or overlap. "
                "Affected totals may be inaccurate and their targets will not be automatically completed."
            )
            problem_ids = sorted({
                ride.source_id
                for item in progress
                for ride in (
                    item["unplaced"] + item["incomplete"]
                    + [ride for pair in item["overlaps"] for ride in pair]
                )
            })
            st.caption("Rides to review: " + ", ".join(f"#{source_id}" for source_id in problem_ids))
        completed_weeks = [item for item in progress if item["week"]["start"] <= today.isoformat()][-8:]
        if completed_weeks:
            st.subheader("Recent weekly progress")
            rows = [{
                "Week starting": item["week"]["start"],
                "Recorded km": round(item["total_km"], 1),
                "Target km": item["week"]["distance_km"],
                "Rides": len(item["rides"]),
                "Status": "Review data" if item["unplaced"] or item["incomplete"] or item["overlaps"] else "Ready",
            } for item in completed_weeks]
            if len(rows) > 1:
                st.line_chart(rows, x="Week starting", y=["Recorded km", "Target km"])
            st.dataframe(list(reversed(rows)), hide_index=True)

    if rides is not None:
        if not rides:
            st.info("No rides were found in the backup.")
        else:
            try:
                bikes = bikes_from_backup(backup)
                show_ride_reporting(rides, bikes, backup)
            except (OSError, ValueError, sqlite3.Error) as exc:
                st.error(f"Could not build ride reports: {exc}")

    with sync_area.expander("Sync completed rides to Google Calendar"):
        st.caption(
            "Creates events for rides from the selected date onward. Existing ride events are never changed. "
            "Select an earlier date only if you want to backfill history."
        )
        try:
            calendar_default = last_calendar_id(data_dir)
        except (OSError, ValueError, TypeError) as exc:
            st.error(f"Could not read the saved Calendar ID: {exc}")
            calendar_default = "primary"
        calendar_id = st.text_input(
            "Calendar ID", value=calendar_default, key="daily_calendar_id",
        )
        try:
            first_date = calendar_start_date(data_dir, calendar_id)
        except (OSError, ValueError, TypeError) as exc:
            st.error(f"Could not read the Calendar sync start date: {exc}")
            first_date = date.today()
        since = st.date_input(
            "First ride date to sync", value=first_date, key=f"daily_calendar_since_{calendar_id}",
        )
        if st.button("Sync new rides to Google Calendar", disabled=rides is None):
            try:
                service = calendar_service(credentials_json, data_dir)
                created, existing = sync_ride_events(service, data_dir, calendar_id, rides, progress, since)
                st.success(f"Google Calendar: {created} ride events created; {existing} already existed.")
                if any(ride.start is None for ride in rides):
                    st.warning("Rides without a start date were not synced.")
            except (OSError, ValueError, GoogleAuthError, HttpError, webbrowser.Error) as exc:
                st.error(f"Could not sync rides to Google Calendar: {exc}. Some rides may already have been synced.")
        if (data_dir / "calendar-token.json").exists() and st.button("Forget Google Calendar authorization"):
            try:
                (data_dir / "calendar-token.json").unlink()
                st.success("Local Calendar token removed. Revoke access in your Google account to fully disconnect.")
            except OSError as exc:
                st.error(f"Could not remove Google Calendar authorization: {exc}")

    with sync_area.expander("Sync and complete Google Tasks"):
        st.caption(
            "Updates active-plan targets and completes those met by recorded rides. "
            "Manual completions are preserved; uncertain weeks are not automatically completed."
        )
        if st.button("Sync targets and complete met tasks", disabled=not progress):
            try:
                targets = planned_tasks(active_id, plan_name, weeks)
                service = tasks_service(credentials_json, data_dir)
                created, updated, stale = sync_tasks(service, data_dir, targets)
                count = complete_tasks(service, data_dir, targets, completed_target_keys(active_id, progress))
                st.success(
                    f"Google Tasks: {created} created, {updated} updated, {count} completed."
                )
                if stale:
                    st.warning(f"{stale} old target(s) were not deleted; review them in Google Tasks.")
            except (OSError, ValueError, GoogleAuthError, HttpError, webbrowser.Error) as exc:
                st.error(f"Could not sync Google Tasks: {exc}. Some targets may already have been synced.")


def show_route_suggestions_page(data_dir, plans_dir, plans):
    st.header("Suggest a ride")
    backup = data_dir / "backuped_sessions.db"
    rides = None
    if backup.is_file():
        try:
            rides = rides_from_backup(backup)
        except (OSError, ValueError, OverflowError, sqlite3.Error) as exc:
            st.error(f"Could not read the sessions backup for route suggestions: {exc}")

    active_id = next((item[0] for item in plans if item[2] == "active"), None)
    if not active_id:
        st.info("Save and activate a training plan to suggest a route for its next target.")
        return
    try:
        plan_name, _, payload = load_plan(plans_dir, active_id)
        weeks = build_plan(payload["settings"], payload["route"])
        lunch_stop_minutes = payload["settings"]["lunchStopMinutes"]
        slowdown_percent = payload["settings"]["slowdownPercent"]
    except (OSError, ValueError, KeyError, yaml.YAMLError) as exc:
        st.error(f"Could not load the active plan for route suggestions: {exc}")
        return

    progress = week_progress(weeks, rides) if rides is not None else []
    _show_route_suggestions(
        data_dir, active_id, weeks, rides, progress, lunch_stop_minutes, slowdown_percent
    )
    if plan_name:
        st.caption(f"Suggestions use the active plan: {plan_name}.")


def show_plan_ride_page(data_dir, plans_dir, plans):
    st.header("Plan Ride")
    active_id = next((item[0] for item in plans if item[2] == "active"), None)
    if not active_id:
        st.info("Save and activate a plan to use its event route and settings as the default.")
        return

    try:
        plan_name, _, payload = load_plan(plans_dir, active_id)
        route_data = payload["route"]
        route = Route(
            name=route_data["name"],
            distance_km=route_data["distance_km"],
            ascent_m=route_data["ascent_m"],
            source=route_data["source"],
            source_id=route_data.get("source_id"),
        )
        event_date = payload["settings"]["event_date"]
        lunch_stop_minutes = payload["settings"]["lunchStopMinutes"]
        slowdown_percent = payload["settings"]["slowdownPercent"]
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as exc:
        st.error(f"Could not load the active plan's target event: {exc}")
        return

    route_options = {"active": route_data}
    routes_backup = data_dir / "backup_routes.db"
    try:
        if routes_backup.is_file():
            route_options.update({
                item.source_id: item
                for item in routes_from_backup(routes_backup)
                if item.source_id is not None
            })
        else:
            st.info("Refresh the routes backup in Training plan to choose another saved route.")
    except (OSError, ValueError, sqlite3.Error) as exc:
        st.error(f"Could not load saved routes for Plan Ride: {exc}")

    labels = {
        "active": f"Active plan event — {route.name}",
        **{
            source_id: f"{item.name} — {item.distance_km:.1f} km"
            for source_id, item in route_options.items() if source_id != "active"
        },
    }
    if st.session_state.get("plan_ride_selected_route") not in route_options:
        st.session_state["plan_ride_selected_route"] = "active"
    selected_route_id = st.selectbox(
        "Route to plan",
        list(route_options),
        format_func=labels.get,
        key="plan_ride_selected_route",
    )
    active_route = selected_route_id == "active"
    if active_route:
        route_data = route_options["active"]
        route = Route(
            name=route_data["name"], distance_km=route_data["distance_km"],
            ascent_m=route_data["ascent_m"], source=route_data["source"],
            source_id=route_data.get("source_id"),
        )
        ride_payload = payload
        ride_plan_id = active_id
        excluded_session_ids = {
            int(item["source_id"])
            for item in route_data.get("sessions", [])
            if item.get("source_id") is not None and str(item["source_id"]).isdigit()
        }
        source_id = route_data.get("source_id")
        if route.source == "BikeComputer sessions backup" and source_id and str(source_id).isdigit():
            excluded_session_ids.add(int(source_id))
    else:
        route = route_options[selected_route_id]
        route_data = asdict(route)
        ride_payload = {
            **payload,
            "route": route_data,
            "settings": {**payload["settings"], "planName": route.name},
        }
        ride_plan_id = f"plan-ride-route-{selected_route_id}"
        excluded_session_ids = set()

    ascent_text = f"{route.ascent_m:.0f} m" if route.ascent_m is not None else "ascent unavailable"
    st.caption(
        f"{'Active plan ' + plan_name if active_route else 'Selected saved route'}: "
        f"{route.name} · {route.distance_km:.1f} km · {ascent_text} · event date {event_date}. "
        "Planning another route does not change the active training plan."
    )
    # The profile sets the pace, so it is built first but shown below the estimate.
    estimate_area = st.container()
    climbs, speed = [], None
    if route.source == "BikeComputer routes backup" and route.source_id:
        climbs, speed = _show_route_profile(data_dir, route, excluded_session_ids)
    with estimate_area:
        prediction = show_event_prediction(
            route,
            data_dir / "backuped_sessions.db",
            excluded_session_ids,
            lunch_stop_minutes,
            slowdown_percent,
            speed,
        )
    if prediction is not None:
        _show_route_card(data_dir, ride_plan_id, ride_payload, route, prediction, climbs)
    elif active_route and route_data.get("sessions"):
        try:
            _, session_climbs, _ = _route_recorded_features(data_dir, route_data["sessions"])
            _show_route_climb_names(data_dir, route, session_climbs, "active_sessions")
        except (OSError, ValueError, sqlite3.Error) as exc:
            st.error(f"Could not load climbs from the selected rides: {exc}")


def show_recent_climbs_page(data_dir):
    backup = data_dir / "backuped_sessions.db"
    if not backup.is_file():
        st.info("Refresh the sessions backup in Recent rides to review climbs.")
        return
    try:
        rides = rides_from_backup(backup)
        bikes = bikes_from_backup(backup) if rides else None
    except (OSError, ValueError, sqlite3.Error) as exc:
        st.error(f"Could not load recent rides for climbing analysis: {exc}")
        return
    show_recent_climbs(rides, bikes, backup)


def show_compare_climbs_page(data_dir):
    backup = data_dir / "backuped_sessions.db"
    if not backup.is_file():
        st.info("Refresh the sessions backup in Recent rides to compare climbs.")
        return
    try:
        rides = rides_from_backup(backup)
    except (OSError, ValueError, sqlite3.Error) as exc:
        st.error(f"Could not load rides for climb comparisons: {exc}")
        return
    show_repeated_climbs(rides, backup)
