import json
import threading
from types import SimpleNamespace

import pytest
from conftest import add_question

from satprep import explanations
from satprep import report_coaching_analysis as coaching_analysis
from satprep import report_coaching_stats as coaching_stats
from satprep import reports as reports_mod
from satprep import server as server_mod


@pytest.mark.parametrize(
    ("report_llm", "api_key", "expected_calls"),
    [(None, "test-key", 0), ("0", "test-key", 0), ("1", "test-key", 1), ("1", "", 0)],
)
def test_report_llm_requires_opt_in_and_credentials(
    monkeypatch, report_llm, api_key, expected_calls
):
    monkeypatch.delenv("SAT_REPORT_LLM", raising=False)
    if report_llm is not None:
        monkeypatch.setenv("SAT_REPORT_LLM", report_llm)
    monkeypatch.setenv("SAT_EXPLAIN_API_KEY", api_key)
    monkeypatch.setenv("SAT_EXPLAIN_MODEL", "auto:generic-free")
    calls = []

    def call_llm(*args, **kwargs):
        calls.append(args)
        return json.dumps({"exact_failure": "Model-generated defect", "confidence": "high"})

    monkeypatch.setattr(explanations, "_call_llm", call_llm)
    result = coaching_analysis.analyze_wrong(
        None,
        {
            "question_id": 1,
            "passage": "Rainfall and grain yield were recorded across twenty seasons.",
            "stem": "Which choice describes the relationship?",
            "chosen_letter": "A",
            "correct_letter": "B",
            "choices_json": json.dumps(
                [
                    {"letter": "A", "text": "Rainfall always causes higher yield."},
                    {"letter": "B", "text": "Rainfall is correlated with yield."},
                ]
            ),
        },
    )

    assert len(calls) == expected_calls
    assert bool(result["fatal_defect"])
    assert (result["fatal_defect"] == "Model-generated defect") == bool(expected_calls)


def _attempt(conn, qid, *, correct, time_ms, tags=(), reason="", confidence=2):
    return conn.execute(
        """INSERT INTO attempts
           (session_id, question_id, chosen_letter, correct, confidence, time_ms,
            mode, attempted_at, error_tags, self_report_reason)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (
            f"issue57:{qid}:{time_ms}",
            qid,
            "B" if correct else "A",
            int(correct),
            confidence,
            time_ms,
            "targeted_drill",
            "2026-09-06T12:00:00+00:00",
            json.dumps(list(tags)),
            reason,
        ),
    ).lastrowid


def test_report_aggregates_canonical_errors_and_timing(db, monkeypatch, tmp_path):
    conn, _ = db
    q1 = add_question(
        conn,
        passage="One effect was found. However, a second result limited it.",
        choices=("This always proves it.", "The narrower claim is supported.", "x", "y"),
        correct="B",
        source="custom_generated",
        pool="fresh_training",
        skill="Inferences",
    )
    q2 = add_question(
        conn,
        passage="Group A increased while group B decreased.",
        choices=("B increased.", "A increased.", "x", "y"),
        correct="B",
        source="custom_generated",
        pool="fresh_training",
        skill="Command of Evidence",
    )
    _attempt(
        conn,
        q1,
        correct=False,
        time_ms=50_000,
        tags=("over_inference",),
        reason="narrowed to two",
        confidence=3,
    )
    _attempt(conn, q1, correct=True, time_ms=80_000)
    through = _attempt(conn, q2, correct=False, time_ms=120_000, tags=("direction_reversal",))
    conn.commit()
    monkeypatch.setattr(reports_mod, "REPORTS_DIR", tmp_path)
    monkeypatch.setattr(
        coaching_analysis,
        "explain_error",
        lambda **_: SimpleNamespace(
            mode="rule",
            tempting_answer="legacy defect text",
            exact_failure="reverses the tested relationship",
            correct_reasoning="Keep the relationship in the direction stated by the evidence.",
            error_taxonomy=[],
        ),
    )

    result = reports_mod.generate_error_report(
        conn, after_attempt_id=0, through_attempt_id=through, reports_dir=tmp_path
    )
    body = result.report_path.read_text()

    assert "Unsupported addition / over-inference — 1 miss (50%)" in body
    assert "Wrong relationship / direction — 1 miss (50%)" in body
    assert "Current coaching rules" in body and "What is actually costing points" in body
    assert "&lt;60 sec" in body
    assert "1:00–1:45" in body and "1:45–2:30" in body and "Error rate" in body
    assert "Dumb summary" in body and "Prediction before choices" in body
    assert "Distractor bait" in body and "Fatal defect" in body and "Next-time rule" in body
    assert "narrowed to two" in body and "high-value confident miss" in body
    assert "<details><summary>Show official College Board rationale</summary>" in body


def test_wrong_answer_reason_is_saved_and_replayed_after_checkpoint(db, monkeypatch, tmp_path):
    conn, _ = db
    qid = add_question(conn, source="custom_generated", pool="fresh_training", correct="B")
    conn.execute(
        """INSERT INTO sessions (id, mode, created_at, seed, algo_version, plan_json, status)
           VALUES ('issue57', 'targeted_drill', '2026-09-06', 's', 'v', ?, 'completed')""",
        (json.dumps([{"question_id": qid}]),),
    )
    attempt_id = _attempt(conn, qid, correct=False, time_ms=50_000)
    conn.execute("UPDATE attempts SET session_id='issue57' WHERE question_id=?", (qid,))
    conn.execute("UPDATE report_checkpoint SET committed_attempt_id=? WHERE id=1", (attempt_id,))
    conn.commit()

    response = server_mod.feedback_reason("issue57", 0, "misread text", conn=conn)
    saved = conn.execute(
        "SELECT self_report_reason FROM attempts WHERE session_id='issue57'"
    ).fetchone()[0]
    dirty = conn.execute("SELECT attempt_id FROM report_dirty_events").fetchone()[0]
    seen = []

    def capture(_conn, rows, **_kwargs):
        seen.extend(rows)
        return "replayed"

    monkeypatch.setattr(reports_mod, "render_report", capture)
    result = reports_mod.run_report_generation(conn, reports_dir=tmp_path, lease_seconds=2)

    assert response.status_code == 303
    assert saved == "misread text"
    assert dirty == attempt_id
    assert result.status == reports_mod.COMPLETED
    assert result.after_attempt_id == attempt_id - 1
    assert seen[0]["self_report_reason"] == "misread text"
    assert conn.execute("SELECT COUNT(*) FROM report_dirty_events").fetchone()[0] == 0
    assert reports_mod.get_report_watermark(conn) == attempt_id


def test_benchmark_self_report_post_never_reveals_verdict(db):
    conn, _ = db
    wrong_qid = add_question(
        conn,
        passage="Synthetic benchmark question one.",
        source="custom_generated",
        pool="fresh_training",
        correct="B",
    )
    correct_qid = add_question(
        conn,
        passage="Synthetic benchmark question two.",
        source="custom_generated",
        pool="fresh_training",
        correct="B",
    )
    conn.execute(
        """INSERT INTO sessions (id, mode, created_at, seed, algo_version, plan_json, status)
           VALUES ('benchmark57', 'fresh_benchmark', '2026-09-06', 's', 'v', ?, 'open')""",
        (json.dumps([{"question_id": wrong_qid}, {"question_id": correct_qid}]),),
    )
    _attempt(conn, wrong_qid, correct=False, time_ms=50_000)
    _attempt(conn, correct_qid, correct=True, time_ms=60_000)
    conn.execute(
        "UPDATE attempts SET session_id='benchmark57' WHERE question_id IN (?, ?)",
        (wrong_qid, correct_qid),
    )
    conn.commit()

    wrong = server_mod.feedback_reason("benchmark57", 0, "misread text", conn=conn)
    correct = server_mod.feedback_reason("benchmark57", 1, "misread text", conn=conn)
    saved = conn.execute(
        "SELECT self_report_reason FROM attempts WHERE session_id='benchmark57' ORDER BY id"
    ).fetchall()

    assert wrong.status_code == correct.status_code == 303
    assert wrong.headers["location"] == correct.headers["location"] == "/results/benchmark57"
    assert [row[0] for row in saved] == ["", ""]


def test_report_rechecks_lease_after_render_before_publish(db, monkeypatch, tmp_path):
    conn, _ = db
    qid = add_question(conn, source="custom_generated", pool="fresh_training", correct="B")
    through = _attempt(conn, qid, correct=False, time_ms=50_000, tags=("over_inference",))
    conn.commit()
    lost = threading.Event()

    def render_and_lose_lease(*args, **kwargs):
        lost.set()
        return "stale report"

    monkeypatch.setattr(reports_mod, "render_report", render_and_lose_lease)
    try:
        reports_mod.generate_error_report(
            conn,
            after_attempt_id=0,
            through_attempt_id=through,
            out_name="lease-loss.html",
            reports_dir=tmp_path,
            abort_event=lost,
        )
    except RuntimeError as exc:
        assert "lease lost" in str(exc)
    else:
        raise AssertionError("lost lease should abort report publication")

    assert not (tmp_path / "lease-loss.html").exists()


def test_timing_keeps_untimed_attempts_visible():
    rows = [
        {"time_ms": 0, "correct": False},
        {"time_ms": None, "correct": True},
        {"time_ms": 50_000, "correct": True},
    ]
    buckets = {row["label"]: row for row in coaching_stats.timing(rows)}

    assert buckets["not recorded"]["attempts"] == 2
    assert buckets["not recorded"]["wrong"] == 1
    assert sum(bucket["attempts"] for bucket in buckets.values()) == len(rows)
