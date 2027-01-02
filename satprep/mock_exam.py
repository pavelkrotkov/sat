"""Household Reading and Writing module. Drafts never enter the drill feedback API."""

import json
import math
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import clock, family, pacing
from .config import OFFICIAL_DOMAINS
from .corpus.questions import load_many
from .ids import opaque_id
from .pacing import DURATION, SIZE
from .training.inventory import has_mocks, ready_questions
from .training.progress import open_question_ids

router = APIRouter(prefix="/mock")
Conn = Depends(family.learner_conn)


def _now():
    return clock.now_local().astimezone(UTC)


def overview(conn):
    if not has_mocks(conn):
        return []
    overdue = conn.execute("SELECT id, deadline FROM mock_exams WHERE score IS NULL").fetchone()
    if overdue and datetime.fromisoformat(overdue["deadline"]) <= _now():
        own_transaction = not conn.in_transaction
        _exam(conn, overdue["id"])
        if own_transaction:
            conn.commit()
    return conn.execute(
        "SELECT id, position, score, deadline, json_array_length(items) AS total FROM mock_exams ORDER BY rowid DESC"
    ).fetchall()


def _valid_question(q):
    return (
        (not q.official_domain or q.official_domain in OFFICIAL_DOMAINS)
        and bool(q.stem.strip())
        and len(q.choices) == 4
        and {c.letter for c in q.choices if c.text.strip()} == set("ABCD")
        and q.correct_letter in ("A", "B", "C", "D")
    )


def _eligible(conn, workspace):
    # A question already assigned to another module could reveal its key mid-exam.
    reserved = open_question_ids(conn)
    for q in ready_questions(conn, workspace.root / "images", "fresh_training"):
        if q.id in reserved or not _valid_question(q):
            continue
        files = [v["file"] for v in q.visuals if v["kind"] == "image"] if q.visuals else q.images
        if all(family.figure_path(workspace, Path(name).name) for name in files):
            yield q.id


def _snapshot(q):
    return {
        "qid": q.id,
        "letter": "",
        "flag": False,
        "revision": 0,
        "key": q.correct_letter,
        "rationale": q.rationale,
        "question": {
            "passage": q.passage,
            "stem": q.stem,
            "images": q.images,
            "visuals": q.visuals,
            "choices": [{"letter": c.letter, "text": c.text} for c in q.choices],
        },
    }


def _redirect(sid, idx):
    return RedirectResponse(f"/mock/{sid}/{idx}", 303)


@router.post("/begin")
def begin(request: Request, conn=Conn):
    conn.execute("BEGIN IMMEDIATE")
    # Like onboarding, this optional feature needs no change to the profile backup format.
    conn.execute("""CREATE TABLE IF NOT EXISTS mock_exams (
        id TEXT PRIMARY KEY, deadline TEXT NOT NULL, position INTEGER NOT NULL,
        items TEXT NOT NULL, score INTEGER, expired INTEGER, wall_ms INTEGER
    )""")
    previous = conn.execute("SELECT id, position FROM mock_exams WHERE score IS NULL").fetchone()
    if previous:
        return _redirect(*previous)
    ids = list(_eligible(conn, request.state.workspace))
    if len(ids) < SIZE:
        raise HTTPException(
            409,
            f"Only {len(ids)} eligible questions. Add fresh practice questions to reach {SIZE}.",
        )
    sid = opaque_id()
    selected = random.sample(ids, SIZE)
    questions = load_many(conn, selected)
    items = [_snapshot(questions[qid]) for qid in selected]
    deadline = _now() + DURATION
    conn.execute(
        "INSERT INTO mock_exams(id, deadline, position, items) VALUES(?,?,0,?)",
        (sid, deadline.isoformat(), json.dumps(items)),
    )
    conn.commit()
    return _redirect(sid, 0)


def _exam(conn, sid, *, submit_revision=None):
    # Serialize finalization and draft edits, sampling the clock after acquiring the lock.
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    if not has_mocks(conn):
        raise HTTPException(404)
    row = conn.execute("SELECT * FROM mock_exams WHERE id=?", (sid,)).fetchone()
    if row is None:
        raise HTTPException(404)
    row = dict(row)
    items = json.loads(row["items"])
    remaining = datetime.fromisoformat(row["deadline"]) - _now()
    remaining_ms = math.ceil(remaining.total_seconds() * 1000)
    score, expired = row["score"], row["expired"]
    wall_ms = row.get("wall_ms")
    if score is None:
        wall_ms = max(0, pacing.MODULE_MS - max(0, remaining_ms))
    revision = sum(item["revision"] for item in items)
    if score is None and (submit_revision is not None or remaining <= timedelta(0)):
        expired = remaining <= timedelta(0)
        if not expired and submit_revision != revision:
            raise HTTPException(
                409,
                "Answers changed in another tab. Refresh the summary and check your answers before submitting.",
            )
        score = sum(i["key"] == i["letter"] for i in items)
        if "wall_ms" not in row:
            conn.execute("ALTER TABLE mock_exams ADD COLUMN wall_ms INTEGER")
        conn.execute(
            "UPDATE mock_exams SET score=?, expired=?, wall_ms=? WHERE id=?",
            (score, expired, wall_ms, sid),
        )
    return {
        "sid": sid,
        "items": items,
        "revision": revision,
        "seconds": math.ceil(remaining.total_seconds()),
        "remaining_ms": remaining_ms,
        "wall_ms": pacing.MODULE_MS if expired else wall_ms,
        "score": score,
        "expired": expired,
    }


@router.post("/{sid}/submit")
def submit(sid: str, confirm: bool = Form(...), revision: int = Form(...), conn=Conn):
    if not confirm:
        raise HTTPException(400)
    _exam(conn, sid, submit_revision=revision)
    conn.commit()
    return _redirect(sid, SIZE)


def _draft(
    revision: int = Form(...),
    letter: str = Form(""),
    flag: bool = Form(False),
    elapsed_ms: int = Form(0),
):
    if letter not in ("", "A", "B", "C", "D"):
        raise HTTPException(400)
    return {"letter": letter, "flag": flag, "revision": revision, "elapsed_ms": elapsed_ms}


@router.post("/{sid}/{idx}")
def save(
    sid: str, idx: int, draft: Annotated[dict, Depends(_draft)], target: int = Form(...), conn=Conn
):
    if not 0 <= idx < SIZE or not 0 <= target <= SIZE:
        raise HTTPException(400)
    exam = _exam(conn, sid)
    if exam["score"] is not None:
        conn.commit()
        return _redirect(sid, SIZE)
    item = exam["items"][idx]
    if item["revision"] != draft["revision"]:
        raise HTTPException(
            409,
            "This answer changed in another tab. Return to the exam and refresh before editing.",
        )
    elapsed = draft.pop("elapsed_ms")
    if 0 < elapsed <= pacing.MODULE_MS:
        item["time_ms"] = item.get("time_ms", 0) + elapsed
    draft["revision"] += 1
    item.update(draft)
    conn.execute(
        "UPDATE mock_exams SET items=?, position=? WHERE id=?",
        (json.dumps(exam["items"]), target, sid),
    )
    conn.commit()
    return _redirect(sid, target)


@router.get("/{sid}/{idx}")
def page(request: Request, sid: str, idx: int, conn=Conn):
    if not 0 <= idx <= SIZE:
        raise HTTPException(404)
    exam = _exam(conn, sid)
    if exam["score"] is None:
        conn.execute("UPDATE mock_exams SET position=? WHERE id=? AND position!=?", (idx, sid, idx))
    conn.commit()
    items = exam["items"]
    done = exam["score"] is not None
    if not done:
        for entry in items:
            del entry["key"], entry["rationale"]
    answered = sum(bool(i["letter"]) for i in items)
    times = [item.get("time_ms") for item in items if item["revision"]]
    current = items[idx].get("time_ms") if idx < SIZE else None
    context = {
        **exam,
        "idx": idx,
        "done": done,
        "answered": answered,
        "wall_target": pacing.target_ms(answered),
        "timing": pacing.answer_times(times, current),
    }
    if idx < SIZE:
        item = items[idx]
        context["ctx"] = {
            **item["question"],
            "selectable": not done,
            "optional": True,
            "chosen_letter": item["letter"],
            "key_letter": item.get("key", ""),
        }
        if done:
            context["rationale"] = item["rationale"]
    return request.app.state.templates.TemplateResponse(request, "mock_exam.html", context)
