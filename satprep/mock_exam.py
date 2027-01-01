"""Household Reading and Writing module. Drafts never enter the drill feedback API."""

import json
import random
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import clock, family
from .config import OFFICIAL_DOMAINS
from .corpus.questions import load, load_many
from .ids import opaque_id
from .training.inventory import has_mocks, ready_questions

SIZE = 27
DURATION = timedelta(minutes=32)
router = APIRouter(prefix="/mock")
Conn = Depends(family.learner_conn)


def overview(conn):
    if not has_mocks(conn):
        return []
    overdue = conn.execute(
        "SELECT id FROM mock_exams WHERE score IS NULL AND deadline<=?", (clock.utc_now(),)
    ).fetchone()
    if overdue:
        _exam(conn, overdue[0])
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
    reserved = {
        item["question_id"]
        for row in conn.execute("SELECT plan_json FROM sessions WHERE status='open'")
        for item in json.loads(row[0])
    }
    for q in ready_questions(conn, workspace.root / "images", "fresh_training"):
        if q.id in reserved or not _valid_question(q):
            continue
        files = [v["file"] for v in q.visuals if v["kind"] == "image"] if q.visuals else q.images
        if all(family.figure_path(workspace, Path(name).name) for name in files):
            yield q.id


def _redirect(sid, idx):
    return RedirectResponse(f"/mock/{sid}/{idx}", 303)


@router.post("/begin")
def begin(request: Request, conn=Conn):
    conn.execute("BEGIN IMMEDIATE")
    # Like onboarding, this optional feature needs no change to the profile backup format.
    conn.execute("""CREATE TABLE IF NOT EXISTS mock_exams (
        id TEXT PRIMARY KEY, deadline TEXT NOT NULL, position INTEGER NOT NULL,
        items TEXT NOT NULL, score INTEGER, expired INTEGER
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
    items = [{"qid": qid, "letter": "", "flag": False} for qid in random.sample(ids, SIZE)]
    deadline = datetime.fromisoformat(clock.utc_now()) + DURATION
    conn.execute(
        "INSERT INTO mock_exams(id, deadline, position, items) VALUES(?,?,0,?)",
        (sid, deadline.isoformat(), json.dumps(items)),
    )
    conn.commit()
    return _redirect(sid, 0)


def _exam(conn, sid, *, submit=False):
    # Serialize finalization and draft edits, sampling the clock after acquiring the lock.
    conn.execute("BEGIN IMMEDIATE")
    if not has_mocks(conn):
        raise HTTPException(404)
    row = conn.execute("SELECT * FROM mock_exams WHERE id=?", (sid,)).fetchone()
    if row is None:
        raise HTTPException(404)
    items = json.loads(row["items"])
    remaining = datetime.fromisoformat(row["deadline"]) - datetime.fromisoformat(clock.utc_now())
    seconds = int(remaining.total_seconds())
    score, expired = row["score"], row["expired"]
    if score is None and (submit or seconds <= 0):
        questions = load_many(conn, [i["qid"] for i in items])
        for i in items:
            i["key"] = questions[i["qid"]].correct_letter
        score = sum(i["key"] == i["letter"] for i in items)
        expired = seconds <= 0
        conn.execute(
            "UPDATE mock_exams SET score=?, expired=?, items=? WHERE id=?",
            (score, expired, json.dumps(items), sid),
        )
    return {"sid": sid, "items": items, "seconds": seconds, "score": score, "expired": expired}


@router.post("/{sid}/submit")
def submit(sid: str, confirm: bool = Form(...), conn=Conn):
    if not confirm:
        raise HTTPException(400)
    _exam(conn, sid, submit=True)
    conn.commit()
    return _redirect(sid, SIZE)


@router.post("/{sid}/{idx}")
def save(
    sid: str,
    idx: int,
    target: int = Form(...),
    letter: str = Form(""),
    flag: bool = Form(False),
    conn=Conn,
):
    if not 0 <= idx < SIZE or not 0 <= target <= SIZE or letter not in ("", "A", "B", "C", "D"):
        raise HTTPException(400)
    exam = _exam(conn, sid)
    if exam["score"] is not None:
        conn.commit()
        return _redirect(sid, SIZE)
    exam["items"][idx].update(letter=letter, flag=flag)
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
    conn.commit()
    items = exam["items"]
    done = exam["score"] is not None
    context = {**exam, "idx": idx, "done": done, "answered": sum(bool(i["letter"]) for i in items)}
    if idx < SIZE:
        item = items[idx]
        q = load(conn, item["qid"])
        if q is None:
            raise HTTPException(409, "Question unavailable.")
        context["ctx"] = {
            "passage": q.passage,
            "stem": q.stem,
            "images": q.images,
            "visuals": q.visuals,
            "choices": [{"letter": c.letter, "text": c.text} for c in q.choices],
            "selectable": not done,
            "optional": True,
            "chosen_letter": item["letter"],
            "key_letter": item.get("key", ""),
        }
        if done:
            context["rationale"] = q.rationale
    return request.app.state.templates.TemplateResponse(request, "mock_exam.html", context)
