"""Unseen inventory available for practice in one learner workspace."""

from collections.abc import Iterator
from pathlib import Path

from ..corpus.questions import Question, iter_active


def usable_questions(
    conn, images: Path, pools: tuple[str, ...], *, pending: frozenset[str] = frozenset()
) -> Iterator[Question]:
    for question in iter_active(conn, pools=pools, displayable_only=True):
        if question.key and all(
            name in pending or (images / Path(name).name).is_file() for name in question.images
        ):
            yield question


def ready_questions(
    conn, images: Path, pool: str, *, pending: frozenset[str] = frozenset()
) -> Iterator[Question]:
    attempted = {row[0] for row in conn.execute("SELECT DISTINCT question_id FROM attempts")}
    for question in usable_questions(conn, images, (pool,), pending=pending):
        if not question.seen_benchmark and question.id not in attempted:
            yield question
