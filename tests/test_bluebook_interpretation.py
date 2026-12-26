import json
from contextlib import closing

import pytest

from satprep import config
from satprep.corpus.audit import audit_bluebook, audit_passes
from satprep.corpus.ingest import ingest_bluebook
from satprep.corpus.repair import repair_bluebook
from satprep.db import connect


@pytest.fixture
def source(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(config, "BLUEBOOK_JSON", tmp_path / "source.json")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    return dict(
        uid="colors",
        subject_bucket=config.SUBJECT,
        test_name="Test",
        module="M",
        question_number="7",
        question_text="Colors",
        correct_answer="B",
        my_answer="A",
        answer_status="Unknown",
        explanation="Because",
        html_snapshot_path="review.html",
    )


def _stored(conn):
    (row,) = conn.execute("""SELECT q.id, passage, stem, choices_json, correct_letter, rationale,
        bluebook_uid, test_name, o.module, question_number, o.fingerprint
        FROM questions q JOIN bluebook_occurrences o ON o.question_id=q.id""")
    return tuple(row)


@pytest.mark.parametrize(
    "choices",
    [
        ["B. blue", "A. red"],
        [{"letter": "B", "text": "blue"}, {"letter": "A", "text": "red"}],
        {"B": "blue", "A": "red"},
        ["red", "blue"],
        None,
    ],
)
def test_persisted_parity(source, choices, tmp_path):
    snapshot = choices is None
    if snapshot:
        (tmp_path / "review.html").write_text(
            '<div class="question-panel"><div>HTML</div><div>Which?</div>'
            '<ol class="answer-options"><li>red</li><li>blue</li></ol></div>'
        )
    config.BLUEBOOK_JSON.write_text(json.dumps([dict(source, answer_choices=choices)]))
    row = _run_twice(ingest_bluebook, tmp_path, snapshot)
    assert row == _run_twice(repair_bluebook, tmp_path, snapshot)
    assert row[1:3] == (("HTML", "Which?") if snapshot else ("Colors", ""))
    assert row[4:10] == ("B", "Because", "colors", "Test", "M", "7")
    assert sorted((c["letter"], c["text"], c["is_correct"]) for c in json.loads(row[3])) == [
        ("A", "red", False),
        ("B", "blue", True),
    ]


def _run_twice(command, tmp_path, snapshot):
    with closing(connect(tmp_path / command.__name__)) as conn:
        results = []
        for _ in range(2):
            stats = command(conn)
            results.append(_stored(conn))
            assert conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 0
            warnings = stats.get("fields_warned", len(stats.get("field_warnings", [])))
            assert warnings == int(not snapshot)
            assert audit_passes(audit_bluebook(conn)) == snapshot
        assert results[0] == results[1]
        return results[0]


def test_only_repair_backfills_existing_question(db, source):
    conn, _ = db
    source.update(answer_status="Incorrect")
    config.BLUEBOOK_JSON.write_text(json.dumps([source]))
    ingest_bluebook(conn)
    original = _stored(conn)
    source.update(answer_choices=["B. may benefit", "A. always benefit"])
    config.BLUEBOOK_JSON.write_text(json.dumps([source]))
    ingest_bluebook(conn)
    assert _stored(conn)[3] == "[]"
    assert not conn.execute("SELECT 1 FROM student_error_tags").fetchone()
    for updated in (1, 0):
        assert repair_bluebook(conn)["rows_updated"] == updated
        assert _stored(conn)[0] == original[0]
        assert conn.execute("SELECT 1 FROM student_error_tags").fetchone()
        (attempt,) = conn.execute("SELECT question_id, chosen_letter, correct FROM attempts")
        assert tuple(attempt) == (original[0], "A", 0)
