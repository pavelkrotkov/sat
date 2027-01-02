"""Local web UI (FastAPI + Jinja2). Same DB and selection logic as the CLI.

Screens: dashboard, start drill, question, results, review, weaknesses,
history, fresh benchmark, admin (tag inspection/correction + selection
traces).
"""

import json
import os
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import config, daily, family, mock_exam, pacing
from . import reports as reports_mod
from .analytics import (
    corpus_summary,
    domain_evidence,
    effort_estimate,
    full_dashboard,
    practice_trends,
    recent_session_scores,
    session_comparison,
)
from .config import REASONING_TAGS
from .corpus.questions import load as load_question
from .corpus.tags import all_tags_with_origin, set_manual, suppress
from .db import db_context
from .practice_inventory import similar, skill_name, start_similar
from .training import foundation, onboarding
from .training.introduction import PER_DOMAIN, plan_introduction
from .training.progress import open_session, session_progress
from .training.sessions import (
    answer_feedback,
    complete_session,
    create_session,
    current_streak,
    review_payload,
    submit_answer,
)
from .training.weakness import cached_profile, compute_weakness

SELF_REPORT_REASONS = (
    "didn't understand passage",
    "didn't know word",
    "narrowed to two",
    "misread text",
    "misread question",
    "ran out of time",
    "thought answer was definitely correct",
)

practice = APIRouter()
legacy = APIRouter()


def _context(request):
    state = getattr(request, "state", None)
    return {
        "prefix": getattr(state, "prefix", ""),
        "scope": getattr(state, "scope", ""),
        "learner": getattr(state, "workspace", None),
        "profile_labels": family.profile_labels,
    }


templates = Jinja2Templates(
    directory=str(config.REPO_ROOT / "satprep" / "templates"), context_processors=[_context]
)
templates.env.filters["clock_text"] = pacing.clock_text
templates.env.filters["pace_text"] = pacing.pace_text
templates.env.filters["basename"] = lambda p: str(p).rsplit("/", 1)[-1]


def get_conn():
    """One connection per request, rolled back if the handler raises.

    A yield dependency's teardown runs *after* the response has been sent, so
    the commit here is a backstop, not the durability guarantee: a handler
    that writes calls `_commit(conn)` before returning, or the client could
    be told the write succeeded and then follow a redirect to a request that
    cannot see it.
    """
    with db_context() as conn:
        yield conn


def _commit(conn) -> None:
    """Make a handler's writes durable before its response leaves."""
    conn.commit()


Conn = Depends(get_conn)


@practice.get("/", response_class=HTMLResponse)
def dashboard(request: Request, conn=Conn):
    workspace = _context(request)["learner"]
    if workspace and onboarding.can_start(conn, workspace):
        preview = plan_introduction(conn, workspace.root / "images")
        return templates.TemplateResponse(
            request,
            "introduction.html",
            {
                "preview": preview,
                "required": PER_DOMAIN,
                "estimate": effort_estimate(conn, "introduction", len(preview.question_ids)),
            },
        )
    today = daily.recommendation(conn, workspace, _practice_images(request))
    plan = today.get("plan")
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "d": full_dashboard(conn),
            **today,
            "trends": list(practice_trends(conn))[:1],
            "estimate": effort_estimate(conn, "foundation", len(plan.questions)) if plan else None,
            "paused_estimates": {
                sid: _remaining(conn, state) for sid, state in today.get("paused", {}).items()
            },
        },
    )


@practice.post("/daily")
def begin_daily(request: Request, conn=Conn):
    workspace = _context(request)["learner"]
    conn.execute("BEGIN IMMEDIATE")
    if workspace and onboarding.can_start(conn, workspace):
        return RedirectResponse("/", status_code=303)
    today = daily.recommendation(conn, workspace, _practice_images(request))
    if paused := today.get("paused"):
        sid = next(iter(paused))
        return RedirectResponse(_next_url(sid, paused[sid]), status_code=303)
    if completed := today.get("completed"):
        return RedirectResponse(f"/results/{completed}", status_code=303)
    questions = today["plan"].questions
    if not questions:
        raise HTTPException(409, "No practice questions available.")
    if workspace:
        for q in questions:
            _require_visible(workspace, q.images, q.visuals)
    sid = onboarding.start_practice(conn, questions, daily=True)
    _commit(conn)
    return RedirectResponse(f"/question/{sid}/0", status_code=303)


@practice.post("/introduction")
def introduction(
    request: Request,
    action: str = Form(...),
    grade: str = Form(""),
    goals: str = Form(""),
    conn=Conn,
):
    workspace = _context(request)["learner"]
    if not workspace:
        raise HTTPException(404)
    if action not in ("start", "skip"):
        raise HTTPException(400)
    try:
        sid = onboarding.start(conn, workspace, grade=grade, goals=goals, skip=action == "skip")
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    _commit(conn)
    return RedirectResponse(f"/results/{sid}" if sid else "/start", status_code=303)


@practice.get("/start", response_class=HTMLResponse)
def start_drill(request: Request, conn=Conn):
    images = _practice_images(request)
    focus = request.query_params.get("focus") or ""
    weak_tags = list(cached_profile(conn, "tag"))[:12]
    counts = dict(
        conn.execute("SELECT pool, COUNT(*) FROM questions WHERE active=1 GROUP BY pool").fetchall()
    )
    return templates.TemplateResponse(
        request,
        "start.html",
        {
            "foundation_sid": open_session(conn, "foundation"),
            "foundation_size": foundation.SIZE,
            "suggestion": foundation.recommendation(conn, _practice_images(request)),
            "foundation_count": len(foundation.plan_foundation(conn, images)),
            "weak_tags": weak_tags,
            "reasoning_tags": sorted(REASONING_TAGS),
            "pool_counts": counts,
            "focus": focus,
            "mocks": mock_exam.overview(conn) if _context(request)["learner"] else [],
        },
    )


def _practice_images(request):
    workspace = _context(request)["learner"]
    return workspace.root / "images" if workspace else config.IMAGES_DIR


def _require_practice_item(workspace, question):
    if not question.is_displayable:
        raise HTTPException(
            409, "This item is incomplete. Start a new drill. No answer was recorded."
        )
    _require_visible(workspace, question.images, question.visuals)


def _require_visible(workspace, images, visuals):
    names = [v["file"] for v in visuals if v["kind"] == "image"] if visuals else images
    if any(family.figure_path(workspace, Path(name).name) is None for name in names):
        raise HTTPException(
            409,
            "This drill needs figures that are unavailable in household mode. No answer was recorded.",
        )


@practice.post("/begin")
def begin(
    request: Request,
    mode: str = Form(...),
    count: int = Form(0),
    focus_tag: str = Form(""),
    conn=Conn,
):
    if mode == "foundation":
        sid = foundation.start(conn, _practice_images(request))
        if not sid:
            raise HTTPException(409, "Add easy or medium practice questions first.")
        _commit(conn)
        return RedirectResponse(f"/results/{sid}", status_code=303)
    household = request and hasattr(request.state, "workspace")
    if household and mode not in ("targeted_drill", "error_clinic", "transfer_drill", "hard_mixed"):
        raise HTTPException(400, "Choose a practice mode.")
    sess = create_session(conn, mode=mode, count=count or None, focus_tag=focus_tag or None)
    if household:
        if not sess["questions"]:
            raise HTTPException(409, "No questions available for this drill.")
        for item in sess["questions"]:
            _require_visible(request.state.workspace, item["images"], item["visuals"])
    sid = sess["plan"]["session_id"]
    _commit(conn)
    return RedirectResponse(f"/question/{sid}/0", status_code=303)


def _remaining(conn, state):
    if state.next_index is None:
        return None
    return effort_estimate(conn, state.mode, len(state.ids) - state.saved)


def _next_url(sid, progress):
    if progress.next_index is None:
        return f"/results/{sid}"
    return f"/question/{sid}/{progress.next_index}"


@practice.get("/question/{sid}/{idx}", response_class=HTMLResponse)
def question(request: Request, sid: str, idx: int, conn=Conn):
    state = session_progress(conn, sid)
    if not state:
        return RedirectResponse("/start", status_code=303)
    if state.mode == "introduction" and idx != state.next_index:
        return RedirectResponse(_next_url(sid, state), status_code=303)
    if not 0 <= idx < len(state.ids):
        return RedirectResponse(_next_url(sid, state), status_code=303)
    q = load_question(conn, state.ids[idx])
    if q is None:
        return RedirectResponse("/start", status_code=303)
    if request and hasattr(request.state, "workspace"):
        _require_practice_item(request.state.workspace, q)
    timing = pacing.drill_times(conn, sid, state, q.id)
    if timing and timing["answered"]:
        return RedirectResponse(_next_url(sid, state), status_code=303)
    return templates.TemplateResponse(
        request,
        "question.html",
        {
            "q": q,
            "timing": timing,
            "state": state,
            "untimed": state.mode in ("introduction", "foundation"),
            "sid": sid,
            "idx": idx,
            "total": len(state.ids),
            "estimate": _remaining(conn, state),
            "streak": current_streak(conn, sid) if state.immediate_feedback else None,
            # shared partial input (issue #47): plain dict, no template
            # comprehensions — Jinja expressions cannot build lists inline
            "ctx": {
                "passage": q.passage,
                "stem": q.stem,
                "choices": [
                    {"letter": c.letter, "text": c.text, "is_correct": c.is_correct}
                    for c in q.choices
                ],
                "images": list(q.images),
                "visuals": [dict(v) for v in q.visuals],
                "chosen_letter": "",
                "key_letter": "",
                "selectable": True,
                "source_label": "",
            },
        },
    )


@practice.post("/answer/{sid}/{idx}")
def answer(
    request: Request,
    sid: str,
    idx: int,
    question_id: int = Form(...),
    letter: str = Form(...),
    confidence: int = Form(...),
    elapsed_ms: int = Form(0),
    conn=Conn,
):
    if request and hasattr(request.state, "workspace"):
        state = session_progress(conn, sid)
        if not state or not 0 <= idx < len(state.ids) or state.ids[idx] != question_id:
            raise HTTPException(404)
        if state.mode == "introduction" and state.next_index is not None and idx > state.next_index:
            raise HTTPException(409, "Answer the current introduction question first.")
        q = load_question(conn, question_id)
        if q is None:
            raise HTTPException(404)
        _require_practice_item(request.state.workspace, q)
    submit_answer(conn, sid, question_id, letter, confidence, elapsed_ms)
    _commit(conn)
    state = session_progress(conn, sid)
    if state and not state.immediate_feedback:
        return RedirectResponse(_next_url(sid, state), status_code=303)
    return RedirectResponse(f"/feedback/{sid}/{idx}", status_code=303)


@practice.get("/feedback/{sid}/{idx}", response_class=HTMLResponse)
def feedback(request: Request, sid: str, idx: int, conn=Conn):
    state = session_progress(conn, sid)
    if not state:
        return RedirectResponse("/start", status_code=303)
    if not 0 <= idx < len(state.ids):
        return RedirectResponse(f"/results/{sid}", status_code=303)
    if not state.immediate_feedback:
        return RedirectResponse(_next_url(sid, state), status_code=303)
    payload = answer_feedback(conn, sid, state.ids[idx])
    if payload is None:
        # never answered: revealing the key here would hand out a free answer
        return RedirectResponse(f"/question/{sid}/{idx}", status_code=303)

    return templates.TemplateResponse(
        request,
        "feedback.html",
        {
            "foundation": state.mode == "foundation",
            "fb": payload,
            "timing": pacing.drill_times(conn, sid, state, state.ids[idx]),
            "sid": sid,
            "idx": idx,
            "total": len(state.ids),
            "estimate": _remaining(conn, state),
            "is_last": state.next_index is None,
            "self_report_reasons": SELF_REPORT_REASONS,
            "next_url": _next_url(sid, state),
        },
    )


@practice.post("/feedback/{sid}/{idx}")
def feedback_reason(sid: str, idx: int, reason: str = Form(...), conn=Conn):
    state = session_progress(conn, sid)
    if not state:
        return RedirectResponse("/start", status_code=303)
    # Never let UPDATE rowcount reveal a benchmark verdict.
    if not state.immediate_feedback or not 0 <= idx < len(state.ids):
        return RedirectResponse(_next_url(sid, state), status_code=303)
    if reason not in SELF_REPORT_REASONS:
        raise HTTPException(status_code=400, detail="invalid self-report reason")
    updated = conn.execute(
        """UPDATE attempts SET self_report_reason=?
           WHERE session_id=? AND question_id=? AND correct=0
           RETURNING id""",
        (reason, sid, state.ids[idx]),
    ).fetchone()
    if updated is None:
        raise HTTPException(status_code=404)
    reports_mod.mark_report_dirty(conn, updated["id"])
    _commit(conn)
    return RedirectResponse(_next_url(sid, state), status_code=303)


def _intro_plan(conn, workspace, sid):
    if not workspace:
        raise HTTPException(409, "Introduction results require a learner workspace.")
    evidence = domain_evidence(conn, sid)
    if not evidence:
        raise HTTPException(409, "No completed introduction answers available.")
    return onboarding.practice_plan(conn, workspace, sid, evidence)


@practice.get("/results/{sid}", response_class=HTMLResponse)
def results(request: Request, sid: str, conn=Conn):
    state = session_progress(conn, sid)
    if not state:
        return RedirectResponse("/start", status_code=303)
    if state.next_index is not None:
        return RedirectResponse(_next_url(sid, state), status_code=303)
    if state.mode == "introduction":
        plan = _intro_plan(conn, _context(request)["learner"], sid)
        return templates.TemplateResponse(request, "intro_results.html", {"sid": sid, **plan})
    summary = complete_session(conn, sid)
    comparison = session_comparison(conn, sid, summary)
    return templates.TemplateResponse(
        request,
        "results.html",
        {
            "summary": summary,
            "timing": pacing.drill_times(conn, sid, state),
            "sid": sid,
            "comparison": comparison,
            "suggestion": foundation.recommendation(conn, _practice_images(request))
            if state.mode == "foundation"
            else None,
        },
    )


@practice.post("/introduction/{sid}/practice")
def practice_after_intro(request: Request, sid: str, conn=Conn):
    workspace = _context(request)["learner"]
    state = session_progress(conn, sid)
    if not state or state.mode != "introduction" or state.next_index is not None:
        raise HTTPException(409, "Finish your introduction first.")
    plan = _intro_plan(conn, workspace, sid)
    if not plan["questions"]:
        raise HTTPException(409, "No practice questions available.")
    for q in plan["questions"]:
        _require_visible(workspace, q.images, q.visuals)
    drill = onboarding.start_practice(conn, plan["questions"])
    _commit(conn)
    return RedirectResponse(f"/question/{drill}/0", status_code=303)


@practice.get("/review/{sid}", response_class=HTMLResponse)
def review(request: Request, sid: str, conn=Conn):
    state = session_progress(conn, sid)
    if not state:
        return RedirectResponse("/start", status_code=303)
    if not state.immediate_feedback and state.next_index is not None:
        return RedirectResponse(_next_url(sid, state), status_code=303)
    rows = review_payload(conn, sid)
    for row in rows:
        row["official_skill"] = skill_name(row["official_skill"])
    skills = {r["official_skill"] for r in rows if not r["correct"]}
    return templates.TemplateResponse(
        request,
        "review.html",
        {
            "reviews": rows,
            "available_skills": similar(conn, _context(request)["learner"], skills).keys(),
            "sid": sid,
        },
    )


@practice.post("/review/{sid}/{qid}/similar")
def practice_miss(request: Request, sid: str, qid: int, conn=Conn):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        state = session_progress(conn, sid)
        if not state or (not state.immediate_feedback and state.next_index is not None):
            raise HTTPException(404)
        row = conn.execute(
            """SELECT q.official_skill FROM attempts a JOIN questions q ON q.id=a.question_id
               WHERE a.session_id=? AND a.question_id=? AND a.correct=0""",
            (sid, qid),
        ).fetchone()
        if not row:
            raise HTTPException(404)
        return start_similar(conn, _context(request)["learner"], row[0] or "")


@practice.get("/progress", response_class=HTMLResponse)
def progress(request: Request, conn=Conn):
    """The student-facing half of the old /weaknesses and /history pages.

    Weakness data is comparative, so it reads as bars; the full tables stay
    one `<details>` away rather than filling a 390px screen. `all_sessions`
    is the unbounded finished-session list: the dashboard keeps its eight-item
    slice, Progress is where the rest can be browsed and reopened.
    """
    d = full_dashboard(conn)
    d["all_sessions"] = recent_session_scores(conn, limit=None)
    d["introduction"] = conn.execute(
        "SELECT id FROM sessions WHERE mode='introduction' AND status='completed'"
    ).fetchone()
    return templates.TemplateResponse(
        request,
        "progress.html",
        {
            "d": d,
            "trends": list(practice_trends(conn)),
        },
    )


@legacy.get("/weaknesses", response_class=HTMLResponse)
def weaknesses(request: Request, conn=Conn):
    skills = cached_profile(conn, "skill")
    tags = cached_profile(conn, "tag")

    def rows(profile):
        return [
            (entity, p["score"], {k: v for k, v in p.items() if k != "score"})
            for entity, p in profile.items()
        ]

    return templates.TemplateResponse(
        request,
        "weaknesses.html",
        {
            "skills": rows(skills),
            "tags": rows(tags),
        },
    )


@practice.get("/history", response_class=HTMLResponse)
def history(request: Request, conn=Conn):
    sessions = conn.execute(
        """SELECT s.id, s.mode, s.created_at, s.status,
                  COUNT(a.id) AS answered,
                  COALESCE(SUM(a.correct),0) AS correct
           FROM sessions s LEFT JOIN attempts a ON a.session_id=s.id AND a.mode!='historical'
           WHERE s.mode!='introduction' OR s.status='completed'
           GROUP BY s.id ORDER BY s.created_at DESC LIMIT 50"""
    ).fetchall()
    attempts = conn.execute(
        """SELECT a.attempted_at, a.mode, a.chosen_letter, q.correct_letter,
                  a.confidence, a.correct, q.official_skill
           FROM attempts a JOIN questions q ON q.id=a.question_id
           ORDER BY a.id DESC LIMIT 100"""
    ).fetchall()
    return templates.TemplateResponse(
        request,
        "history.html",
        {
            "sessions": sessions,
            "attempts": attempts,
        },
    )


@legacy.get("/benchmark", response_class=HTMLResponse)
def benchmark_start(request: Request, conn=Conn):
    remaining = conn.execute(
        "SELECT COUNT(*) FROM questions WHERE pool='protected_benchmark' AND seen_benchmark=0"
    ).fetchone()[0]
    return templates.TemplateResponse(
        request,
        "benchmark.html",
        {
            "remaining": remaining,
        },
    )


@legacy.post("/benchmark/begin")
def benchmark_begin(request: Request, count: int = Form(8), conn=Conn):
    sess = create_session(conn, mode="fresh_benchmark", count=min(count, 25))
    sid = sess["plan"]["session_id"]
    if not sess["questions"]:
        return RedirectResponse("/benchmark", status_code=303)
    _commit(conn)
    return RedirectResponse(f"/question/{sid}/0", status_code=303)


@legacy.get("/admin", response_class=HTMLResponse)
def admin(request: Request, conn=Conn):
    recent_sessions = conn.execute(
        "SELECT id, mode, created_at, seed, algo_version FROM sessions ORDER BY created_at DESC LIMIT 20"
    ).fetchall()
    return templates.TemplateResponse(
        request,
        "admin.html",
        {
            "sessions": recent_sessions,
            "corpus": corpus_summary(conn),
        },
    )


@legacy.get("/admin/why/{sid}", response_class=HTMLResponse)
def admin_why(request: Request, sid: str, conn=Conn):
    plan_row = conn.execute(
        "SELECT plan_json, mode, seed FROM sessions WHERE id=?", (sid,)
    ).fetchone()
    if not plan_row:
        return RedirectResponse("/admin", status_code=303)
    items = json.loads(plan_row["plan_json"])
    enriched = []
    for it in items:
        q = conn.execute(
            "SELECT official_skill, source_test, source_question_number, pool, difficulty FROM questions WHERE id=?",
            (it["question_id"],),
        ).fetchone()
        enriched.append({**it, "meta": dict(q) if q else {}})
    return templates.TemplateResponse(
        request,
        "why.html",
        {
            "items": enriched,
            "sid": sid,
            "mode": plan_row["mode"],
            "seed": plan_row["seed"],
        },
    )


@legacy.get("/admin/tags/{qid}", response_class=HTMLResponse)
def admin_tags(request: Request, qid: int, conn=Conn):
    q = load_question(conn, qid)
    tags = all_tags_with_origin(conn, qid)
    err_tags = conn.execute(
        "SELECT tag, diagnosis_source FROM student_error_tags WHERE question_id=?", (qid,)
    ).fetchall()
    all_tags = config.REASONING_TAGS
    return templates.TemplateResponse(
        request,
        "tags_admin.html",
        {
            "q": q,
            "tags": tags,
            "err_tags": err_tags,
            "all_tags": all_tags,
        },
    )


@legacy.post("/admin/tags/{qid}")
def admin_tags_save(
    request: Request,
    qid: int,
    tag: str = Form(...),
    action: str = Form("add"),
    origin: str = Form("manual"),
    conn=Conn,
):
    if action == "add":
        set_manual(conn, qid, tag)
    else:
        # suppression, not deletion: re-tagging must not resurrect the tag,
        # and the sampler and weakness model must both stop seeing it
        suppress(conn, qid, tag)
    # weakness_cache is keyed on tag associations that just changed, and both
    # /weaknesses and select_drill read it in preference to recomputing. A
    # correction that leaves the cache alone is only half applied.
    compute_weakness(conn)
    _commit(conn)
    return RedirectResponse(f"/admin/tags/{qid}", status_code=303)


# ----------------------------------------------------------------- reports ----
# The database owns the scan boundary and completed report registry. HTML is a
# disposable rendering, so the route never shells out to a generator script.


@practice.get("/reports", response_class=HTMLResponse)
def reports_index(request: Request, conn=Conn):
    status = request.query_params.get("status", "") if request else ""
    messages = {
        "empty": "Nothing new to review.",
        "historical": "Only imported historical attempts were new; checkpoint updated.",
        "failed": "The last report generation failed; try again.",
        "in_progress": "Generation already in progress.",
    }
    return templates.TemplateResponse(
        request,
        "reports.html",
        {
            "report": reports_mod.report_meta(conn),
            "generation_in_progress": reports_mod.generation_in_progress(conn),
            "status_message": messages.get(status),
            "nav": "reports",
        },
    )


@practice.post("/reports/generate")
def reports_generate(request: Request, conn=Conn):
    result = reports_mod.run_report_generation(conn)
    if result.status == reports_mod.COMPLETED and result.report_name:
        return RedirectResponse(f"/reports/{result.report_name}", status_code=303)
    status = {
        reports_mod.NO_OP: "historical"
        if result.through_attempt_id > result.after_attempt_id
        else "empty",
        reports_mod.IN_PROGRESS: "in_progress",
        reports_mod.FAILED: "failed",
    }.get(result.status, "failed")
    return RedirectResponse(f"/reports?status={status}", status_code=303)


@practice.get("/reports/{name}")
def reports_serve(request: Request, name: str, conn=Conn):
    return family.report_response(conn, name)


def create_app(*, household: bool):
    if household:
        household_practice = APIRouter()
        household_practice.include_router(practice)
        household_practice.include_router(mock_exam.router)
        app = family.create_app(household_practice, templates)
        app.dependency_overrides[get_conn] = family.learner_conn
    else:
        if config.legacy_disabled():
            raise RuntimeError("Single-user service disabled. Set SATPREP_FAMILY=1.")
        app = FastAPI(title="satprep", docs_url=None, redoc_url=None)
        app.include_router(practice)
        app.include_router(legacy)
        figures = config.REPO_ROOT / "artifacts" / "images"
        figures.mkdir(parents=True, exist_ok=True)
        app.mount("/figures", StaticFiles(directory=str(figures)), name="figures")
    app.mount(
        "/static",
        StaticFiles(directory=str(config.REPO_ROOT / "satprep" / "static")),
        name="static",
    )
    return app


def app():
    return create_app(household=os.getenv("SATPREP_FAMILY") == "1")
