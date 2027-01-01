"""Untimed practice with feedback after each answer."""

import random
from pathlib import Path

from .. import ALGO_VERSION
from ..ids import opaque_id
from .composition import pools_for
from .inventory import usable_questions
from .progress import open_session, reserved_intro_ids
from .sampler import persist_session

SIZE = 8


def plan_foundation(conn, images: Path, *, seed=None) -> list[int]:
    reserved = reserved_intro_ids(conn)
    attempts = dict(conn.execute("SELECT question_id, COUNT(*) FROM attempts GROUP BY question_id"))
    easy, medium, unknown = [], [], []
    for q in usable_questions(conn, images, pools_for("targeted_drill")):
        if q.id in reserved or q.seen_benchmark or q.difficulty == "hard":
            continue
        group = {"easy": easy, "medium": medium}.get(q.difficulty, unknown)
        group.append(q.id)

    rng = random.Random(seed)
    for group in (easy, medium, unknown):
        group.sort()
        rng.shuffle(group)
        group.sort(key=lambda qid: attempts.get(qid, 0))
    half = SIZE // 2
    ids = (easy[:half] + medium[:half] + easy[half:] + medium[half:] + unknown)[:SIZE]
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
