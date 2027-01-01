import pytest
from bs4 import BeautifulSoup
from conftest import add_attempt
from test_family import Browser
from test_introduction import item

from satprep import analytics, config, profiles, server
from satprep.db import db_context
from satprep.training.progress import session_progress
from satprep.training.sampler import select_drill
from satprep.training.sessions import complete_session, submit_answer

pytest_plugins = ["test_family"]


def prepare(app):
    (learner,) = profiles.list_profiles()
    with db_context(learner.db_path) as conn:
        for domain in config.OFFICIAL_DOMAINS:
            for n in range(6):
                item(conn, domain, n, rationale="Secret explanation", tags=["synthetic"])
        item(conn, domain, "reserved", pool="protected_benchmark")
    browser = Browser(app)
    return learner, browser, browser.login(learner.profile_id, "765432")


def check_paused(browser, base, sid, index, learner):
    path = f"{base}/question/{sid}/{index}"
    for url in [f"/review/{sid}", f"/feedback/{sid}/0", f"/results/{sid}", f"/question/{sid}/0"]:
        assert browser.visit(base + url, 303) == path
    assert sid not in browser.visit(base + "/history")
    assert sid not in browser.visit(base + "/progress")
    browser.visit(f"{base}/introduction/{sid}/practice", 409, action="practice")
    generated = browser.visit(base + "/reports/generate", 303, action="review")
    assert generated == base + "/reports?status=empty"
    with db_context(learner.db_path) as conn:
        assert not conn.execute("SELECT 1 FROM attempts").fetchone()
        assert not analytics.domain_evidence(conn)
        assert not analytics.practice_profile(conn, "tag")
        assert not analytics.next_action(conn)["focus_tag"]
        assert not select_drill(conn, "targeted_drill")["items"]
    browser.app = server.create_app(household=True)
    home = BeautifulSoup(browser.visit(base + "/"), "html.parser")
    assert f"{index} of 24 answers saved. Resume at question {index + 1}." in home.text
    resume = home.find("a", string="Resume")["href"]
    assert browser.visit(resume, 303) == path


def test_untimed_intro_withholds_feedback_until_last_answer(app, parent):
    learner, browser, base = prepare(app)
    assert "Skip to practice" in browser.visit(base + "/")
    entry = base + "/introduction"
    results = browser.visit(entry, 303, action="start", grade="10", goals="grammar")
    assert browser.visit(entry, 303, action="start") == results
    sid = results.split("/")[-1]
    path = browser.visit(results, 303)
    for index in range(24):
        assert path == f"{base}/question/{sid}/{index}"
        doc = BeautifulSoup(browser.visit(path), "html.parser")
        assert not doc.select("#timer, #elapsed_ms")
        assert "Secret explanation" not in doc.text
        assert f"{index} of 24 answers saved" in doc.text
        data = dict(
            question_id=doc.select_one("[name=question_id]")["value"],
            confidence=3,
            elapsed_ms=90000000,
        )
        url = doc.select_one("#answer-form")["action"]
        path = browser.visit(url, 303, letter="B" if index == 0 else "A", **data)
        assert browser.visit(url, 303, letter="B", **data) == path
        if index in (7, 15):
            check_paused(browser, base, sid, index + 1, learner)
    assert path == results
    page = BeautifulSoup(browser.visit(results), "html.parser")
    assert "limited evidence" in page.text
    assert "median time" not in page.text
    assert sorted([td.text for td in row.select("td")] for row in page.select("tbody tr")) == [
        ["5", "6", "0"],
        *[["6", "6", "0"]] * 3,
    ]
    progress = BeautifulSoup(browser.visit(base + "/progress"), "html.parser")
    assert "No completed sessions yet" not in progress.text
    link = progress.select_one("a[href*='/results/']")
    assert link["href"] == results
    assert "limited evidence" in browser.visit(link["href"])
    report = browser.visit(base + "/reports/generate", 303, action="review")
    assert "untimed" in browser.visit(report)
    assert (
        browser.visit(base + "/reports/generate", 303, action="review")
        == base + "/reports?status=empty"
    )
    assert "Secret explanation" in browser.visit(base + "/review/" + sid)
    with db_context(learner.db_path) as conn:
        assert tuple(conn.execute("SELECT grade,goals FROM onboarding").fetchone()) == (
            "10",
            "grammar",
        )
        assert tuple(
            conn.execute("SELECT count(*),sum(correct),count(time_ms) FROM attempts").fetchone()
        ) == (24, 23, 0)
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1


def test_skip_is_durable_and_does_not_use_inventory(app, parent):
    learner, browser, base = prepare(app)
    assert browser.visit(base + "/introduction", 303, action="skip") == base + "/start"
    assert "Start drill" in browser.visit(base + "/")
    with db_context(learner.db_path) as conn:
        assert not conn.execute("SELECT 1 FROM attempts").fetchone()
        assert not conn.execute("SELECT 1 FROM sessions").fetchone()
        assert not conn.execute("SELECT 1 FROM questions WHERE seen_benchmark").fetchone()

    path = browser.visit(base + "/begin", 303, mode="targeted_drill", count=1)
    doc = BeautifulSoup(browser.visit(path), "html.parser")
    assert doc.select_one("#timer")
    browser.visit(
        doc.select_one("#answer-form")["action"],
        303,
        question_id=doc.select_one("[name=question_id]")["value"],
        letter="A",
        confidence=2,
        elapsed_ms=51000,
    )
    with db_context(learner.db_path) as conn:
        assert conn.execute("SELECT time_ms FROM attempts").fetchone()[0] == 51000


def test_imported_only_and_other_profile_cannot_start_or_open_plan(app, parent):
    learner, browser, base = prepare(app)
    results = browser.visit(base + "/introduction", 303, action="start")
    admin, manage = parent
    admin.visit(manage, 303, nickname="Two", pin="987654")
    second = next(p for p in profiles.list_profiles() if p != learner)
    with db_context(second.db_path) as conn:
        add_attempt(conn, item(conn, config.OFFICIAL_DOMAINS[0], "past", pool="historical"), False)
    other = Browser(app)
    two = other.login(second.profile_id, "987654")
    assert "Start drill" in other.visit(two + "/")
    assert other.visit(two + "/introduction", 303, action="start") == two + "/start"
    other.visit(results, 403)
    assert other.visit(results.replace(base, two), 303) == two + "/start"


def test_empty_bank_explains_shortages_and_can_skip(app, parent):
    (learner,) = profiles.list_profiles()
    browser = Browser(app)
    base = browser.login(learner.profile_id, "765432")
    home = BeautifulSoup(browser.visit(base + "/"), "html.parser").text
    for domain in config.OFFICIAL_DOMAINS:
        assert f"{domain} — 0 available, 6 required" in home
    assert "Skip to practice" in home
    browser.visit(base + "/introduction", 409, action="start")
    browser.visit(base + "/introduction", 303, action="skip")
    assert "Start drill" in browser.visit(base + "/")
    with db_context(learner.db_path) as conn:
        assert not conn.execute("SELECT 1 FROM sessions").fetchone()


@pytest.mark.parametrize("letter, confidence", [("A", 3), ("A", 1), ("B", 3)])
def test_intro_plan_uses_completed_profile_evidence_only(app, parent, letter, confidence):
    learner, browser, base = prepare(app)
    results = browser.visit(base + "/introduction", 303, action="start")
    sid = results.split("/")[-1]
    domain = config.OFFICIAL_DOMAINS[-1]
    with db_context(learner.db_path) as conn:
        ids = session_progress(conn, sid).ids
        focus_id = conn.execute(
            "SELECT id FROM questions WHERE official_domain=? AND pool='fresh_training' LIMIT 1",
            (domain,),
        ).fetchone()[0]
        for qid in ids:
            choice, rating = (letter, confidence) if qid == focus_id else ("A", 3)
            submit_answer(conn, sid, qid, choice, rating, 99000)
        fresh = {item(conn, domain, f"new {i}") for i in range(6)}
        item(conn, domain, "missing", images=["missing.png"])
        assert analytics.practice_profile(conn, "tag")[0]["seen"] == 24
        assert analytics.recent_session_scores(conn) == []
        assert analytics.trend_by_tag(conn) == []
        assert all(b["n"] == 0 for b in analytics.transfer_performance(conn).values())

    page = BeautifulSoup(browser.visit(results), "html.parser")
    focus = letter == "B" or confidence == 1
    if focus:
        assert page.select_one(".next-up strong").text == domain
        review = browser.visit(page.select_one("a[href*='/review/']")["href"])
        assert "Secret explanation" in review
    else:
        assert "mixed drill" in page.text
    form = page.select_one("form[action$='/practice']")
    drill = browser.visit(form["action"], 303, action="practice")
    assert "timer" in browser.visit(drill)
    with db_context(learner.db_path) as conn:
        drill_id = drill.split("/")[-2]
        practice_ids = session_progress(conn, drill_id).ids
        assert len(set(practice_ids)) == 6
        assert set(practice_ids) <= set(ids) | fresh
        if focus:
            assert set(practice_ids) == fresh
        else:
            domains = dict(conn.execute("SELECT id, official_domain FROM questions"))
            assert {domains[qid] for qid in practice_ids} == set(config.OFFICIAL_DOMAINS)
            assert len(set(practice_ids) & fresh) == 3
        for qid in practice_ids:
            submit_answer(conn, drill_id, qid, "A", 3, 37500)
        transfer = analytics.transfer_performance(conn)
        assert transfer["old_exact_questions"]["n"] == (0 if focus else 3)
        assert transfer["fresh_other"]["n"] == (6 if focus else 3)
        assert transfer["new_questions_sharing_weak_tags"]["n"] == 0
        summary = complete_session(conn, drill_id)
        assert summary["median_time_s"] == 37.5
        assert analytics.session_comparison(conn, drill_id, summary)["baseline"] is None
        assert [row["id"] for row in analytics.recent_session_scores(conn)] == [drill_id]
    admin, manage = parent
    admin.visit(manage, 303, nickname="Two", pin="987654")
    second = next(p for p in profiles.list_profiles() if p != learner)
    with db_context(second.db_path) as conn:
        assert not analytics.domain_evidence(conn)
        assert not analytics.practice_profile(conn, "tag")
