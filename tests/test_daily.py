from datetime import timedelta

import pytest
from bs4 import BeautifulSoup
from conftest import add_attempt
from test_family import Browser
from test_foundation import record
from test_introduction import item
from test_onboarding import prepare

from satprep import clock, config, profiles
from satprep.corpus.questions import load
from satprep.db import db_context
from satprep.training.onboarding import start_practice
from satprep.training.progress import session_progress
from satprep.training.sessions import submit_answer
from satprep.training.spacing import update_after_attempt

pytest_plugins = ["test_family"]


def card(browser, base):
    return BeautifulSoup(browser.visit(base + "/"), "html.parser").select_one(".next-up")


def test_daily_follows_intro_then_adapts_after_completion(app, parent, monkeypatch):
    learner, browser, base = prepare(app)
    intro = browser.visit(base + "/introduction", 303, action="start").split("/")[-1]
    with db_context(learner.db_path) as conn:
        ids = session_progress(conn, intro).ids
        for index, qid in enumerate(ids):
            submit_answer(conn, intro, qid, "A", 1 if index == 0 else 3, 0)
        domain = conn.execute(
            "SELECT official_domain FROM questions WHERE id=?", (ids[0],)
        ).fetchone()[0]
        new = {item(conn, domain, f"fresh{i}") for i in range(6)}
    today = card(browser, base)
    assert domain in today.text and "introduction" in today.text
    assert "6 questions · about 12 minutes · untimed" in today.text
    action = today.form["action"]
    path = browser.visit(action, 303, action="start")
    assert not BeautifulSoup(browser.visit(path), "html.parser").select("#timer, #elapsed_ms")
    sid = path.split("/")[-2]
    assert browser.visit(action, 303, action="start") == path
    with db_context(learner.db_path) as conn:
        questions = session_progress(conn, sid).ids
        assert set(questions) == new
        for qid in questions:
            submit_answer(conn, sid, qid, "A", 3, 500)
        assert not conn.execute("SELECT 1 FROM attempts WHERE time_ms IS NOT NULL").fetchone()
    done = card(browser, base)
    assert "practice complete" in done.text and "Resume" not in done.text and not done.form
    assert browser.visit(action, 303, action="start") == f"{base}/results/{sid}"
    tomorrow = clock.now_local() + timedelta(days=2)
    monkeypatch.setattr(clock, "now_local", lambda: tomorrow)
    assert "revisit" in card(browser, base).text
    next_sid = browser.visit(action, 303, action="start").split("/")[-2]
    with db_context(learner.db_path) as conn:
        assert ids[0] == session_progress(conn, next_sid).ids[0]


def test_empty_then_short_bank_skips_unusable_items(app, parent):
    (learner,) = profiles.list_profiles()
    browser = Browser(app)
    base = browser.login(learner.profile_id, "765432")
    browser.visit(base + "/introduction", 303, action="skip")
    with db_context(learner.db_path) as conn:
        item(conn, "", "missing", images=["missing.png"])
        item(conn, "", "reserved", pool="protected_benchmark")
        seen = item(conn, "", "seen")
        conn.execute("UPDATE questions SET seen_benchmark=1 WHERE id=?", (seen,))
    assert not card(browser, base).form
    browser.visit(base + "/daily", 409, action="start")
    with db_context(learner.db_path) as conn:
        assert not conn.execute("SELECT 1 FROM sessions").fetchone()
        only = item(conn, "", "only")
    assert "1 question · about 2 minutes" in card(browser, base).text
    path = browser.visit(base + "/daily", 303, action="start")
    with db_context(learner.db_path) as conn:
        assert session_progress(conn, path.split("/")[-2]).ids == [only]


def test_same_bank_separate_reviews_focus_and_resume_after_sign_out(app, parent):
    (one,) = profiles.list_profiles()
    admin, manage = parent
    admin.visit(manage, 303, nickname="Two", pin="987654")
    two = next(p for p in profiles.list_profiles() if p != one)
    first, second = config.OFFICIAL_DOMAINS[:2]
    browser = Browser(app)
    sessions = {}
    for learner, pin, focus in [(one, "765432", first), (two, "987654", second)]:
        with db_context(learner.db_path) as conn:
            bank = {d: [item(conn, d, i) for i in range(8)] for d in (first, second)}
            if learner == one:
                due = bank[first][0]
                record(conn, "earlier", {due: 3})
                update_after_attempt(conn, due, 1, 3, now=clock.now_local() - timedelta(days=8))
            else:
                add_attempt(conn, bank[second][0], False)
        base = browser.login(learner.profile_id, pin)
        today = card(browser, base)
        assert focus in today.text
        assert ("revisit" if learner == one else "missed") in today.text
        path = browser.visit(today.form["action"], 303, action="start")
        sid = sessions[learner.profile_id] = path.split("/")[-2]
        with db_context(learner.db_path) as conn:
            ids = session_progress(conn, sid).ids
            assert set(ids) <= set(bank[focus])
            if learner == one:
                assert ids[0] == bank[first][0]
            submit_answer(conn, sid, ids[0], "A", 3, 0)
            submit_answer(conn, sid, ids[2], "A", 3, 0)
        browser.visit("/logout/" + base.split("/")[-1], 303, action="logout")
    base = browser.login(one.profile_id, "765432")
    for _ in range(2):
        today = card(browser, base)
        assert "2 of 6 answers saved. Resume at question 2." in today.text
        assert "4 questions left · about 8 minutes (default estimate" in today.text
        page = browser.visit(f"{base}/question/{sessions[one.profile_id]}/1")
        assert "4 questions left · about 8 minutes (default estimate" in page
        assert "2 of 6 answers saved" in page
        assert sessions[two.profile_id] not in str(today)
        assert (
            browser.visit(today.a["href"], 303) == f"{base}/question/{sessions[one.profile_id]}/1"
        )


@pytest.mark.parametrize("intro", [True, False])
def test_daily_excludes_an_open_timed_drill_even_when_the_bank_is_short(app, parent, intro):
    learner, browser, base = prepare(app)
    with db_context(learner.db_path) as conn:
        ids = [r[0] for r in conn.execute("SELECT id FROM questions WHERE pool='fresh_training'")]
    if intro:
        sid = browser.visit(base + "/introduction", 303, action="start").split("/")[-1]
        with db_context(learner.db_path) as conn:
            for qid in session_progress(conn, sid).ids:
                submit_answer(conn, sid, qid, "A", 3, 0)
    else:
        browser.visit(base + "/introduction", 303, action="skip")
    with db_context(learner.db_path) as conn:
        start_practice(conn, [load(conn, qid) for qid in ids[:-1]])
    today = card(browser, base)
    assert "1 question · about 2 minutes" in today.text
    assert ("introduction" in today.text) == intro
    sid = browser.visit(today.form["action"], 303, action="start").split("/")[-2]
    with db_context(learner.db_path) as conn:
        assert session_progress(conn, sid).ids == ids[-1:]


def test_custom_foundation_neither_completes_nor_replaces_the_daily_set(app, parent):
    learner, browser, base = prepare(app)
    browser.visit(base + "/introduction", 303, action="skip")

    def finish(sid):
        with db_context(learner.db_path) as conn:
            for qid in session_progress(conn, sid).ids:
                submit_answer(conn, sid, qid, "A", 3, 0)

    finish(browser.visit(base + "/begin", 303, mode="foundation").split("/")[-1])
    action = card(browser, base).form["action"]
    daily = browser.visit(action, 303, action="start").split("/")[-2]
    finish(daily)
    finish(browser.visit(base + "/begin", 303, mode="foundation").split("/")[-1])
    results = f"{base}/results/{daily}"
    assert card(browser, base).a["href"] == results
    assert browser.visit(action, 303, action="start") == results


def test_drill_does_not_reveal_unfinished_daily_items(app, parent):
    learner, browser, base = prepare(app)
    browser.visit(base + "/introduction", 303, action="skip")
    daily = browser.visit(base + "/daily", 303, action="start").split("/")[-2]
    drill = browser.visit(base + "/begin", 303, mode="targeted_drill", count=40).split("/")[-2]
    with db_context(learner.db_path) as conn:
        reserved = session_progress(conn, daily).ids
        other = session_progress(conn, drill).ids
        assert reserved and other and set(reserved).isdisjoint(other)
