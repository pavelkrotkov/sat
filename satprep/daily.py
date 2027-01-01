"""One short, untimed set from the current learner's practice bank."""

import random
from dataclasses import dataclass
from datetime import datetime

from . import clock
from .analytics import domain_evidence
from .corpus.questions import Question
from .training import foundation, onboarding
from .training.introduction import PER_DOMAIN
from .training.inventory import graded_mock_ids
from .training.progress import open_question_ids, open_session, session_progress


@dataclass(frozen=True)
class Plan:
    questions: list[Question]
    focus: str
    reason: str


def _after_intro(conn, workspace):
    intro = conn.execute(
        "SELECT id FROM sessions WHERE mode='introduction' AND status='completed'"
    ).fetchone()
    if not intro or domain_evidence(conn, exclude_intro=True):
        return None
    evidence = domain_evidence(conn, intro[0])
    if not evidence:
        return None
    plan = onboarding.practice_plan(conn, workspace, intro[0], evidence)
    if not plan["questions"]:
        return None
    reason = (
        "In your introduction, you missed a question in this area or felt unsure about an answer."
        if plan["focus"]
        else "You answered confidently and correctly across all four domains in your introduction."
    )
    return Plan(plan["questions"], plan["focus"] or "Mixed practice", reason)


def _recent_answers(conn, bank):
    rows = conn.execute("""
        SELECT a.question_id, a.correct, a.confidence
        FROM attempts a LEFT JOIN sessions s ON s.id=a.session_id
        WHERE a.mode='historical' OR (s.status='completed' AND s.mode!='fresh_benchmark')
        ORDER BY julianday(a.attempted_at) DESC, a.id DESC
    """)
    latest = {}
    for qid, correct, confidence in rows:
        if qid in bank:
            latest.setdefault(qid, (correct, confidence))
    return latest


def _focus(bank, latest, due):
    if due:
        return (
            bank[due[0]].official_domain or "Spaced review",
            "A question you practiced earlier is due for review. Let’s revisit it.",
        )
    for qid, (correct, confidence) in latest.items():
        domain = bank[qid].official_domain or bank[qid].official_skill
        if not correct:
            return (
                domain or "Review missed questions",
                "You missed a question here on your last try.",
            )
        if confidence in (1, 2):
            return domain or "Confidence practice", "You got a question here right but felt unsure."
    if latest:
        return (
            "Mixed practice",
            "You got your last answers right. Keep practicing across the available topics.",
        )
    return "Mixed practice", "Start with a short sample so your answers can guide your next set."


def _adaptive(conn, images, now):
    reserved = open_question_ids(conn)
    bank = {q.id: q for q in foundation.available(conn, images) if q.id not in reserved}
    latest = _recent_answers(conn, bank)
    exposed = latest.keys() | graded_mock_ids(conn)
    due = [qid for qid in foundation.due_reviews(conn, now) if qid in bank]
    focus, reason = _focus(bank, latest, due)
    ids = sorted(bank)
    random.Random(now.date().isoformat()).shuffle(ids)
    ids.sort(
        key=lambda qid: (
            focus not in (bank[qid].official_domain, bank[qid].official_skill),
            qid in exposed,
        )
    )
    selected = list(dict.fromkeys(due[:2] + ids))[:PER_DOMAIN]
    return Plan([bank[qid] for qid in selected], focus, reason)


def recommendation(conn, workspace, images):
    paused = {}
    for mode in ("introduction", "foundation"):
        sid = open_session(conn, mode)
        state = session_progress(conn, sid) if sid else None
        if state and state.next_index is not None:
            paused[sid] = state
    if paused:
        return {"paused": paused}

    now = clock.now_local()
    last = conn.execute("""
        SELECT s.id, a.attempted_at FROM attempts a JOIN sessions s ON s.id=a.session_id
        WHERE s.mode='foundation' AND s.status='completed' AND a.mode='foundation'
          AND json_extract(s.plan_json, '$[0].daily')=1
        ORDER BY julianday(a.attempted_at) DESC, a.id DESC LIMIT 1
    """).fetchone()
    if last and datetime.fromisoformat(last[1]).astimezone().date() == now.date():
        return {"completed": last[0]}
    plan = _after_intro(conn, workspace) if workspace else None
    return {"plan": plan or _adaptive(conn, images, now)}
