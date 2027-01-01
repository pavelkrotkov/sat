"""Read-only household activity, independent of the student's practice connection."""

import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta

from . import analytics, clock, profiles, reports
from .training import foundation, onboarding
from .training.introduction import plan_introduction
from .training.progress import open_session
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
        with snapshot(profile.profile_id) as (_, db):
            entry["activity"] = _totals(db, start, now)
    except (OSError, ValueError, TypeError, OverflowError, sqlite3.Error):
        entry["activity"] = None
    return entry


@contextmanager
def snapshot(profile_id):
    profile = profiles.resolve_profile(profile_id)
    uri = profile.db_path.absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if profiles.database_owner(db) != profile_id:
            raise profiles.ProfileError("Profile unavailable.")
        yield profile, db


def _reviews_due(db, now):
    due = db.execute("""SELECT due_at FROM question_state qs
                        JOIN questions q ON q.id=qs.question_id
                        WHERE q.active=1 AND due_at IS NOT NULL""")
    return sum(is_due(row, now) for row in due)


def _totals(db, start, now):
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
        "reviews": _reviews_due(db, now),
        "timed": len(durations),
        "seconds": sum(durations) / 1000,
    }


def _trends(db):
    groups = {}
    for score in analytics.recent_session_scores(db, limit=None):
        groups.setdefault(score["mode"], []).append(score)
    for sessions in groups.values():
        previous = sessions[1:6]
        yield {
            "latest": sessions[0],
            "count": len(previous),
            "answers": sum(s["n"] for s in previous),
            "baseline": analytics.mean_accuracy(previous),
        }


def _suggestion(profile, db, intro_plan, review_first):
    images = profile.root / "images"
    if open_session(db, "introduction"):
        return "Resume the untimed introduction."
    if onboarding.can_start(db, profile):
        if plan_introduction(db, images).question_ids:
            return "Start with the untimed introduction."
        return "Add fresh questions in the missing domains and refresh the practice bank."
    if open_session(db, "foundation"):
        return "Resume foundation practice."
    if intro_plan and intro_plan["questions"]:
        focus = intro_plan["focus"] or "a mix of domains"
        return f"Open the introduction results and start timed practice on {focus}."
    if not foundation.plan_foundation(db, images):
        return "Add easy or medium questions and refresh the practice bank for foundation practice."
    if review_first:
        return "Review the questions due now."
    return foundation.recommendation(db, images)


def detail(profile, db):
    intro = db.execute(
        "SELECT id FROM sessions WHERE mode='introduction' AND status='completed'"
    ).fetchone()
    domains = analytics.domain_evidence(db, exclude_intro=True)
    introduction = analytics.domain_evidence(db, intro[0]) if intro else []
    intro_plan = None
    if intro and introduction and not domains:
        intro_plan = onboarding.practice_plan(db, profile, intro[0], introduction)
    reviews = _reviews_due(db, clock.now_local())
    return {
        "profile": profile,
        "suggestion": _suggestion(profile, db, intro_plan, review_first=reviews and not domains),
        "reviews": reviews,
        "imported": db.execute("SELECT count(*) FROM attempts WHERE mode='historical'").fetchone()[
            0
        ],
        "trends": list(_trends(db)),
        "intro": introduction,
        "domains": domains,
        "report": reports.report_meta(db),
    }
