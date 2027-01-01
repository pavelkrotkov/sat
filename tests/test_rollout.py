import json
from concurrent.futures import ThreadPoolExecutor

from bs4 import BeautifulSoup
from test_family import Browser

from satprep import analytics, config, profiles, server
from satprep.adopt import adopt
from satprep.corpus.clean_bank import build_bank
from satprep.db import db_context
from satprep.profile_backup import backup, restore
from satprep.provision import provision

pytest_plugins = ["test_adopt"]


def fresh_learner(root):
    source, bank = root / "source.json", root / "clean.json"
    rows = [
        dict(
            domain=domain,
            skill=skills[0],
            stem=f"Fresh {domain} {i}?",
            choices=["yes", "no"],
            correct="A",
        )
        for domain, skills in config.OFFICIAL_SKILLS.items()
        for i in range(18)
    ]
    source.write_text(json.dumps(rows))
    build_bank(source, bank)
    learner = profiles.create_profile("Fresh")
    provision(learner.profile_id, bank)
    return learner


def answer(browser, path):
    question = BeautifulSoup(browser.visit(path), "html.parser")
    return browser.visit(
        question.select_one("#answer-form")["action"],
        303,
        question_id=question.select_one("[name=question_id]")["value"],
        letter="B",
        confidence=2,
    )


def enroll(app, old, new):
    parent = Browser(app)
    parent.visit("/setup", 303, pin="123456")
    manage = parent.login("parent", "123456")
    for learner, pin in [(old, "222222"), (new, "333333")]:
        parent.visit(manage, 303, profile_id=learner.profile_id, nickname=learner.nickname, pin=pin)


def test_household_cutover_and_recovery(legacy, tmp_path, monkeypatch):
    conn, drill = legacy
    baseline = analytics.full_dashboard(conn)
    conn.commit()
    old = adopt(config.DB_PATH, "Returning")
    adopt(config.DB_PATH, "Returning", old.profile_id)
    with db_context(old.db_path) as live:
        assert analytics.full_dashboard(live) == baseline
    new = fresh_learner(tmp_path)
    monkeypatch.delenv("SAT_REPORT_LLM", raising=False)
    (tmp_path / "satprep/static").mkdir(parents=True)
    app = server.create_app(household=True)
    enroll(app, old, new)
    a, b = Browser(app), Browser(app)
    one = a.login(old.profile_id, "222222")
    two = b.login(new.profile_id, "333333")
    intro = b.visit(two + "/introduction", 303, action="start")
    next_question = answer(b, b.visit(intro, 303))
    a.app = b.app = server.create_app(household=True)
    resume = one + "/results/" + drill["plan"]["session_id"]
    path = a.visit(resume, 303)
    assert path.endswith("/1")
    assert b.visit(intro, 303) == next_question
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(answer, a, path)
        second = pool.submit(answer, b, next_question)
        assert first.result().startswith(one + "/feedback/")
        path = second.result()
    for _ in range(22):
        path = answer(b, path)
    assert path == intro and "provisional" in b.visit(intro)
    old_report = a.visit(one + "/reports/generate", 303, action="review")
    new_report = b.visit(two + "/reports/generate", 303, action="review")
    assert old_report.endswith(".html") and new_report.endswith(".html")
    previous = a.visit(old_report)
    assert "Fresh " not in previous
    assert "Fresh " in b.visit(new_report)
    b.visit(old_report, 403)
    with db_context(old.db_path) as live:
        checkpoint = analytics.full_dashboard(live)
    generation = backup(old.profile_id)
    before = new.db_path.read_bytes()
    extra = a.visit(one + "/begin", 303, mode="targeted_drill", count=1)
    answer(a, extra)
    with db_context(old.db_path) as live:
        changed = analytics.full_dashboard(live)
        assert changed["corpus"]["attempts_total"] == checkpoint["corpus"]["attempts_total"] + 1
    old.rename("Changed")
    restore(old.profile_id, generation)
    assert old.nickname == "Returning"
    with db_context(profiles.resolve_profile(old.profile_id).db_path) as reopened:
        assert analytics.full_dashboard(reopened) == checkpoint
    assert new.db_path.read_bytes() == before
    a.app = b.app = server.create_app(household=True)
    a.visit(old_report, 403)
    assert "Fresh " in b.visit(new_report)
    again = a.login(old.profile_id, "222222")
    assert a.visit(old_report.replace(one, again)) == previous
    assert analytics.full_dashboard(conn) == baseline
