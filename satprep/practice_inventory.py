"""Fresh questions suitable for mock exams and single-question follow-ups."""

from pathlib import Path

from fastapi import HTTPException
from fastapi.responses import RedirectResponse

from . import config, family
from .training import onboarding
from .training.inventory import ready_questions
from .training.progress import open_question_ids


def _valid_question(q):
    return (
        (not q.official_domain or q.official_domain in config.OFFICIAL_DOMAINS)
        and bool(q.stem.strip())
        and len(q.choices) == 4
        and {c.letter for c in q.choices if c.text.strip()} == set("ABCD")
        and q.correct_letter in ("A", "B", "C", "D")
    )


def eligible(conn, workspace):
    # A question already assigned to another module could reveal its key mid-exam.
    reserved = open_question_ids(conn)
    images = workspace.root / "images" if workspace else config.IMAGES_DIR
    for q in ready_questions(conn, images, "fresh_training"):
        if q.id in reserved or not _valid_question(q):
            continue
        files = [v["file"] for v in q.visuals if v["kind"] == "image"] if q.visuals else q.images
        if not workspace or all(family.figure_path(workspace, Path(name).name) for name in files):
            yield q


def similar(conn, workspace, skills):
    pending = {skill for skill in skills if skill.strip()}
    matches = {}
    if not pending:
        return matches
    for q in eligible(conn, workspace):
        if q.official_skill not in pending:
            continue
        matches[q.official_skill] = q
        pending.remove(q.official_skill)
        if not pending:
            break
    return matches


def start_similar(conn, workspace, skill):
    question = similar(conn, workspace, [skill]).get(skill)
    if not question:
        raise HTTPException(409, "No fresh question is available for this skill.")
    sid = onboarding.start_practice(conn, [question])
    conn.commit()
    return RedirectResponse(f"/question/{sid}/0", 303)
