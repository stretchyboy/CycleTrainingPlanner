import sqlite3
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path


def recent_weekly_distance(path, today=None):
    today = today or date.today()
    start = today - timedelta(days=27)
    end = today + timedelta(days=1)
    start_ms = int(datetime.combine(start, time.min).timestamp() * 1000)
    end_ms = int(datetime.combine(end, time.min).timestamp() * 1000)
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        total, count = db.execute(
            "SELECT SUM(distance), COUNT(*) FROM sessions "
            "WHERE starttime >= ? AND starttime < ? AND distance > 0",
            (start_ms, end_ms),
        ).fetchone()
    if not count:
        raise ValueError("No sessions with distance were found in the last 28 days.")
    return total / 1000 / 4, count, start, today
