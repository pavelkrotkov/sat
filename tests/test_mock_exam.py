import pytest
from bs4 import BeautifulSoup
from conftest import add_question
from test_family import Browser

from satprep import clock, profiles, server
from satprep.db import db_context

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
                rationale="Hidden reasoning",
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
    assert browser.visit(url, 303, target=1, flag=True) == module + "/1"
    browser.visit(module + "/1", 303, target=0, letter="A")
    assert "Flagged" in browser.visit(url)
    browser.visit(module + "/1", 400, target=1, letter="CX")
    browser.visit(module + "/1", 303, target=1, letter="C", flag=True)
    browser.app = server.create_app(household=True)
    resume = browser.visit(base + "/mock/begin", 303, start="yes")
    assert resume == module + "/1"
    html = browser.visit(resume)
    assert "1 of 27 answered" in html
    soup = BeautifulSoup(html, "html.parser")
    assert soup.select_one('[name="letter"][checked]')["value"] == "C"
    assert soup.select_one('[name="flag"][checked]')
    for secret in ("Hidden reasoning", "confidence", "Correct answer", "is_correct"):
        assert secret not in html
    with db_context(learner.db_path) as conn:
        assert not conn.execute("SELECT * FROM attempts").fetchall()
    for mode in ("targeted_drill", "foundation"):
        browser.visit(base + "/begin", 409, mode=mode)
    check = browser.visit(resume, 303, target=27, letter="C")
    assert "26 unanswered" in browser.visit(check)
    browser.visit(module + "/submit", 400, confirm=False)
    result = browser.visit(module + "/submit", 303, confirm=True)
    assert "1 of 27 correct" in browser.visit(result)
    assert "Unanswered" in browser.visit(url)
    review = browser.visit(resume)
    assert "Hidden reasoning" in review and "Correct answer <b>C" in review
    assert base + "/figures/chart.png" in review
    browser.visit(url, 303, target=1, letter="C")
    browser.visit(module + "/submit", 303, confirm=True)
    assert "1 of 27 correct" in browser.visit(result)
    assert result in browser.visit(base + "/start")
    assert "Only 0" in browser.visit(base + "/mock/begin", 409, start="yes")
    browser.visit(base + "/begin", 303, mode="targeted_drill")


@pytest.mark.parametrize("arrival", ["save", "resume", "start"])
def test_server_deadline_is_inclusive(exam, monkeypatch, arrival):
    browser, base, _ = exam
    now = "2026-01-01T23:50:00+00:00"
    monkeypatch.setattr(clock, "utc_now", lambda: now)
    url = browser.visit(base + "/mock/begin", 303, start="yes")
    assert "32:00" in browser.visit(url)
    now = "2026-01-02T00:21:59+00:00"
    assert "0:01" in browser.visit(url)
    browser.visit(url, 303, target=0, letter="C")
    now = "2026-01-02T00:22:00+00:00"
    if arrival == "start":
        assert "Review mock exam" in browser.visit(base + "/start")
    if arrival == "save":
        browser.visit(url, 303, target=1, letter="B")
    html = browser.visit(url)
    assert "Time expired" in html and "1 of 27 correct" in html
    assert "Hidden reasoning" in html
    assert "mock-answer" not in html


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
    peer.visit(guessed, 404, target=0, letter="C")
    peer.visit(guessed.rsplit("/", 1)[0] + "/submit", 404, confirm=True)
    assert "0 of 27 answered" in browser.visit(url)
