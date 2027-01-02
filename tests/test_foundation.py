from collections import Counter
from datetime import UTC, datetime, timedelta

from bs4 import BeautifulSoup
from conftest import add_attempt
from test_family import Browser
from test_introduction import item
from test_onboarding import prepare

from satprep import config, profiles
from satprep.db import db_context
from satprep.training.foundation import plan_foundation, recommendation
from satprep.training.progress import session_progress
from satprep.training.sampler import persist_session
from satprep.training.spacing import update_after_attempt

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
    result = BeautifulSoup(browser.visit(results), "html.parser")
    assert "Keep practicing foundations" in result.text
    assert "median time" not in result.text
    assert "Active" not in result.text and "pace" not in result.text
    assert {b["value"] for b in result.select("button[name=mode]")} == {
        "foundation",
        "targeted_drill",
    }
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


def record(conn, sid, answers, *, completed=True):
    persist_session(
        conn,
        {
            "session_id": sid,
            "mode": "foundation",
            "seed": sid,
            "algo_version": "test",
            "items": [{"question_id": qid} for qid in answers],
        },
    )
    for qid, rating in answers.items():
        add_attempt(conn, qid, rating > 0, abs(rating), mode="foundation", session_id=sid)
    if completed:
        conn.execute("UPDATE sessions SET status='completed' WHERE id=?", (sid,))


def test_progression_requires_distinct_completed_evidence_and_can_recover(db, tmp_path):
    conn, _ = db
    domain, other = config.OFFICIAL_DOMAINS[:2]
    ids = [item(conn, domain, i, difficulty="medium") for i in range(6)]
    hard = {item(conn, domain, f"hard{i}", difficulty="hard") for i in range(2)}
    item(conn, other, "unrelated", difficulty="hard")
    item(conn, domain, "protected", difficulty="hard", pool="protected_benchmark")
    unknown = item(conn, domain, "unknown")
    now = datetime(2026, 3, 1, tzinfo=UTC)

    def selected():
        return set(plan_foundation(conn, tmp_path, seed=7, now=now))

    record(conn, "five", dict.fromkeys([*ids[:5], unknown], 3))
    record(conn, "repeat", {ids[0]: 3})
    add_attempt(conn, ids[5], True, 3, mode="historical", session_id="repeat")
    protected = item(
        conn, domain, "protected score", difficulty="medium", pool="protected_benchmark"
    )
    record(conn, "excluded", {protected: 3})
    assert selected() == {*ids, unknown}
    record(conn, "sixth", {ids[5]: -3}, completed=False)
    assert selected() == {*ids, unknown}
    conn.execute("UPDATE sessions SET status='completed' WHERE id='sixth'")
    assert selected() == {*ids, *hard}
    assert recommendation(conn, tmp_path).startswith("Try a targeted drill")
    record(conn, "guess", {ids[0]: 1})
    assert selected() == {*ids, unknown}
    record(conn, "miss", {ids[1]: -3})
    assert domain in recommendation(conn, tmp_path) and "missed" in recommendation(conn, tmp_path)
    record(conn, "recovery", {ids[0]: 3, ids[1]: 3})
    assert selected() == {*ids, *hard}


def test_support_and_due_reviews_prioritize_only_eligible_items(db, tmp_path):
    conn, _ = db
    domain, other = config.OFFICIAL_DOMAINS[:2]
    missed, second, *rest = [item(conn, domain, i, difficulty="medium") for i in range(6)]
    help_ids = {item(conn, domain, f"help{i}", difficulty="easy") for i in range(2)}
    for i in range(12):
        item(conn, other, i, difficulty="easy")
        item(conn, other, f"extra{i}", difficulty="medium")
    protected = item(conn, domain, "protected", difficulty="easy", pool="protected_benchmark")
    seen = item(conn, domain, "seen", difficulty="easy")
    conn.execute("UPDATE questions SET seen_benchmark=1 WHERE id=?", (seen,))
    record(conn, "practice", {missed: -3, second: -3, **dict.fromkeys(rest, 3)})
    record(conn, "benchmark", {protected: -3, seen: -3})
    when = datetime(2026, 3, 1, tzinfo=UTC)
    for qid in (missed, protected, seen):
        update_after_attempt(conn, qid, 0, 3, now=when)
    due = datetime.fromisoformat(
        conn.execute("SELECT due_at FROM question_state WHERE question_id=?", (missed,)).fetchone()[
            0
        ]
    )
    assert missed not in plan_foundation(conn, tmp_path, seed=2, now=due - timedelta(seconds=1))
    ids = plan_foundation(conn, tmp_path, seed=2, now=due)
    assert len(set(ids)) == 8
    assert {*help_ids, missed} <= set(ids)
    assert not {protected, seen}.intersection(ids)
    conn.execute("PRAGMA reverse_unordered_selects=ON")
    assert plan_foundation(conn, tmp_path, seed=2, now=due) == ids


def test_easy_results_alone_do_not_unlock_hard_work(db, tmp_path):
    conn, _ = db
    domain = config.OFFICIAL_DOMAINS[0]
    easy = [item(conn, domain, i, difficulty="easy") for i in range(5)]
    first, second = [item(conn, domain, f"mid{i}", difficulty="medium") for i in range(2)]
    hard = item(conn, domain, "challenge", difficulty="hard")
    record(conn, "easy", dict.fromkeys([*easy, first], 3))
    assert hard not in plan_foundation(conn, tmp_path)
    record(conn, "medium", {second: 3})
    assert hard in plan_foundation(conn, tmp_path)


def test_oldest_due_reviews_survive_later_import_and_submillisecond_ties(db, tmp_path):
    conn, _ = db
    reviews = [item(conn, "", i, difficulty="easy") for i in range(4)]
    for i in range(8):
        item(conn, "", f"new{i}", difficulty="easy")
    record(conn, "practice", dict.fromkeys(reviews, 3))
    when = datetime(2026, 3, 1, tzinfo=UTC)
    for offset, qid in enumerate(reversed(reviews)):
        update_after_attempt(conn, qid, 1, 3, now=when + timedelta(microseconds=offset))
    conn.execute("UPDATE question_state SET due_at='invalid' WHERE question_id=?", (reviews[3],))
    add_attempt(conn, reviews[2], False, mode="historical")
    selected = plan_foundation(conn, tmp_path, seed=2, now=when + timedelta(days=5))
    assert set(selected).intersection(reviews) == {reviews[1], reviews[2]}
