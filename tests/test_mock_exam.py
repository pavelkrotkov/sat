from datetime import datetime

import pytest
from bs4 import BeautifulSoup
from conftest import add_question
from test_family import Browser

from satprep import clock, daily, mock_exam, profiles, server
from satprep.db import db_context
from satprep.training import foundation
from satprep.training.inventory import graded_mock_ids, reserved_mock_ids

pytest_plugins = ["test_family"]


@pytest.fixture
def exam(app, parent):
    (learner,) = profiles.list_profiles()
    (learner.root / "images/chart.png").write_bytes(b"chart")
    with db_context(learner.db_path) as conn:
        for n in range(27):
            add_question(
                conn,
                pool="fresh_training",
                passage=f"Practice {n}",
                correct="C",
                images=["chart.png"],
                rationale="Choice C is correct. Hidden reasoning",
            )
    browser = Browser(app)
    base = browser.login(learner.profile_id, "765432")
    return browser, base, learner


def test_mock_skip_flag_change_submit_and_review(exam):
    browser, base, learner = exam
    assert "Start mock exam" in browser.visit(base + "/start")
    url = browser.visit(base + "/mock/begin", 303, start="yes")
    module = url.rsplit("/", 1)[0]
    html = browser.visit(url)
    assert base + "/figures/chart.png" in html
    assert "required" not in html
    assert browser.visit(url, 303, revision=0, target=1, flag=True) == module + "/1"
    browser.visit(module + "/1", 303, revision=0, target=0, letter="A")
    assert "Flagged" in browser.visit(url)
    browser.visit(module + "/1", 400, revision=0, target=1, letter="CX")
    browser.visit(module + "/1", 303, revision=1, target=1, letter="C", flag=True)
    browser.app = server.create_app(household=True)
    resume = browser.visit(base + "/mock/begin", 303, start="yes")
    assert resume == module + "/1"
    html = browser.visit(resume)
    assert "1 of 27 answered" in html
    soup = BeautifulSoup(html, "html.parser")
    assert soup.select_one('[name="letter"][checked]')["value"] == "C"
    assert soup.select_one('[name="flag"][checked]')
    for secret in (
        "Hidden reasoning",
        "confidence",
        "Correct answer",
        "is_correct",
        "Practice tip",
        "Key —",
    ):
        assert secret not in html
    with db_context(learner.db_path) as conn:
        assert not conn.execute("SELECT * FROM attempts").fetchall()
    for mode in ("targeted_drill", "foundation"):
        browser.visit(base + "/begin", 409, mode=mode)
    check = browser.visit(resume, 303, revision=2, target=27, letter="C")
    assert "26 unanswered" in browser.visit(check)
    browser.visit(module + "/submit", 400, confirm=False, revision=4)
    result = browser.visit(module + "/submit", 303, confirm=True, revision=4)
    assert "1 of 27 correct" in browser.visit(result)
    assert "Unanswered" in browser.visit(url)
    review = browser.visit(resume)
    assert "Hidden reasoning" in review and "Correct answer <b>C" in review
    assert (
        review.index("Correct answer <b>C")
        < review.index("Hidden reasoning")
        < review.index(base + "/figures/chart.png")
    )
    assert "Practice tip (derived)" in review
    browser.visit(url, 303, revision=0, target=1, letter="C")
    browser.visit(module + "/submit", 303, confirm=True, revision=0)
    assert "1 of 27 correct" in browser.visit(result)
    assert result in browser.visit(base + "/start")
    assert "Only 0" in browser.visit(base + "/mock/begin", 409, start="yes")
    browser.visit(base + "/begin", 303, mode="targeted_drill")


@pytest.mark.parametrize("arrival", ["save", "resume", "start", "stale_submit"])
def test_server_deadline_is_inclusive(exam, monkeypatch, arrival):
    browser, base, _ = exam
    now = "2026-01-01T23:50:00+00:00"
    monkeypatch.setattr(clock, "now_local", lambda: datetime.fromisoformat(now))
    url = browser.visit(base + "/mock/begin", 303, start="yes")
    assert "32:00" in browser.visit(url)
    now = "2026-01-02T00:21:59.999999+00:00"
    assert "0:01" in browser.visit(url)
    browser.visit(url, 303, revision=0, target=0, letter="C")
    now = "2026-01-02T00:22:00+00:00"
    if arrival == "start":
        assert "Review mock exam" in browser.visit(base + "/start")
    if arrival == "stale_submit":
        browser.visit(url.rsplit("/", 1)[0] + "/submit", 303, confirm=True, revision=0)
    if arrival == "save":
        browser.visit(url, 303, revision=0, target=1, letter="B")
    html = browser.visit(url)
    assert "Time expired" in html and "1 of 27 correct" in html
    assert "Hidden reasoning" in html
    assert "mock-answer" not in html
    assert "Exam clock 32:00 of 32:00" in BeautifulSoup(html, "html.parser").get_text()
    assert "Active time unavailable" in html


def test_short_inventory_never_borrows_ineligible_items(exam):
    browser, base, learner = exam
    with db_context(learner.db_path) as conn:
        conn.execute("UPDATE questions SET active=0 WHERE id=1")
        add_question(conn, pool="protected_benchmark", passage="secret")
        add_question(conn, pool="fresh_training", passage="broken", images=["missing.png"])
        add_question(conn, pool="fresh_training", passage="missing key", correct="")
        add_question(conn, pool="fresh_training", passage="missing choice", choices=["a", "b"])
    assert "Only 26" in browser.visit(base + "/mock/begin", 409, start="yes")
    assert "Start mock exam" in browser.visit(base + "/start")


def test_mock_requires_own_scope_and_own_exam(exam, parent):
    browser, base, learner = exam
    url = browser.visit(base + "/mock/begin", 303, start="yes")
    admin, manage = parent
    admin.visit(manage, 303, nickname="Two", pin="987654")
    other = next(p for p in profiles.list_profiles() if p != learner)
    peer = Browser(browser.app)
    peer_base = peer.login(other.profile_id, "987654")
    peer.visit(url, 403)
    guessed = url.replace(base, peer_base)
    peer.visit(guessed, 404)
    peer.visit(guessed + "/similar", 404, start="yes")
    peer.visit(guessed, 404, revision=0, target=0, letter="C")
    peer.visit(guessed.rsplit("/", 1)[0] + "/submit", 404, confirm=True, revision=0)
    assert "0 of 27 answered" in browser.visit(url)


def test_source_bank_edits_do_not_change_exam_or_review(exam):
    browser, base, learner = exam
    url = browser.visit(base + "/mock/begin", 303, start="yes")
    original = browser.visit(url)
    with db_context(learner.db_path) as conn:
        conn.execute("""UPDATE questions SET passage='changed', stem='edited', choices_json='[]',
                     images_json='[]', correct_letter='B', rationale='replaced', active=0""")
    page = browser.visit(url)
    assert "Practice " in page and "edited" not in page
    assert "Hidden reasoning" not in original and "Hidden reasoning" not in page
    assert base + "/figures/chart.png" in page
    browser.visit(url, 303, revision=0, target=27, letter="C")
    result = browser.visit(url.rsplit("/", 1)[0] + "/submit", 303, confirm=True, revision=1)
    assert "1 of 27 correct" in browser.visit(result)
    review = browser.visit(url)
    assert "Hidden reasoning" in review and "Correct answer <b>C" in review
    assert base + "/figures/chart.png" in review and "Practice " in review


def test_stale_tab_cannot_clear_a_saved_answer_or_flag(exam):
    browser, base, _ = exam
    url = browser.visit(base + "/mock/begin", 303, start="yes")
    browser.visit(url, 303, revision=0, target=0, letter="B", flag=True)
    browser.visit(url, 409, revision=0, target=1, letter="")
    page = BeautifulSoup(browser.visit(url), "html.parser")
    assert page.select_one('[name="letter"][checked]')["value"] == "B"
    assert page.select_one('[name="flag"][checked]')
    assert page.select_one('[name="revision"]')["value"] == "1"


def test_overdue_questions_stay_reserved_until_grading_and_respect_outer_transaction(
    exam, monkeypatch
):
    browser, base, learner = exam
    now = "2026-01-01T00:00:00+00:00"
    monkeypatch.setattr(clock, "now_local", lambda: datetime.fromisoformat(now))
    browser.visit(base + "/mock/begin", 303, start="yes")
    now = "2026-01-01T00:32:00+00:00"
    with db_context(learner.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        reserved = reserved_mock_ids(conn)
        assert len(reserved) == 27 and not graded_mock_ids(conn)
        assert mock_exam.overview(conn)[0]["score"] == 0
        assert graded_mock_ids(conn) == reserved and not reserved_mock_ids(conn)
        conn.rollback()
        assert reserved_mock_ids(conn) == reserved


def test_resume_tracks_question_reopened_from_confirmation(exam):
    browser, base, _ = exam
    first = browser.visit(base + "/mock/begin", 303, start="yes")
    summary = browser.visit(first, 303, revision=0, target=27, letter="C")
    links = BeautifulSoup(browser.visit(summary), "html.parser").select('a[href*="/mock/"]')
    target = links[4]["href"]
    assert "Question 5 of 27" in browser.visit(target)
    assert browser.visit(base + "/mock/begin", 303, start="yes") == target


def test_stale_summary_cannot_finalize_changed_answers(exam):
    browser, base, _ = exam
    url = browser.visit(base + "/mock/begin", 303, start="yes")
    module = url.rsplit("/", 1)[0]
    summary = browser.visit(url, 303, revision=0, target=27, letter="C")
    original = BeautifulSoup(browser.visit(summary), "html.parser")
    stale = original.select_one('[name="revision"]')["value"]
    browser.visit(module + "/2", 303, revision=0, target=27, letter="C")
    browser.visit(module + "/submit", 409, confirm=True, revision=stale)
    current = BeautifulSoup(browser.visit(summary), "html.parser")
    assert "25 unanswered" in current.get_text()
    revision = current.select_one('[name="revision"]')["value"]
    result = browser.visit(module + "/submit", 303, confirm=True, revision=revision)
    assert "2 of 27 correct" in browser.visit(result)


def test_missing_inline_figure_excluded_from_daily_and_mock(exam):
    browser, base, learner = exam
    with db_context(learner.db_path) as conn:
        conn.execute(
            """UPDATE questions SET visuals_json='[{"kind":"image","file":"missing.png"}]'"""
        )
        assert not daily.recommendation(conn, learner, learner.root / "images")["plan"].questions
    browser.visit(base + "/mock/begin", 409, start="yes")


def test_mock_review_exposes_even_skips_without_recording_practice_attempts(exam):
    browser, base, learner = exam
    first = browser.visit(base + "/mock/begin", 303, start="yes")
    module = first.rsplit("/", 1)[0]
    browser.visit(module + "/submit", 303, confirm=True, revision=0)
    images = learner.root / "images"
    with db_context(learner.db_path) as conn:
        fresh = {add_question(conn, pool="fresh_training", passage=f"New {i}") for i in range(8)}
        assert set(foundation.plan_foundation(conn, images, seed=1)) == fresh
        plan = daily.recommendation(conn, learner, images)["plan"]
        assert len(plan.questions) == 6
        assert {q.id for q in plan.questions} <= fresh
        assert not conn.execute("SELECT * FROM attempts").fetchall()


@pytest.mark.parametrize("older_exam", [False, True])
def test_similar_question_requires_submission_and_keeps_mock_score(exam, older_exam):
    browser, base, learner = exam
    with db_context(learner.db_path) as conn:
        conn.execute("UPDATE questions SET official_skill='Transitions'")
    url = browser.visit(base + "/mock/begin", 303, start="yes")
    with db_context(learner.db_path) as conn:
        if older_exam:
            conn.execute("UPDATE mock_exams SET items=json_remove(items, '$[0].skill')")
        else:
            conn.execute("UPDATE questions SET official_skill='Boundaries'")
        fresh = add_question(
            conn, passage="New example", skill="Transitions", pool="fresh_training"
        )
    browser.visit(url, 303, revision=0, target=27, letter="B")
    assert "/similar" not in browser.visit(url)
    browser.visit(url + "/similar", 404, start="yes")
    result = browser.visit(url.rsplit("/", 1)[0] + "/submit", 303, confirm=True, revision=1)
    assert url + "/similar" in browser.visit(url)
    drill = browser.visit(url + "/similar", 303, start="yes")
    assert "New example" in browser.visit(drill)
    browser.visit(
        drill.replace("/question/", "/answer/"), 303, question_id=fresh, letter="A", confidence=3
    )
    assert "0 of 27 correct" in browser.visit(result)
    assert "No fresh question" in browser.visit(url)


def test_mock_wall_time_freezes_at_submission_and_active_visits_accumulate(exam, monkeypatch):
    browser, base, learner = exam
    now = "2026-01-01T10:00:00+00:00"
    monkeypatch.setattr(clock, "now_local", lambda: datetime.fromisoformat(now))
    url = browser.visit(base + "/mock/begin", 303, start="yes")
    module = url.rsplit("/", 1)[0]
    with db_context(learner.db_path) as conn:
        conn.execute("ALTER TABLE mock_exams DROP COLUMN wall_ms")
    now = "2026-01-01T10:01:00+00:00"
    browser.visit(url, 303, revision=0, target=0, letter="A", elapsed_ms=45000)
    assert "0:11 ahead" in browser.visit(url)
    now = "2026-01-01T10:02:00+00:00"
    browser.visit(url, 303, revision=1, target=27, letter="C", elapsed_ms=15000)
    result = browser.visit(module + "/submit", 303, confirm=True, revision=2)
    now = "2026-01-01T11:20:00+00:00"
    text = BeautifulSoup(browser.visit(result), "html.parser").get_text()
    assert "Exam clock 2:00 of 32:00" in text and "0:48 behind" in text
    assert "2:00 per answered question" in text and "Active total 1:00" in text
    assert "Active time on this question 1:00" in browser.visit(url)
    with db_context(learner.db_path) as conn:
        conn.execute("ALTER TABLE mock_exams DROP COLUMN wall_ms")
    old = BeautifulSoup(browser.visit(result), "html.parser").get_text()
    assert "Exam clock unavailable" in old and "Pace unavailable" in old
