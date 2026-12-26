"""A question snapshot can only approximate a missing attempt diagnosis."""

import json


def _saved_tags(raw) -> list[str]:
    try:
        tags = json.loads(raw or "[]")
    except ValueError:
        return []
    if not isinstance(tags, list):
        return []
    return list(dict.fromkeys(t for t in tags if isinstance(t, str) and t))


def diagnosed_attempts(conn, rows):
    """Keep one row per attempt and preserve diagnosis order for lesson selection."""
    snapshots = None
    for row in rows:
        tags = _saved_tags(row["error_tags"])
        if not tags:
            if snapshots is None:
                snapshots = {}
                for qid, tag in conn.execute(
                    "SELECT DISTINCT question_id, tag FROM student_error_tags"
                ):
                    snapshots.setdefault(qid, []).append(tag)
            tags = snapshots.get(row["question_id"], [])
        yield row, tags
