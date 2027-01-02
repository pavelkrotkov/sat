"""Student-facing drill navigation and benchmark disclosure."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from bs4 import BeautifulSoup
from conftest import add_question
from fastapi import HTTPException

from satprep import cli, server
from satprep.db import db_context
from satprep.training import foundation, progress, sampler, sessions


@pytest.fixture
def benchmark(db):
    conn, path = db
    for i in range(3):
        add_question(conn, stem=f"item {i}?", source="cb", pool="protected_benchmark", correct="B")
    conn.commit()
    return conn, path


def test_cli_benchmark_withholds_verdicts(benchmark, monkeypatch, capsys):
    _, path = benchmark
    monkeypatch.setattr(cli, "db_context", lambda: db_context(path))
    letters = iter("BAB")
    monkeypatch.setattr(cli, "_interactive_answer", lambda: (next(letters), 3))
    cli.cmd_benchmark(SimpleNamespace(count=3, seed=None, focus=None))
    questions, summary = capsys.readouterr().out.split("summary:")
    assert not any(
        word in questions for word in ("correct", "wrong", "key:", "REVIEW", "rationale:")
    )
    assert '"correct": 2' in summary
    assert "REVIEW" in summary


def test_benchmark_routes_resume_without_teaching(benchmark):
    conn, _ = benchmark
    session = sessions.create_session(conn, "fresh_benchmark", count=3)
    sid = session["plan"]["session_id"]
    for idx, letter in enumerate("BA"):
        qid = session["questions"][idx]["id"]
        answer = server.answer(None, sid, idx, qid, letter, 3, 100, conn)
        feedback = server.feedback(None, sid, idx, conn)
        review = server.review(None, sid, conn)
        for response in (answer, feedback, review):
            assert response.headers["location"] == f"/question/{sid}/{idx + 1}"
        page = server.question(None, sid, idx + 1, conn).body
        assert not any(text in page for text in (b"in a row", b"Correct!", b"Why", b"Wrong"))

    server.answer(None, sid, 2, session["questions"][2]["id"], "B", 3, 100, conn)
    assert b"item " in server.review(None, sid, conn).body
    post = server.feedback_reason(sid, -1, "misread text", conn)
    assert post.headers["location"] == f"/results/{sid}"


def test_upgrade_finishes_only_covered_open_plans(db):
    conn, path = db
    for i in range(2):
        add_question(
            conn, stem=f"item {i}?", skill="Inference", pool="historical", source="bluebook_test"
        )
    for seed, count in (("full", 2), ("partial", 1)):
        session = sessions.create_session(conn, "hard_mixed", count=2, seed=seed)
        sid = session["plan"]["session_id"]
        for question in session["questions"][:count]:
            sessions.submit_answer(conn, sid, question["id"], "A", 3, 100)
    conn.execute("UPDATE sessions SET status='open'")
    conn.execute("DELETE FROM weakness_cache")
    conn.execute("PRAGMA user_version=5")
    conn.commit()

    with db_context(path) as upgraded:
        assert dict(upgraded.execute("SELECT seed, status FROM sessions")) == {
            "full": "completed",
            "partial": "open",
        }
        assert [s["n"] for s in server.recent_session_scores(upgraded)] == [2]
        assert upgraded.execute("SELECT 1 FROM weakness_cache WHERE entity='Inference'").fetchone()


def test_legacy_completed_partial_drill_can_reopen_results(benchmark):
    conn, _ = benchmark
    session = sessions.create_session(conn, "fresh_benchmark", count=3)
    sid = session["plan"]["session_id"]
    sessions.submit_answer(conn, sid, session["questions"][0]["id"], "A", 3, 100)
    conn.execute("UPDATE sessions SET status='completed' WHERE id=?", (sid,))
    before = conn.total_changes
    assert server.results(None, sid, conn).status_code == 200
    assert conn.total_changes == before


@pytest.mark.parametrize("reason", [False, True])
def test_resume_last_first_and_finish_once(db, monkeypatch, reason):
    conn, _ = db
    for i in range(2):
        add_question(
            conn, stem=f"item {i}?", source="bluebook_test", pool="historical", correct="B"
        )
    session = sessions.create_session(conn, "hard_mixed", count=2, seed="reverse")
    sid = session["plan"]["session_id"]
    first, last = session["questions"]
    refresh = Mock(wraps=progress.compute_weakness)
    monkeypatch.setattr(progress, "compute_weakness", refresh)
    server.answer(None, sid, 1, last["id"], "A", 3, 100, conn)
    page = BeautifulSoup(server.feedback(None, sid, 1, conn).body, "html.parser")
    if reason:
        assert page.select_one("form")["action"] == f"/feedback/{sid}/1"
        url = server.feedback_reason(sid, 1, "misread text", conn).headers["location"]
    else:
        url = page.select_one("#advance")["href"]
    assert url == server.results(None, sid, conn).headers["location"] == f"/question/{sid}/0"
    assert f"/answer/{sid}/0" in server.question(None, sid, 0, conn).body.decode()
    refresh.assert_not_called()
    server.answer(None, sid, 0, first["id"], "B", 3, 100, conn)
    assert (
        conn.execute("SELECT status FROM sessions WHERE id=?", (sid,)).fetchone()[0] == "completed"
    )
    refresh.assert_called_once()
    assert server.results(None, sid, conn).body == server.results(None, sid, conn).body
    refresh.assert_called_once()


def test_follow_up_requires_reviewable_miss_and_fresh_same_skill_item(benchmark, tmp_path):
    conn, _ = benchmark
    conn.execute("UPDATE questions SET official_skill='Transitions'")
    session = sessions.create_session(conn, "fresh_benchmark", count=2)
    sid = session["plan"]["session_id"]
    miss, right = [q["id"] for q in session["questions"]]
    add_question(conn, pool="fresh_training", passage="Different skill", skill="Boundaries")
    add_question(
        conn, pool="fresh_training", passage="Broken", skill="Transitions", images=["missing.png"]
    )
    new = add_question(conn, pool="fresh_training", passage="New", skill="Transitions")
    server.answer(None, sid, 0, miss, "A", 3, 100, conn)
    for qid in (miss, right):
        with pytest.raises(HTTPException) as blocked:
            server.practice_miss(None, sid, qid, conn)
        assert blocked.value.status_code == 404
        conn.rollback()

    server.answer(None, sid, 1, right, "B", 2, 100, conn)
    page = server.review(None, sid, conn).body
    assert f"/review/{sid}/{miss}/similar".encode() in page
    assert f"/review/{sid}/{right}/similar".encode() not in page
    with pytest.raises(HTTPException) as blocked:
        server.practice_miss(None, sid, right, conn)
    assert blocked.value.status_code == 404
    conn.rollback()
    drill = server.practice_miss(None, sid, miss, conn).headers["location"].split("/")[2]
    assert progress.session_progress(conn, drill).ids == [new]
    assert new not in foundation.plan_foundation(conn, tmp_path)
    plan = sampler.select_drill(conn, "targeted_drill", count=10)
    assert new not in {item["question_id"] for item in plan["items"]}
    conn.commit()
    assert b"No fresh question" in server.review(None, sid, conn).body
    with pytest.raises(HTTPException) as stale:
        server.practice_miss(None, sid, miss, conn)
    assert stale.value.status_code == 409
    assert not conn.in_transaction
    server.answer(None, drill, 0, new, "A", 3, 100, conn)
    original = sessions.complete_session(conn, sid)
    assert (original["correct"], original["total"]) == (1, 2)
    assert b"No fresh question" in server.review(None, sid, conn).body


def test_old_null_skill_cannot_match_another_missing_skill(benchmark):
    conn, _ = benchmark
    conn.execute("UPDATE questions SET official_skill='None'")
    session = sessions.create_session(conn, "fresh_benchmark", count=1)
    sid = session["plan"]["session_id"]
    qid = session["questions"][0]["id"]
    add_question(conn, pool="fresh_training", passage="Unrelated", skill="None")
    server.answer(None, sid, 0, qid, "A", 3, 100, conn)
    assert b"no recorded skill" in server.review(None, sid, conn).body
    with pytest.raises(HTTPException) as blocked:
        server.practice_miss(None, sid, qid, conn)
    assert blocked.value.status_code == 409
