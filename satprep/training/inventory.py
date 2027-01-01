"""Unseen inventory available for practice in one learner workspace."""

from collections.abc import Iterator
from pathlib import Path

from ..corpus.questions import Question, iter_active


def has_mocks(conn):
    return (
        conn.execute("SELECT 1 FROM sqlite_schema WHERE name='mock_exams'").fetchone() is not None
    )


def _mock_ids(conn, *, graded: bool) -> set[int]:
    if not has_mocks(conn):
        return set()
    rows = conn.execute(
        """SELECT json_extract(value, '$.qid') FROM mock_exams, json_each(items)
           WHERE (score IS NOT NULL)=?""",
        (graded,),
    )
    return {row[0] for row in rows}


def reserved_mock_ids(conn) -> set[int]:
    return _mock_ids(conn, graded=False)


def graded_mock_ids(conn) -> set[int]:
    # Mock reviews reveal every key, including those for unanswered questions.
    return _mock_ids(conn, graded=True)


def usable_questions(
    conn, images: Path, pools: tuple[str, ...], *, pending: frozenset[str] = frozenset()
) -> Iterator[Question]:
    reserved = reserved_mock_ids(conn)
    for question in iter_active(conn, pools=pools, displayable_only=True):
        files = (
            [v["file"] for v in question.visuals if v["kind"] == "image"]
            if question.visuals
            else question.images
        )
        if (
            question.id not in reserved
            and question.key
            and all(name in pending or (images / Path(name).name).is_file() for name in files)
        ):
            yield question


def ready_questions(
    conn, images: Path, pool: str, *, pending: frozenset[str] = frozenset()
) -> Iterator[Question]:
    attempted = {row[0] for row in conn.execute("SELECT DISTINCT question_id FROM attempts")}
    attempted.update(graded_mock_ids(conn))
    for question in usable_questions(conn, images, (pool,), pending=pending):
        if not question.seen_benchmark and question.id not in attempted:
            yield question
