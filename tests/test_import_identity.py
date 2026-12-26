import json
from contextlib import closing

import pytest

from satprep import config
from satprep.corpus.archive import export_corpus, restore_corpus
from satprep.corpus.ingest import ingest_bluebook
from satprep.corpus.qbank_fetch import insert_qbank_row
from satprep.db import connect
from satprep.training.sampler import select_drill

OPTIONS = ["one", "two", "three", "four"]
BANK = {
    "passage": "Example 0",
    "stem": "",
    "choices": [
        {"letter": letter, "text": text, "is_correct": letter == "A"}
        for letter, text in zip("ABCD", OPTIONS, strict=True)
    ],
    "correct": "A",
    "ext_id": "bank-1",
}


def _assert_historical(conn, qid):
    (question,) = conn.execute("SELECT * FROM questions")
    assert question["id"] == qid
    assert question["pool"] == "historical"
    assert json.loads(question["choices_json"]) == BANK["choices"]
    (placement,) = conn.execute(
        "SELECT question_id, bluebook_uid, test_name, module, question_number FROM bluebook_occurrences"
    )
    assert tuple(placement) == (qid, "review", "Practice", "M2", "7")
    assert not select_drill(conn, "fresh_benchmark", count=1, seed="test")["items"]


@pytest.mark.parametrize("bank_first, choices", [(False, []), (True, []), (True, OPTIONS)])
def test_repeat_import_and_restore(db, tmp_path, monkeypatch, bank_first, choices):
    conn, _ = db
    record = {
        "uid": "review",
        "subject_bucket": config.SUBJECT,
        "test_name": "Practice",
        "module": "M2",
        "question_number": 7,
        "question_text": BANK["passage"],
        "answer_choices": choices,
        "correct_answer": "A",
        "answer_status": "Correct",
    }
    path = tmp_path / "history.json"
    path.write_text(json.dumps([record]))
    monkeypatch.setattr(config, "BLUEBOOK_JSON", path)
    if bank_first:
        assert insert_qbank_row(conn, BANK, "batch") == "added"
        assert select_drill(conn, "fresh_benchmark", count=1, seed="test")["items"]
    else:
        ingest_bluebook(conn)
    original = conn.execute("SELECT id, source, provenance_json FROM questions").fetchone()
    for _ in range(2):
        ingest_bluebook(conn)
        assert insert_qbank_row(conn, BANK, "batch") == "duplicate"
    assert conn.execute("SELECT id, source, provenance_json FROM questions").fetchone() == original
    (attempt,) = conn.execute("SELECT question_id FROM attempts")
    assert attempt[0] == original["id"]
    _assert_historical(conn, original["id"])

    _check_round_trip(conn, tmp_path)


def _check_round_trip(conn, tmp_path):
    # Check placement before history can recreate it, then replay both adapters.
    archive = export_corpus(conn, tmp_path / "corpus.jsonl")
    with closing(connect(tmp_path / "restored.db")) as restored:
        restore_corpus(restored, archive)
        assert not restored.execute("SELECT 1 FROM attempts").fetchone()
        qid = restored.execute("SELECT id FROM questions").fetchone()[0]
        _assert_historical(restored, qid)
        assert insert_qbank_row(restored, BANK, "batch") == "duplicate"
        ingest_bluebook(restored)
        _assert_historical(restored, qid)
        other = dict(BANK, ext_id="bank-2", choices=BANK["choices"][:2])
        assert insert_qbank_row(restored, other, "batch") == "added"
