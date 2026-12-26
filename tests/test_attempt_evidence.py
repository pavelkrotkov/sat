from datetime import UTC, datetime

import pytest
from conftest import add_attempt, add_question

from satprep.analytics import high_value_misconceptions
from satprep.training.remediation import compute_patterns, measure_improvement
from satprep.training.sessions import review_payload


@pytest.fixture
def history(db):
    """The snapshot has already replaced A. Only the first attempt can still prove it."""
    conn, _ = db
    qid = add_question(conn, tags=("inference",))
    add_attempt(conn, qid, False, 3, "drill", "2026-01-01", "first")
    conn.execute("""UPDATE attempts SET error_tags='["A"]' WHERE session_id='first'""")
    add_attempt(conn, qid, False, 2, "drill", session_id="second")
    conn.execute("""UPDATE attempts SET error_tags='["B","C","B"]' WHERE session_id='second'""")
    conn.executemany(
        """INSERT INTO student_error_tags (question_id, tag, diagnosis_source, created_at)
           VALUES (?, ?, 'rule', '2026-03-01')""",
        [(qid, "B"), (qid, "C")],
    )
    return conn


def test_reviews_and_top_confidence_miss_use_the_selected_attempt(history):
    assert review_payload(history, "first")[0]["trap_tags"] == ["A"]
    assert review_payload(history, "second")[0]["trap_tags"] == ["B", "C"]
    assert high_value_misconceptions(history)[0]["error_tags"] == ["A"]


def test_distinct_evidence_and_correct_transfer(history):
    # A peer success belongs in the improvement denominator, not the diagnosis count.
    peer = add_question(history, stem="Peer", tags=("inference",))
    add_attempt(history, peer, True)
    now = datetime(2026, 3, 5, tzinfo=UTC)
    patterns = compute_patterns(history, now)
    assert {p.tag: p.evidence_count for p in patterns} == {"A": 1, "B": 1, "C": 1}
    improvement = measure_improvement(history, patterns, now)
    assert improvement["A"]["older_n"] == improvement["A"]["recent_n"] == 1
    assert improvement["A"]["delta"] == -1
    assert improvement["B"]["older_n"] == 0
    assert improvement["B"]["recent_n"] == 2


def test_legacy_snapshot_then_review_inference(history):
    # With no saved diagnoses the current snapshot is all either session can show.
    history.execute("UPDATE attempts SET error_tags='[]', mode='historical'")
    assert set(high_value_misconceptions(history)[0]["error_tags"]) == {"B", "C"}
    assert set(review_payload(history, "first")[0]["trap_tags"]) == {"B", "C"}
    assert {p.tag: p.evidence_count for p in compute_patterns(history)} == {"B": 2, "C": 2}
    history.execute("DELETE FROM student_error_tags")
    assert review_payload(history, "first")[0]["trap_tags"] == ["inference"]
    assert not compute_patterns(history)
