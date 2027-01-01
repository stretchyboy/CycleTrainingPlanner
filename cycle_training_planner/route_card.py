"""Credit-card sized route card: one portrait face, or two matching ones if it needs turning."""

from datetime import timedelta
from html import escape
import json
from math import ceil

from .prediction import _moving_hours
from .recurring_climbs import _point_distance, climb_category, detect_climbs
from .route_geometry import point_at_km, simplify_distances


RECORDED_STOP_MINUTES = 4
MERGE_STOP_KM = 1
BRIDGE_METRES = 100
MIN_CARD_GAIN = 40
FACE_ROWS = 22
# Average character widths for Arial, as a fraction of the font size.
CHAR_EM, BOLD_CHAR_EM, CELL_PADDING_EM = 0.57, 0.62, 0.2
CARD_WIDTH_MM, CARD_HEIGHT_MM, CARD_PADDING_MM, TITLE_MM = 53.98, 85.6, 1.0, 4.2
CARD_CORNER_RADIUS_MM = 3.18
LINE_HEIGHT = 1.2
COLUMNS = ("Dist", "Left", "What", "Time")
# Conservative Arial header widths, in em.
HEADER_WIDTH_EM = {"Dist": 1.98, "Left": 1.94, "What": 2.55, "Time": 2.42}
DRINK_BREAK_MINUTES = 5
MARKER_KM = 50
MEAL_SEARCH_KM = 25


def event_features(tracks, sessions):
    """Find stops and climbs, by route distance, in the recordings that make up a route."""
    stops, climbs, offset_km = [], [], 0.0
    for session in sorted(sessions, key=lambda item: item["start_ms"] or 0):
        session_id = int(session["source_id"])
        chunks = tracks.get(session_id, [])
        if chunks and chunks[-1][-1].distance_m > 0:
            # GPS distance misses gaps in the recording, so stretch it to the ride's distance.
            scale = session["distance_km"] / (chunks[-1][-1].distance_m / 1000)

            def route_km(point):
                return offset_km + point.distance_m / 1000 * scale

            points = [point for chunk in chunks for point in chunk]
            for before, after in zip(points, points[1:]):
                minutes = (after.time_ms - before.time_ms) / 60_000
                if minutes < RECORDED_STOP_MINUTES:
                    continue
                if stops and route_km(before) - stops[-1]["km"] <= MERGE_STOP_KM:
                    stops[-1]["minutes"] += minutes
                else:
                    stops.append({"km": route_km(before), "minutes": minutes})

            # A pause at a junction splits a recording; rejoin it so climbs stay whole.
            joined = [list(chunks[0])]
            for chunk in chunks[1:]:
                if _point_distance(joined[-1][-1], chunk[0]) <= BRIDGE_METRES:
                    joined[-1].extend(chunk)
                else:
                    joined.append(list(chunk))
            for climb in detect_climbs(session_id, [tuple(chunk) for chunk in joined]):
                if climb.gain_m >= MIN_CARD_GAIN:
                    climbs.append({
                        "km": route_km(climb.points[0]),
                        "length_km": climb.distance_m / 1000,
                        "gain_m": climb.gain_m,
                        "gradient": climb.gain_m * 100 / climb.distance_m,
                        "elevation_start": climb.points[0].elevation,
                        "elevation_end": climb.points[-1].elevation,
                        "reference": climb,
                    })
        offset_km += session["distance_km"]
    return stops, climbs


def recorded_route_track(tracks, sessions):
    """Build a continuous line using the same per-session distance scale as event_features."""
    points, offset = [], 0.0
    for session in sorted(sessions, key=lambda item: item["start_ms"] or 0):
        chunks = tracks.get(int(session["source_id"]), [])
        if not chunks or chunks[-1][-1].distance_m <= 0:
            raise ValueError("A selected ride has no usable GPS track.")
        for chunk in chunks:
            if points and _point_distance(points[-1][1], chunk[0]) > BRIDGE_METRES:
                raise ValueError("The selected rides have disconnected GPS tracks.")
            points.extend(
                (offset + point.distance_m / chunks[-1][-1].distance_m * session["distance_km"], point)
                for point in chunk
            )
        offset += session["distance_km"]
    return simplify_distances([
        (km, point.latitude / 1_000_000, point.longitude / 1_000_000, point.elevation)
        for km, point in points
    ])


def default_stops(recorded, distance_km, lunch_minutes):
    stops = [
        {"km": round(stop["km"], 1), "label": "Stop", "minutes": 5 * ceil(stop["minutes"] / 5)}
        for stop in recorded
        # Standing around at the start or finish is not a stop on the ride.
        if MERGE_STOP_KM < stop["km"] < distance_km - MERGE_STOP_KM
    ]
    meals = []
    if distance_km >= 100 and lunch_minutes:
        meals.append((80, lunch_minutes, "Lunch"))
    if distance_km >= 200:
        meals.append((160, 30, "Tea"))
    for target, minutes, label in meals:
        nearby = [
            stop for stop in stops
            if stop["label"] == "Stop" and abs(stop["km"] - target) <= MEAL_SEARCH_KM
        ]
        if nearby:
            stop = max(nearby, key=lambda item: (item["minutes"], -abs(item["km"] - target)))
            stop.update(label=label, minutes=max(stop["minutes"], minutes))
        else:
            stops.append({"km": float(target), "label": label, "minutes": minutes})
    return sorted(stops, key=lambda stop: stop["km"])


class Timetable:
    """Cautious arrival times from a moving pace, the listed stops and hourly drink breaks."""

    def __init__(self, start, stops, distance_km, speed_kph, slowdown_percent, drink_breaks=True):
        self.start = start
        self.distance_km = distance_km
        self.speed_kph = speed_kph
        self.slowdown_percent = slowdown_percent
        self.stops = sorted(stops, key=lambda stop: stop["km"])
        self.drink_hours = []
        if drink_breaks:
            windows = [
                (self._moving(stop["km"]) - 0.5, self._moving(stop["km"]) + stop["minutes"] / 60)
                for stop in self.stops
            ]
            self.drink_hours = [
                hour for hour in range(1, int(self._moving(distance_km) - 0.25) + 1)
                if not any(first <= hour <= last for first, last in windows)
            ]

    def _moving(self, km):
        return _moving_hours(km, self.speed_kph, self.slowdown_percent)

    def arrival(self, km):
        moving = self._moving(km)
        minutes = sum(stop["minutes"] for stop in self.stops if stop["km"] < km)
        minutes += DRINK_BREAK_MINUTES * sum(hour < moving for hour in self.drink_hours)
        return self.start + timedelta(hours=moving, minutes=minutes)

    def clock(self, moment):
        days = (moment.date() - self.start.date()).days
        return f"{moment:%H:%M}" + (f" +{days}" if days else "")

    def elapsed(self, moment):
        minutes = round((moment - self.start).total_seconds() / 60)
        return f"{minutes // 60}:{minutes % 60:02d}"

    def climb_minutes(self, climb):
        start = climb["km"]
        end = start + climb["length_km"]
        hours = self._moving(end) - self._moving(start)
        if climb.get("speed_kph"):
            hours *= self.speed_kph / climb["speed_kph"]
        return max(1, round(hours * 60))

    def rows(self):
        """Start, stops, distance markers and finish, in route order."""
        entries = [(stop["km"], stop["label"], stop["minutes"]) for stop in self.stops]
        for marker in range(MARKER_KM, int(self.distance_km), MARKER_KM):
            if all(abs(marker - stop["km"]) > 5 for stop in self.stops):
                entries.append((float(marker), "", 0))
        rows = [{"km": 0.0, "what": "Start", "time": self.elapsed(self.start), "stop": True}]
        for km, label, minutes in sorted(entries):
            rows.append({
                "km": km, "what": f"{label} {minutes}m" if minutes else label,
                "time": self.elapsed(self.arrival(km)), "stop": bool(label or minutes),
            })
        rows.append({
            "km": self.distance_km, "what": "Finish",
            "time": self.elapsed(self.arrival(self.distance_km)), "stop": True,
        })
        return rows


def turn_stop(stops, distance_km, turn_km=None):
    """The stop where the card is turned over: the chosen one, lunch, or the nearest to half way."""
    if not stops:
        return None
    if turn_km is None:
        lunch = next((stop for stop in stops if stop["label"].casefold() == "lunch"), None)
        if lunch:
            return lunch
        turn_km = distance_km / 2
    return min(stops, key=lambda stop: abs(stop["km"] - turn_km))


def _climb_rows(timetable, climbs, available_lines):
    biggest = sorted(climbs, key=lambda climb: climb["gain_m"], reverse=True)
    return [
        {
            "km": climb["km"], "what": f"▲ {climb['card_name']}",
            "details": f"{climb['gradient']:.0f}%",
            "climb_name": (
                f"{climb['card_name']} ({climb_category(climb['length_km'] * 1000, climb['gain_m'])})"
            ),
            "climb_length": f"{climb['length_km']:.1f}km",
            "climb_duration": f"~{timetable.climb_minutes(climb)}m",
            "time": timetable.elapsed(timetable.arrival(climb["km"])), "stop": False,
        }
        for climb in biggest[:max(0, available_lines // 2)]
    ]


def face_line_count(face):
    return sum(1 + bool(row.get("details")) for row in face)


def card_faces(timetable, climbs, turn_km=None, capacity=FACE_ROWS):
    """One face if the whole route fits, else two split at the turn-over stop."""
    rows = timetable.rows()
    climbs = [
        {**climb, "card_name": climb.get("name") or f"Climb {index}"}
        for index, climb in enumerate(sorted(climbs, key=lambda item: item["km"]), 1)
    ]
    if len(rows) + 2 * len(climbs) <= capacity:
        # A sort by distance alone keeps a stop ahead of a climb that starts there.
        return [sorted(rows + _climb_rows(timetable, climbs, 2 * len(climbs)), key=lambda row: row["km"])]

    turn = turn_stop(timetable.stops, timetable.distance_km, turn_km)
    split = turn["km"] if turn else timetable.distance_km / 2
    first = [row for row in rows if row["km"] <= split]
    second = [row for row in rows if row["km"] > split]
    if turn:
        leave = timetable.arrival(split) + timedelta(minutes=turn["minutes"])
        second.insert(0, {
            "km": split, "what": f"Leave {turn['label']}", "time": timetable.elapsed(leave), "stop": True,
        })

    faces = []
    for fixed, on_face in (
        (first, [climb for climb in climbs if climb["km"] < split]),
        (second, [climb for climb in climbs if climb["km"] >= split]),
    ):
        added = _climb_rows(timetable, on_face, capacity - len(fixed))
        faces.append(sorted(fixed + added, key=lambda row: row["km"]))
    return faces


def _cells(row, distance_km):
    what = (
        f"▲ {row['details']} {row['climb_length']}"
        if row.get("details") else row["what"]
    )
    return (f"{row['km']:.0f}", f"{distance_km - row['km']:.1f}", what, row["time"])


def _text_width(text, bold=False):
    special_widths = {
        "▲": 1.03, "%": 0.96, "k": 0.55, "m": 0.87, "~": 0.62, " ": 0.31, ".": 0.31, ":": 0.31,
    }
    if text and all((char.isascii() and char.isdigit()) or char in special_widths for char in text):
        return sum(special_widths.get(char, 0.58) for char in text)
    return len(text) * (BOLD_CHAR_EM if bold else CHAR_EM)


def _climb_name_width(name):
    widths = []
    for char in name:
        if char in "W@":
            width = 1.05
        elif char in "Mm":
            width = 0.9
        elif char == "w" or "A" <= char <= "Z":
            width = 0.78
        elif char in " ilI.,:;!'|":
            width = 0.32
        elif char in "frt":
            width = 0.4
        elif char.isascii() and (char.isalnum() or char in "-_/()"):
            width = 0.62
        elif char.isascii():
            width = 1.05
        else:
            width = 1.1
        widths.append(width)
    return sum(widths)


def _fit(faces, titles, distance_km):
    """The largest font (mm) and column widths (%) at which every face's text fits."""
    widths = [HEADER_WIDTH_EM[heading] for heading in COLUMNS]
    name_width = 0
    for row in (row for face in faces for row in face):
        for column, text in enumerate(_cells(row, distance_km)):
            bold = column == 1 or (column == 2 and row["stop"])
            widths[column] = max(widths[column], _text_width(text, bold))
        if row.get("details"):
            name_width = max(name_width, _climb_name_width(row["climb_name"]))
            widths[3] = max(widths[3], _text_width(row["climb_duration"]) + 0.1)
    widths = [width + CELL_PADDING_EM for width in widths]
    widths[2] += max(0, name_width + CELL_PADDING_EM - widths[1] - widths[2])
    inner_width = CARD_WIDTH_MM - 2 * CARD_PADDING_MM
    inner_height = CARD_HEIGHT_MM - 2 * CARD_PADDING_MM - TITLE_MM
    font = min(
        inner_width / sum(widths),
        (inner_height - 0.8) / ((max(face_line_count(face) for face in faces) + 1) * LINE_HEIGHT),
    )
    title_font = min(font, TITLE_MM * 0.95, inner_width / (max(map(len, titles)) * BOLD_CHAR_EM))
    return font, title_font, [100 * width / sum(widths) for width in widths]


def _face(title, rows, distance_km, font, title_font, widths):
    body = []
    for index, row in enumerate(rows):
        done, left, what, when = _cells(row, distance_km)
        stripe = " shaded" if index % 2 else ""
        if row.get("details"):
            what_html = f"▲ {escape(row['details'])} <em>{escape(row['climb_length'])}</em>"
        else:
            what_html = escape(what)
        body.append(
            f"<tr class='{'stop' if row['stop'] else 'climb'}{stripe}'>"
            f"<td>{done}</td><td class='togo'>{left}</td>"
            f"<td class='what'>{what_html}</td><td>{escape(when)}</td></tr>"
        )
        if row.get("details"):
            body.append(
                f"<tr class='climb{stripe}'><td></td>"
                f"<td colspan='2' class='what'>{escape(row['climb_name'])}</td>"
                f"<td><em>{escape(row['climb_duration'])}</em></td></tr>"
            )
    columns = "".join(f"<col style='width:{width:.1f}%'>" for width in widths)
    headings = "".join(
        f"<th class='what'>{name}</th>" if name == "What" else f"<th>{name}</th>" for name in COLUMNS
    )
    return (
        f"<section style='font-size:{font:.3f}mm'>"
        f"<h2 style='font-size:{title_font:.2f}mm'>{escape(title)}</h2><table>"
        f"<colgroup>{columns}</colgroup><thead><tr>{headings}</tr></thead>"
        f"<tbody>{''.join(body)}</tbody></table></section>"
    )


_STYLE = f"""
.route-cards {{ display: flex; font-family: Arial, sans-serif; color: #000; }}
.route-cards section {{ box-sizing: border-box; flex: none; width: {CARD_WIDTH_MM}mm;
  height: {CARD_HEIGHT_MM}mm; padding: {CARD_PADDING_MM}mm; overflow: hidden; background: #fff;
  border: 0.2mm dashed #777; border-radius: {CARD_CORNER_RADIUS_MM}mm; line-height: {LINE_HEIGHT}; }}
.route-cards h2 {{ font-family: Arial, sans-serif; font-weight: bold; line-height: {TITLE_MM}mm;
  margin: 0; padding: 0; white-space: nowrap; overflow: hidden; color: #000; }}
.route-cards table {{ width: 100%; border-collapse: collapse; table-layout: fixed; margin: 0;
  font-size: inherit; }}
.route-cards th, .route-cards td {{ padding: 0 {CELL_PADDING_EM / 2}em; border: 0;
  text-align: right; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; color: #000;
  font-size: inherit; line-height: {LINE_HEIGHT}; vertical-align: top; }}
.route-cards th {{ border-bottom: 0.2mm solid #000; font-weight: bold; }}
.route-cards tbody tr.shaded {{ background: #e8e8e8; }}
.route-cards .what {{ text-align: left; }}
.route-cards .togo, .route-cards tr.stop .what {{ font-weight: bold; }}
.route-cards td em {{ font-style: italic; font-weight: normal; }}
"""


def card_html(title, distance_km, faces):
    titles = [
        f"{number}/{len(faces)} · {title}" if len(faces) > 1 else title
        for number in range(1, len(faces) + 1)
    ]
    font, title_font, widths = _fit(faces, titles, distance_km)
    sections = "".join(
        _face(name, rows, distance_km, font, title_font, widths) for name, rows in zip(titles, faces)
    )
    return f"<style>{_STYLE}</style><div class='route-cards'>{sections}</div>"


def badger_route_json(route, timetable, climbs, track=()):
    """Export the feature format consumed by the Badger 2040 audax app."""
    features = []

    def metadata(item):
        km = item["km"]
        result = {
            "km": round(km, 3), "km_remaining": round(max(0, route.distance_km - km), 3),
            "question": item.get("question") or "", "closing_time": item.get("closing_time") or "",
        }
        coordinates = (
            (item["lat"], item["lon"])
            if item.get("lat") is not None and item.get("lon") is not None
            else point_at_km(track, km)
        )
        if coordinates is not None:
            result.update(lat=coordinates[0], lon=coordinates[1])
        return result

    for stop in timetable.stops:
        feature = {
            "type": stop.get("type", "info"), "name": stop["label"] or "Stop", "dist": round(stop["km"], 3),
            "description": f"{stop['minutes']} min",
            **metadata(stop),
        }
        if "distance_remaining_km" in stop:
            feature.update({
                "dist_remaining": round(stop["distance_remaining_km"], 3),
            })
        features.append(feature)
    for index, climb in enumerate(sorted(climbs, key=lambda item: item["km"]), 1):
        feature = {
            "type": "climb", "name": climb.get("name") or f"Climb {index}",
            "dist_start": round(climb["km"], 3),
            "dist_end": round(climb["km"] + climb["length_km"], 3),
            "length_km": round(climb["length_km"], 3),
            "gain_m": round(climb["gain_m"], 1),
            "avg_gradient_pct": round(climb["gradient"], 1),
            "category": climb_category(climb["length_km"] * 1000, climb["gain_m"]),
            "estimated_minutes": timetable.climb_minutes(climb),
            **metadata(climb),
        }
        if "elevation_start" in climb and "elevation_end" in climb:
            feature.update({
                "elevation_start": round(climb["elevation_start"], 1),
                "elevation_end": round(climb["elevation_end"], 1),
                "gradient_max": "?",
            })
        features.append(feature)
    features.sort(key=lambda feature: feature.get("dist", feature.get("dist_start")))
    features.insert(0, {"type": "start", "name": "Start", "dist": 0})
    features.append({"type": "end", "name": "Finish", "dist": route.distance_km})
    elapsed_hours = (timetable.arrival(route.distance_km) - timetable.start).total_seconds() / 3600
    exported_route = {
        "name": route.name, "length": route.distance_km,
        "speeds": {"min": route.distance_km / elapsed_hours}, "features": features,
    }
    if track:
        exported_route["track"] = track
    return json.dumps({"routes": [exported_route]}, separators=(",", ":"), ensure_ascii=True)


def printable_document(card):
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'><title>Route card</title>"
        "<style>@page { size: A4 portrait; margin: 10mm; } body { margin: 0; } "
        "* { -webkit-print-color-adjust: exact; print-color-adjust: exact; }</style>"
        f"</head><body>{card}</body></html>"
    )
