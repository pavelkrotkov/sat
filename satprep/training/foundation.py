"""Untimed practice with feedback after each answer."""

import random
from datetime import datetime
from pathlib import Path

from .. import ALGO_VERSION
from ..clock import now_local
from ..config import OFFICIAL_DOMAINS
from ..ids import opaque_id
from .composition import pools_for
from .inventory import graded_mock_ids, usable_questions
from .progress import open_question_ids, open_session
from .sampler import persist_session
from .spacing import is_due

SIZE = 8


def _progression(conn):
    samples = {domain: {} for domain in OFFICIAL_DOMAINS}
    for row in conn.execute("""
        SELECT a.question_id, a.correct, a.confidence, q.official_domain, q.difficulty
        FROM attempts a JOIN sessions s ON s.id=a.session_id
        JOIN questions q ON q.id=a.question_id
        WHERE s.status='completed' AND a.mode!='historical' AND s.mode!='fresh_benchmark'
          AND q.pool!='protected_benchmark' AND q.seen_benchmark=0
          AND q.difficulty IN ('easy','medium','hard')
        ORDER BY julianday(a.attempted_at) DESC, a.id DESC
    """):
        sample = samples.get(row["official_domain"])
        if sample is not None and len(sample) < 6:
            sample.setdefault(row["question_id"], row)

    support, stretch = [], []
    for domain, sample in samples.items():
        if len(sample) < 6:
            continue
        strong = [r for r in sample.values() if r["correct"] and r["confidence"] == 3]
        if sum(not r["correct"] for r in sample.values()) >= 2:
            support.append(domain)
        elif len(strong) >= 5 and sum(r["difficulty"] != "easy" for r in strong) >= 2:
            stretch.append(domain)
    return support, stretch


def available(conn, images: Path):
    reserved = open_question_ids(conn, reserved_for="foundation")
    for q in usable_questions(conn, images, pools_for("targeted_drill")):
        if q.id not in reserved and not q.seen_benchmark:
            yield q


def recommendation(conn, images: Path) -> str:
    support, stretch = _progression(conn)
    if support:
        eligible = {
            q.official_domain for q in available(conn, images) if q.difficulty in ("easy", "medium")
        }
        support = [domain for domain in support if domain in eligible]
    if support:
        return (
            f"Keep practicing foundations in {support[0]}. You missed at least two of "
            "your last six different questions with a known difficulty in this domain."
        )
    if stretch:
        return (
            f"Try a targeted drill. In {stretch[0]}, you got at least five of six "
            "questions right with high confidence, including two at medium or above."
        )
    return (
        "Keep practicing foundations. Try a targeted drill when you can confidently "
        "answer five of six different questions in one domain, including two at medium or above."
    )


def due_reviews(conn, now):
    # Open drills update spacing immediately. Only use a schedule set by a completed session.
    rows = conn.execute("""
        SELECT qs.question_id, qs.due_at FROM question_state qs
        JOIN attempts a ON a.id=(
            SELECT MAX(id) FROM attempts WHERE question_id=qs.question_id AND mode!='historical'
        )
        JOIN sessions s ON s.id=a.session_id WHERE s.status='completed'
          AND s.mode!='fresh_benchmark'
    """)
    # SQLite julianday rounds to milliseconds, which can change the two oldest reviews.
    due = [(datetime.fromisoformat(r["due_at"]), r["question_id"]) for r in rows if is_due(r, now)]
    return [qid for _, qid in sorted(due)]


def plan_foundation(conn, images: Path, *, seed=None, now=None) -> list[int]:
    support, stretch = _progression(conn)
    attempts = dict(conn.execute("SELECT question_id, COUNT(*) FROM attempts GROUP BY question_id"))
    for qid in graded_mock_ids(conn):
        attempts.setdefault(qid, 1)
    easy, medium, hard, unknown = [], [], [], []
    domains = {}
    for q in available(conn, images):
        domains[q.id] = q.official_domain
        group = {"easy": easy, "medium": medium, "hard": hard}.get(q.difficulty, unknown)
        group.append(q.id)

    rng = random.Random(seed)
    for group in (easy, medium, hard, unknown):
        group.sort()
        rng.shuffle(group)
        group.sort(key=lambda qid: attempts.get(qid, 0))
    due = due_reviews(conn, now or now_local())
    known = set(easy + medium)
    reviews = [qid for qid in due if qid in known][:2]
    help_ids = [qid for qid in easy + medium if domains[qid] in support and qid not in reviews][:2]
    challenge = [qid for qid in hard if domains[qid] in stretch][:2]
    half = SIZE // 2
    mixed = easy[:half] + medium[:half] + easy[half:] + medium[half:] + unknown
    ids = list(dict.fromkeys(reviews + help_ids + challenge + mixed))[:SIZE]
    rng.shuffle(ids)
    return ids


def start(conn, images: Path):
    conn.execute("BEGIN IMMEDIATE")
    previous = open_session(conn, "foundation")
    if previous:
        return previous
    sid = opaque_id()
    ids = plan_foundation(conn, images, seed=sid)
    if not ids:
        return None
    return persist_session(
        conn,
        {
            "session_id": sid,
            "mode": "foundation",
            "seed": sid,
            "algo_version": ALGO_VERSION,
            "items": [{"question_id": qid} for qid in ids],
        },
    )
