"""Unseen inventory available for practice in one learner workspace."""

from collections.abc import Iterator
from pathlib import Path

from ..corpus.questions import Question, iter_active


def ready_questions(
    conn, images: Path, pool: str, *, pending: frozenset[str] = frozenset()
) -> Iterator[Question]:
    attempted = {row[0] for row in conn.execute("SELECT DISTINCT question_id FROM attempts")}
    for question in iter_active(conn, pools=(pool,), displayable_only=True):
        if question.seen_benchmark or question.id in attempted or not question.key:
            continue
        if all(name in pending or (images / Path(name).name).is_file() for name in question.images):
            yield question
