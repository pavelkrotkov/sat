import json
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from satprep.corpus.ingest import ingest_bluebook
from satprep.db import db_context

SELECTED = "You selected answer A."
KEY = "The correct answer is B."
BOTH = f"{SELECTED} {KEY}"


@pytest.fixture
def scraper(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    # Playwright is a standalone script dependency, absent from the app's CI environment.
    with patch.dict(sys.modules, {"playwright.sync_api": Mock()}):
        import scrape_wrong_questions

    return scrape_wrong_questions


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
def test_review_history(
    scraper, tmp_path, monkeypatch, text, kind, row_status, answer, key, verdict
):
    row = {"uid": "sample", "subject_bucket": "Reading and Writing"}
    if row_status:
        row.update(answer_status=row_status, my_answer=answer)
    container = Mock()
    container.evaluate.side_effect = [{"status_text": text, "status_kind": kind}, ""]
    record, _ = scraper.ReviewParser().parse_container(container, row)
    check_history(tmp_path, monkeypatch, record, answer, key, verdict)


@pytest.mark.parametrize(
    "legacy, text, source, answer, verdict",
    [
        ("Correct", BOTH, "", "A", ""),
        ("Correct", KEY, "", "", ""),
        ("Incorrect", SELECTED, "", "A", ""),
        ("Correct", BOTH, "1 B A; Incorrect Review", "A; Incorrect", "Incorrect"),
        ("Correct", f"Incorrect. {BOTH}", "", "A; Incorrect", "Incorrect"),
    ],
)
def test_rebuild(scraper, tmp_path, monkeypatch, legacy, text, source, answer, verdict):
    snapshot = tmp_path / "review.html"
    snapshot.write_text(f"<p>{text}</p>")
    record = {
        "uid": "sample",
        "subject_bucket": "Reading and Writing",
        "html_snapshot_path": str(snapshot),
        "source_row_text": source,
        "my_answer": f"{'B' if text == KEY else 'A'}; {legacy}",
        "answer_status": "" if text == SELECTED else legacy,
        "correct_answer": "B",
    }
    with patch.object(scraper, "sync_playwright") as start:
        browser = start.return_value.__enter__.return_value.chromium.launch.return_value
        container = browser.new_page.return_value.locator.return_value
        container.evaluate.side_effect = [{"status_text": text}, ""]
        scraper.rehydrate_records_from_snapshots(Mock(), Mock(records={"sample": record}))
    check_history(tmp_path, monkeypatch, record, answer, "B", verdict)


def check_history(tmp_path, monkeypatch, record, answer, key, verdict):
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
