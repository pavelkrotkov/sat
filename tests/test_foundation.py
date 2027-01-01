from collections import Counter

from bs4 import BeautifulSoup
from conftest import add_attempt
from test_family import Browser
from test_introduction import item
from test_onboarding import prepare

from satprep import profiles
from satprep.db import db_context
from satprep.training.foundation import plan_foundation
from satprep.training.progress import session_progress

pytest_plugins = ["test_family"]


def test_mixed_foundation_prefers_each_learners_unseen_items(app, parent):
    (one,) = profiles.list_profiles()
    admin, manage = parent
    admin.visit(manage, 303, nickname="Two", pin="987654")
    two = next(p for p in profiles.list_profiles() if p != one)
    seen = None
    for learner, pin in [(one, "765432"), (two, "987654")]:
        with db_context(learner.db_path) as conn:
            levels = {
                item(conn, "", n, difficulty=d): d
                for n, d in enumerate(["easy"] * 5 + ["medium"] * 4 + ["hard", ""])
            }
            if seen is not None:
                add_attempt(conn, seen, False)
        browser = Browser(app)
        base = browser.login(learner.profile_id, pin)
        if learner == one:
            browser.visit(base + "/introduction", 303, action="skip")
        results = browser.visit(base + "/begin", 303, mode="foundation")
        with db_context(learner.db_path) as conn:
            ids = session_progress(conn, results.split("/")[-1]).ids
            assert Counter(levels[qid] for qid in set(ids)) == {"easy": 4, "medium": 4}
            if learner == one:
                seen = next(qid for qid in ids if levels[qid] == "easy")
            else:
                assert seen not in ids


def test_short_foundation_coaches_and_resumes_without_using_reserved_items(app, parent):
    learner, browser, base = prepare(app)
    browser.visit(base + "/introduction", 303, action="start")
    assert "Add easy or medium" in browser.visit(base + "/start")
    browser.visit(base + "/begin", 409, mode="foundation")
    with db_context(learner.db_path) as conn:
        unknown = item(conn, "", "unknown")
        easy = item(conn, "", "easy", difficulty="easy")
        item(conn, "", "missing figure", images=["missing.png"])
        assert set(plan_foundation(conn, learner.root / "images")) == {unknown, easy}
    assert "Short session · 2 questions" in browser.visit(base + "/start")
    results = browser.visit(base + "/begin", 303, mode="foundation")
    path = browser.visit(results, 303)
    for index in range(2):
        doc = BeautifulSoup(browser.visit(path), "html.parser")
        assert not doc.select("#timer, #elapsed_ms")
        action = doc.select_one("#answer-form")["action"]
        data = dict(
            question_id=doc.select_one("[name=question_id]")["value"],
            confidence=3,
            elapsed_ms=900000,
        )
        feedback = browser.visit(action, 303, letter="A", **data)
        assert browser.visit(action, 303, letter="B", **data) == feedback
        page = BeautifulSoup(browser.visit(feedback), "html.parser")
        assert "Correct" in page.text and "Key — A" in page.text
        path = page.select_one("#advance")["href"]
        if index == 0:
            home = browser.visit(page.find("a", string="Pause and return home")["href"])
            assert results in home
            assert browser.visit(base + "/begin", 303, mode="foundation") == results
            assert browser.visit(results, 303) == path
    assert path == results
    browser.visit(results)
    with db_context(learner.db_path) as conn:
        assert tuple(
            conn.execute("SELECT count(*),sum(correct),count(time_ms) FROM attempts").fetchone()
        ) == (2, 2, 0)
        assert (
            conn.execute("SELECT difficulty FROM questions WHERE id=?", (unknown,)).fetchone()[0]
            == ""
        )


def test_same_seed_respects_opposing_histories_before_either_learner_starts(parent):
    (one,) = profiles.list_profiles()
    admin, manage = parent
    admin.visit(manage, 303, nickname="Two", pin="987654")
    two = next(p for p in profiles.list_profiles() if p != one)

    with db_context(one.db_path) as first, db_context(two.db_path) as second:
        levels = ["easy"] * 5 + ["medium"] * 4
        ids = [item(first, "", i, difficulty=d) for i, d in enumerate(levels)]
        assert ids == [item(second, "", i, difficulty=d) for i, d in enumerate(levels)]
        x, y = ids[:2]
        add_attempt(first, x, False, session_id="hist:first")
        add_attempt(first, x, True, session_id="hist:second")
        add_attempt(second, y, False)

        for conn, learner, seen in [(first, one, x), (second, two, y)]:
            selected = plan_foundation(conn, learner.root / "images", seed="same")
            assert set(selected) == set(ids) - {seen}


def test_foundation_labels_every_set_below_target_as_short(app, parent):
    (learner,) = profiles.list_profiles()
    browser = Browser(app)
    base = browser.login(learner.profile_id, "765432")
    for count in range(1, 9):
        with db_context(learner.db_path) as conn:
            item(conn, "", count, difficulty="easy")
        assert ("Short session" in browser.visit(base + "/start")) == (count < 8)
