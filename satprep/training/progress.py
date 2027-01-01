"""Plan coverage shared by session delivery and the legacy database upgrade."""

import json
from dataclasses import dataclass

from .weakness import compute_weakness


@dataclass(frozen=True)
class SessionProgress:
    ids: list[int]
    next_index: int | None
    mode: str
    saved: int | None = None

    @property
    def immediate_feedback(self):
        return self.mode not in ("fresh_benchmark", "introduction")


def open_session(conn, mode):
    row = conn.execute("SELECT id FROM sessions WHERE mode=? AND status='open'", (mode,)).fetchone()
    return row[0] if row else None


def open_question_ids(conn, *, untimed_only=False):
    rows = conn.execute(
        """
        SELECT DISTINCT json_extract(item.value, '$.question_id')
        FROM sessions s, json_each(s.plan_json) item
        WHERE s.status='open' AND (NOT ? OR s.mode IN ('foundation','introduction'))
    """,
        (untimed_only,),
    )
    return {row[0] for row in rows}


def reserved_intro_ids(conn):
    sid = open_session(conn, "introduction")
    intro = session_progress(conn, sid) if sid else None
    return set(intro.ids) if intro else set()


def session_progress(conn, session_id: str) -> SessionProgress | None:
    row = conn.execute(
        "SELECT mode, status, plan_json FROM sessions WHERE id=?", (session_id,)
    ).fetchone()
    if row is None:
        return None
    ids = [item["question_id"] for item in json.loads(row["plan_json"])]
    mode = row["mode"]
    # Older results pages could close a partial drill; it cannot accept more answers.
    if row["status"] == "completed":
        return SessionProgress(ids, None, mode)
    if mode == "introduction":
        answered_count = conn.execute(
            "SELECT json_array_length(answers) FROM onboarding"
        ).fetchone()[0]
        pending = None if answered_count in (None, len(ids)) else answered_count
        return SessionProgress(ids, pending, mode, answered_count)
    answered = {
        r[0]
        for r in conn.execute("SELECT question_id FROM attempts WHERE session_id=?", (session_id,))
    }
    pending = next((i for i, qid in enumerate(ids) if qid not in answered), None)
    return SessionProgress(ids, pending, mode, len(answered.intersection(ids)))


def finish_covered_sessions(conn, session_ids):
    """Refresh the global profile once per batch, in the caller's transaction."""
    covered = []
    for sid in session_ids:
        state = session_progress(conn, sid)
        if state and state.ids and state.next_index is None:
            covered.append((sid,))
    if not covered:
        return
    updated = conn.executemany(
        "UPDATE sessions SET status='completed' WHERE id=? AND status='open'", covered
    )
    if updated.rowcount:
        compute_weakness(conn)
