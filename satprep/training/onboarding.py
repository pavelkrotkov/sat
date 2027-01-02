"""Profile-local choices and resumable introduction delivery."""

import random

from .. import ALGO_VERSION
from ..ids import opaque_id
from .introduction import PER_DOMAIN, plan_introduction
from .inventory import graded_mock_ids, usable_questions
from .progress import open_question_ids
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


def _save_plan(conn, sid, mode, items):
    return persist_session(
        conn,
        {
            "session_id": sid,
            "mode": mode,
            "seed": sid,
            "algo_version": ALGO_VERSION,
            "items": items,
        },
    )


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
        _save_plan(conn, sid, "introduction", [{"question_id": qid} for qid in plan.question_ids])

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


def practice_plan(conn, workspace, sid, evidence):
    priority = max(evidence, key=lambda d: (d["attempted"] - d["correct"], d["low_conf_right"]))
    focus = (
        priority["domain"]
        if priority["attempted"] > priority["correct"] or priority["low_conf_right"]
        else None
    )
    questions = usable_questions(conn, workspace.root / "images", ("fresh_training",))
    reserved = open_question_ids(conn)
    candidates = [
        q
        for q in questions
        if q.id not in reserved
        and not q.seen_benchmark
        and (not focus or q.official_domain == focus)
    ]
    attempted = {r[0] for r in conn.execute("SELECT DISTINCT question_id FROM attempts")}
    attempted.update(graded_mock_ids(conn))
    candidates.sort(key=lambda q: q.id)
    random.Random(sid).shuffle(candidates)
    candidates.sort(key=lambda q: q.id in attempted)
    # Cover each domain before filling extra seats from the most plentiful one.
    first = {}
    rest = []
    for q in candidates:
        if q.official_domain in first:
            rest.append(q)
        else:
            first[q.official_domain] = q
    selected = [*first.values(), *rest][:PER_DOMAIN]
    return {"domains": evidence, "focus": focus, "questions": selected}


def start_practice(conn, questions, *, daily=False, follow_up=False):
    items = [{"question_id": q.id} for q in questions]
    if follow_up:
        items[0]["follow_up"] = True
    if daily:
        items[0]["daily"] = True
    return _save_plan(conn, opaque_id(), "foundation" if daily else "targeted_drill", items)
