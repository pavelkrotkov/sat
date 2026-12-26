import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from satprep.corpus.ingest import ingest_bluebook
from satprep.db import db_context

pytest.importorskip("playwright.sync_api")

SELECTED = "You selected answer A."
KEY = "The correct answer is B."
BOTH = f"{SELECTED} {KEY}"


@pytest.mark.parametrize(
    "text, kind, row_status, answer, key, verdict",
    [
        (BOTH, "", "", "A", "B", ""),
        (SELECTED, "", "", "A", "", ""),
        (KEY, "", "", "", "B", ""),
        (BOTH, "Incorrect", "", "A; Incorrect", "B", "Incorrect"),
        (KEY, "Correct", "", "", "B", "Correct"),
        (f"Incorrect. {BOTH}", "", "", "A; Incorrect", "B", "Incorrect"),
        ("You selected answer B. Correct! " + KEY, "", "", "B; Correct", "B", "Correct"),
        (BOTH, "", "Incorrect", "A; Incorrect", "B", "Incorrect"),
        (KEY, "", "Correct", "B; Correct", "B", "Correct"),
    ],
)
def test_review_history(tmp_path, monkeypatch, text, kind, row_status, answer, key, verdict):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from scrape_wrong_questions import ReviewParser

    row = {"uid": "sample", "subject_bucket": "Reading and Writing"}
    if row_status:
        row.update(answer_status=row_status, my_answer=answer)
    container = Mock()
    container.evaluate.side_effect = [{"status_text": text, "status_kind": kind}, ""]
    record, _ = ReviewParser().parse_container(container, row)
    assert record.get("my_answer", "") == answer
    assert record.get("correct_answer", "") == key
    assert record.get("answer_status", "") == verdict

    export = tmp_path / "review.json"
    export.write_text(json.dumps([record]))
    monkeypatch.setattr("satprep.config.BLUEBOOK_JSON", export)
    with db_context(str(tmp_path / "review.db")) as conn:
        stats = ingest_bluebook(conn)
        assert stats["attempts_added"] == int(bool(verdict))
        keys = conn.execute("SELECT correct_letter FROM questions")
        assert [r[0] for r in keys] == ([key] if key else [])
        attempts = conn.execute("SELECT chosen_letter, correct FROM attempts")
        expected = [(answer[:1], int(verdict == "Correct"))] if verdict else []
        assert [tuple(r) for r in attempts] == expected
