"""Unseen inventory available for practice in one learner workspace."""

import json
from collections.abc import Iterator
from pathlib import Path

from .. import clock
from ..corpus.questions import Question, iter_active


def has_mocks(conn):
    return (
        conn.execute("SELECT 1 FROM sqlite_schema WHERE name='mock_exams'").fetchone() is not None
    )


def reserved_mock_ids(conn) -> set[int]:
    if not has_mocks(conn):
        return set()
    row = conn.execute(
        "SELECT items FROM mock_exams WHERE score IS NULL AND deadline>?", (clock.utc_now(),)
    ).fetchone()
    return {i["qid"] for i in json.loads(row[0])} if row else set()


def usable_questions(
    conn, images: Path, pools: tuple[str, ...], *, pending: frozenset[str] = frozenset()
) -> Iterator[Question]:
    reserved = reserved_mock_ids(conn)
    for question in iter_active(conn, pools=pools, displayable_only=True):
        if (
            question.id not in reserved
            and question.key
            and all(
                name in pending or (images / Path(name).name).is_file() for name in question.images
            )
        ):
            yield question


def ready_questions(
    conn, images: Path, pool: str, *, pending: frozenset[str] = frozenset()
) -> Iterator[Question]:
    attempted = {row[0] for row in conn.execute("SELECT DISTINCT question_id FROM attempts")}
    # Mock reviews reveal every key, including those for unanswered questions.
    if has_mocks(conn):
        attempted.update(
            row[0]
            for row in conn.execute(
                "SELECT json_extract(value, '$.qid') FROM mock_exams, json_each(items)"
            )
        )
    for question in usable_questions(conn, images, (pool,), pending=pending):
        if not question.seen_benchmark and question.id not in attempted:
            yield question
