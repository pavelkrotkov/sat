import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from conftest import add_question
from test_reports_generation import add_report_attempt

from satprep import cli, config, explanations, profiles, reports
from satprep.db import db_context


@pytest.fixture
def pair(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "legacy.db")
    monkeypatch.setenv("SAT_EXPLAIN_API_KEY", "credential-marker")
    monkeypatch.setenv("SAT_EXPLAIN_MODEL", "auto:generic-free")
    monkeypatch.delenv("SAT_REPORT_LLM", raising=False)
    monkeypatch.setattr(explanations, "_load_index", lambda *_: pytest.fail("shared KB"))
    learners = [profiles.create_profile("Same") for _ in range(2)]
    for learner in learners:
        with db_context(learner.db_path) as conn:
            qid = add_question(
                conn,
                passage="passage-marker",
                choices=[
                    "Rainfall always causes grain yield to increase.",
                    "Rainfall may correlate with grain yield.",
                    "Other",
                    "Last",
                ],
                correct="B",
            )
            add_report_attempt(conn, qid)
    return learners


def review(learner, *args):
    cli.main(["review", "--profile", learner.profile_id, *args])


def generate(learner, name):
    return reports.cli_main(["--profile", learner.profile_id, "--out", name])


def test_shared_ids_private_reviews_and_replay(pair, monkeypatch, capsys, caplog):
    def run(learner, note):
        review(learner, "generate", "--question-id", "1")
        review(learner, "edit", "--id", "1", "--exact-failure", note)
        review(learner, "approve", "--id", "1")
        review(learner, "export", "--id", "1")
        assert generate(learner, "weekly.html") == 0

    notes = ["alpha-private", "beta-private"]
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(run, pair, notes))
    logs = capsys.readouterr().out
    for i, learner in enumerate(pair):
        assert notes[i] not in logs
        for path in ["reports/weekly.html", "exports/review-q1.md"]:
            body = (learner.root / path).read_text()
            assert notes[i] in body and notes[1 - i] not in body
        cli.main(["explain", "--profile", learner.profile_id, "--question-id", "1"])
        assert json.loads(capsys.readouterr().out)["exact_failure"] == notes[i]
    first, second = pair
    review(first, "edit", "--id", "1", "--exact-failure", "revised-private")
    with monkeypatch.context() as patch:
        patch.setattr(reports, "_atomic_write", Mock(side_effect=OSError("passage-marker")))
        assert generate(first, "retry.html") == 1
    captured = capsys.readouterr()
    assert "passage-marker" not in captured.out + captured.err + caplog.text
    assert generate(second, "retry.html") == 0
    assert not (second.root / "reports/retry.html").exists()
    assert generate(first, "retry.html") == 0
    assert generate(first, "duplicate.html") == 0
    assert not (first.root / "reports/duplicate.html").exists()
    assert "revised-private" in (first.root / "reports/retry.html").read_text()
    assert notes[0] in (first.root / "reports/weekly.html").read_text()
    with db_context(first.db_path) as conn:
        assert reports.get_report_watermark(conn) == 1
        error = conn.execute("SELECT error FROM report_runs WHERE status='failed'").fetchone()[0]
        assert "passage-marker" not in error


@pytest.mark.parametrize("target", ["missing", "repeated", "foreign"])
def test_ambiguous_or_foreign_owner_cannot_write(pair, target):
    first, second = pair
    flags = []
    if target == "foreign":
        with db_context(first.db_path) as conn:
            conn.execute("UPDATE profile_owner SET profile_id=?", (second.profile_id,))
        flags = ["--profile", first.profile_id]
    elif target == "repeated":
        flags = ["--profile", first.profile_id, "--profile", second.profile_id]
    before = [learner.db_path.read_bytes() for learner in pair]
    with pytest.raises(SystemExit):
        reports.cli_main(flags)
    with pytest.raises(SystemExit):
        cli.main(["review", *flags, "generate", "--question-id", "1"])
    assert not config.DB_PATH.exists()
    assert before == [learner.db_path.read_bytes() for learner in pair]


def test_private_export_rejects_symlink(pair):
    first, second = pair
    review(first, "generate", "--question-id", "1")
    review(first, "approve", "--id", "1")
    other = second.root / "exports/review-q1.md"
    (first.root / "exports/review-q1.md").symlink_to(other)
    with pytest.raises(SystemExit):
        review(first, "export", "--id", "1")
    assert not other.exists()


def test_model_opt_in_and_safe_job_output(pair, monkeypatch, capsys, caplog):
    call = Mock(side_effect=ValueError("credential-marker passage-marker chosen_letter=A"))
    monkeypatch.setattr(explanations, "_call_llm", call)
    review(pair[0], "generate", "--question-id", "1")
    assert generate(pair[0], "weekly.html") == 0
    assert not call.called
    monkeypatch.setenv("SAT_REPORT_LLM", "1")
    review(pair[1], "generate", "--question-id", "1")
    assert generate(pair[1], "weekly.html") == 0
    assert call.call_count == 2
    captured = capsys.readouterr()
    for marker in ("credential-marker", "passage-marker", "chosen_letter=A"):
        assert marker not in captured.out + captured.err + caplog.text


def test_review_must_match_current_question_and_choice(pair, capsys):
    learner = pair[0]
    review(learner, "generate", "--question-id", "1")
    review(learner, "edit", "--id", "1", "--exact-failure", "approved-note")

    def explain(choice):
        capsys.readouterr()
        cli.main(
            [
                "explain",
                "--profile",
                learner.profile_id,
                "--question-id",
                "1",
                "--student-letter",
                choice,
            ]
        )
        return json.loads(capsys.readouterr().out)["exact_failure"]

    assert explain("A") != "approved-note"
    review(learner, "approve", "--id", "1")
    assert explain("A") == "approved-note"
    assert explain("C") != "approved-note"
    with db_context(learner.db_path) as conn:
        conn.execute("UPDATE questions SET fingerprint='replacement'")
    assert explain("A") != "approved-note"
