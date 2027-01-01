"""Profile-local choices and resumable introduction delivery."""

from .. import ALGO_VERSION
from ..ids import opaque_id
from .introduction import plan_introduction
from .sampler import persist_session


def can_start(conn, workspace):
    if (workspace.root / "adopted").exists():
        return False
    return not conn.execute("""
        SELECT 1 FROM attempts
        UNION ALL SELECT 1 FROM sessions
        UNION ALL SELECT 1 FROM sqlite_schema WHERE name='onboarding'
        LIMIT 1
    """).fetchone()


def start(conn, workspace, *, grade, goals, skip):
    conn.execute("BEGIN IMMEDIATE")
    previous = conn.execute("SELECT id FROM sessions WHERE mode='introduction'").fetchone()
    if previous:
        return previous[0]
    if not can_start(conn, workspace):
        return None

    sid = None
    if not skip:
        sid = opaque_id()
        plan = plan_introduction(conn, workspace.root / "images", seed=sid)
        if not plan.question_ids:
            raise ValueError("Not enough fresh questions for the introduction.")
        persist_session(
            conn,
            {
                "session_id": sid,
                "mode": "introduction",
                "seed": sid,
                "algo_version": ALGO_VERSION,
                "items": [{"question_id": qid} for qid in plan.question_ids],
            },
        )

    conn.execute("""CREATE TABLE onboarding (
        id INTEGER PRIMARY KEY CHECK(id=1),
        grade TEXT NOT NULL,
        goals TEXT NOT NULL,
        answers TEXT DEFAULT '[]'
    )""")
    conn.execute(
        "INSERT INTO onboarding(id, grade, goals) VALUES(1, ?, ?)", (grade.strip(), goals.strip())
    )
    return sid
