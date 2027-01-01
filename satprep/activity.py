"""Read-only household activity, independent of the student's practice connection."""

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

from . import clock, profiles
from .training.spacing import is_due

MAX_MINUTES = 10


def overview():
    now = clock.now_local()
    monday = now.date() - timedelta(days=now.weekday())
    # Resolve midnight separately because the server's UTC offset can change midweek.
    start = datetime.combine(monday, datetime.min.time()).astimezone()
    return {
        "start": monday,
        "now": now,
        "entries": [_entry(profile, start, now) for profile in profiles.list_profiles()],
        "max_minutes": MAX_MINUTES,
    }


def _entry(profile, start, now):
    entry = {"profile_id": profile.profile_id, "nickname": "Learner"}
    try:
        entry["nickname"] = profile.nickname
        path = profiles.resolve_profile(profile.profile_id).db_path
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            owners = db.execute("SELECT profile_id FROM profile_owner").fetchall()
            if owners == [(profile.profile_id,)]:
                entry["activity"] = _totals(db, start, now)
    except (OSError, ValueError, TypeError, OverflowError, sqlite3.Error):
        entry["activity"] = None
    return entry


def _totals(db, start, now):
    db.row_factory = sqlite3.Row
    due = db.execute("""SELECT due_at FROM question_state qs
                        JOIN questions q ON q.id=qs.question_id
                        WHERE q.active=1 AND due_at IS NOT NULL""")
    reviews = sum(is_due(row, now) for row in due)
    completed = set()
    durations = []
    answers = 0
    last = None
    rows = db.execute("""SELECT a.session_id, s.status, a.attempted_at, a.time_ms
                         FROM attempts a LEFT JOIN sessions s ON a.session_id=s.id
                         WHERE a.mode IS NOT 'historical'""")
    for session, status, timestamp, elapsed in rows:
        attempted = datetime.fromisoformat(timestamp).astimezone()
        if attempted > now:
            continue
        if last is None or attempted > last:
            last = attempted
        if attempted < start:
            continue
        answers += 1
        if status == "completed":
            completed.add(session)
        if isinstance(elapsed, int) and 0 < elapsed <= MAX_MINUTES * 60_000:
            durations.append(elapsed)
    return {
        "last": last,
        "completed": len(completed),
        "answers": answers,
        "reviews": reviews,
        "timed": len(durations),
        "seconds": sum(durations) / 1000,
    }
