"""Exercise the household ASGI app with independent browser cookies."""

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

import pytest
from bs4 import BeautifulSoup
from conftest import add_question

from satprep import clock, config, family, profiles, server
from satprep.db import db_context
from satprep.training.sessions import create_session


class Browser:
    def __init__(self, app):
        self.app = app
        self.cookie = ""
        self.address = "127.0.0.1"
        self.origin = "http://localhost"

    async def _request(self, path, data):
        messages = []
        headers = [
            (b"host", b"localhost"),
            (b"cookie", self.cookie.encode()),
            (b"origin", self.origin.encode()),
            (b"content-type", b"application/x-www-form-urlencoded"),
        ]

        async def receive():
            return {"type": "http.request", "body": urlencode(data).encode()}

        async def send(message):
            messages.append(message)

        await self.app(
            {
                "type": "http",
                "asgi": {"spec_version": "2.4"},
                "scheme": "http",
                "method": "POST" if data else "GET",
                "client": (self.address, 1000),
                "path": path,
                "query_string": b"",
                "headers": headers,
            },
            receive,
            send,
        )
        self.headers = {k.decode(): v.decode() for k, v in messages[0]["headers"]}
        if "set-cookie" in self.headers:
            self.cookie = self.headers["set-cookie"].split(";")[0]
        self.html = b"".join(m.get("body", b"") for m in messages).decode()
        return messages[0]["status"]

    def visit(self, path, status=200, **data):
        assert asyncio.run(self._request(path, data)) == status, self.html
        return self.headers.get("location", self.html)

    def login(self, owner, pin):
        return self.visit("/login", 303, owner=owner, pin=pin).rstrip("/")


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "legacy.db")
    return server.create_app(household=True)


@pytest.fixture
def parent(app):
    browser = Browser(app)
    assert "Parent PIN" in browser.visit("/")
    browser.visit("/setup", 303, pin="217435")
    manage = browser.login("parent", "217435")
    assert "Manage learners" in browser.visit(manage)
    browser.visit(manage, 303, nickname="One", pin="765432")
    return browser, manage


def test_local_bootstrap_and_origin(app):
    b = Browser(app)
    b.address = "192.0.2.10"
    b.visit("/setup", 403, pin="123456")
    b.address = "127.0.0.1"
    b.origin = "http://elsewhere"
    b.visit("/setup", 403, pin="123456")
    b.origin = "http://localhost"
    b.visit("/setup", 303, pin="123456")
    b.visit("/setup", 409, pin="654321")
    b.visit("/login", 403, owner="parent", pin="654321")


def test_access_lifetime_and_privilege(app, parent, monkeypatch):
    admin, manage = parent
    b = Browser(app)
    (learner,) = profiles.list_profiles()
    owner = learner.profile_id
    assert owner in b.visit("/")
    for _ in range(5):
        Browser(app).visit("/login", 403, owner=owner, pin="111111")
    b.visit("/login", 429, owner=owner, pin="765432")
    admin.visit(manage, 303, profile_id=owner, nickname="New", pin="867594")
    base = b.login(owner, "867594")
    assert "New" in b.visit(base + "/")
    assert b.headers["cache-control"] == "no-store"
    b.visit(manage, 403)
    b.visit(base.replace("practice", "parent"), 403, nickname="Bad", pin="123456")
    b.visit(base + "/begin", 400, mode="fresh_benchmark")
    b.visit(base + "/begin", 409, mode="error_clinic")
    for route in ("/reports", "/figures/secret", "/admin", "/admin/tags/1", "/benchmark"):
        b.visit(route, 404)
        b.visit(base + route, 404)
    b.visit("/reports/generate", 404, generate="yes")
    admin.visit(manage, 303, profile_id=owner, nickname="New", pin="674319")
    b.visit(base + "/", 403)
    b.visit("/login", 403, owner=owner, pin="867594")
    base = b.login(owner, "674319")
    (config.DATA_DIR / "access" / owner).unlink()
    Browser(app).login(owner, "674319")
    b.visit(base + "/", 403)
    base = b.login(owner, "674319")
    previous = b.cookie
    b.visit(base.replace("practice", "logout"), 303, logout=1)
    b.cookie = previous
    b.visit(base + "/", 403)
    base = b.login(owner, "674319")
    now = family.time()
    monkeypatch.setattr(family, "time", lambda: now + family.LIFETIME + 1)
    b.visit(base + "/", 403)
    admin.visit(manage, 403)
    assert b"674319" not in (config.DATA_DIR / "family.db").read_bytes()
    assert not config.DB_PATH.exists()


def complete_drills(a, b, one, two, sid):
    for i in range(2):
        for browser, base, name, letter in [(a, one, "One", "A"), (b, two, "Two", "B")]:
            question = browser.visit(f"{base}/question/{sid}/{i}")
            assert f"Private {name}" in question
            doc = BeautifulSoup(question, "html.parser")
            answer = doc.select_one("#answer-form")["action"]
            assert answer == f"{base}/answer/{sid}/{i}"
            data = {
                "question_id": doc.select_one("[name=question_id]")["value"],
                "letter": letter,
                "confidence": 1,
            }
            feedback = browser.visit(answer, 303, **data)
            assert f"Private {name}" in browser.visit(feedback)
            if i == 0:
                history = BeautifulSoup(browser.visit(base + "/history"), "html.parser")
                resume = history.find("a", string="Resume")["href"]
                assert browser.visit(resume, 303) == f"{base}/question/{sid}/1"
    return data


def test_colliding_drills_and_switched_browser(app, parent, monkeypatch):
    admin, manage = parent
    admin.visit(manage, 303, nickname="Two", pin="987654")
    owners = {p.nickname: p for p in profiles.list_profiles()}
    monkeypatch.setattr("satprep.training.sampler.utc_now", lambda: "2026-01-05T10:00:00+00:00")
    for learner in owners.values():
        with db_context(learner.db_path) as db:
            for n in range(2):
                add_question(
                    db, passage=f"Private {learner.nickname} {n}", pool="historical", correct="B"
                )
    a, b = Browser(app), Browser(app)
    one = a.login(owners["One"].profile_id, "765432")
    two = b.login(owners["Two"].profile_id, "987654")

    def start(browser, base):
        path = browser.visit(base + "/begin", 303, mode="error_clinic", count=2)
        assert path.startswith(base + "/question/")
        return path.split("/")[-2]

    with ThreadPoolExecutor() as pool:
        first = pool.submit(start, a, one)
        second = pool.submit(start, b, two)
        sid = first.result()
        assert sid == second.result()
    old_cookie = a.cookie
    data = complete_drills(a, b, one, two, sid)
    for browser, base, name, other in [(a, one, "One", "Two"), (b, two, "Two", "One")]:
        assert "Private " + name in browser.visit(f"{base}/review/{sid}")
        assert "Private " + other not in browser.html
        assert f"{base}/review/{sid}" in browser.visit(f"{base}/results/{sid}")
        score = "0/2" if name == "One" else "2/2"
        assert score in browser.html
        assert f"{base}/results/{sid}" in browser.visit(base + "/progress")
        assert score in browser.html
        assert name in browser.visit(base + "/history")
        assert (
            BeautifulSoup(browser.html, "html.parser")
            .select_one("table tr:nth-of-type(2) td:nth-of-type(5)")
            .text
            == score[0]
        )
    switched = a.login(owners["Two"].profile_id, "987654")
    assert "Two" in a.visit(switched + "/")
    for url in [
        "/history",
        "/progress",
        f"/results/{sid}",
        f"/review/{sid}",
        f"/question/{sid}/0",
        f"/feedback/{sid}/0",
    ]:
        a.visit(one + url, 403)
        Browser(app).visit(two + url, 403)
        a.visit(url, 404)
    a.visit(f"{one}/answer/{sid}/1", 403, **data)
    a.visit(f"{one}/feedback/{sid}/0", 403, reason="misread text")
    a.visit(one + "/begin", 403, mode="error_clinic")
    a.cookie = old_cookie
    a.visit(one + "/", 403)
    for learner in owners.values():
        with db_context(learner.db_path) as db:
            rows = db.execute("SELECT correct,self_report_reason FROM attempts").fetchall()
            assert [tuple(r) for r in rows] == [(learner.nickname == "Two", "")] * 2
            assert db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1


def test_picker_shows_current_login_and_distinguishes_duplicate_names(app, parent):
    admin, manage = parent
    admin.visit(manage, 303, nickname="One", pin="765432")
    learners = profiles.list_profiles()
    labels = {p.profile_id: f"One · {p.profile_id[-8:]}" for p in learners}
    assert len(labels) == 2
    management = BeautifulSoup(admin.visit(manage), "html.parser")
    for owner, label in labels.items():
        assert label in management.find("input", value=owner).find_parent("form").text
    picker = BeautifulSoup(admin.visit("/"), "html.parser")
    assert "Signed in as Parent" in picker.text
    assert picker.find("a", href=manage)
    for owner, label in labels.items():
        assert picker.find("option", value=owner).text == label
    logout = picker.select_one('form[action^="/logout/"]')["action"]
    admin.visit(logout, 303, logout=1)
    admin.visit(manage, 403)
    assert "Signed in as" not in admin.visit("/")

    for owner, label in labels.items():
        base = admin.login(owner, "765432")
        assert f"Signed in as {label}" in admin.visit(base + "/")
        picker = BeautifulSoup(admin.visit("/"), "html.parser")
        assert f"Signed in as {label}" in picker.text
        assert picker.find("a", href=base + "/history")
        logout = picker.select_one('form[action^="/logout/"]')["action"]
        admin.visit(logout, 303, logout=1)
        admin.visit(base + "/", 403)


@pytest.mark.parametrize("lock", ["BEGIN IMMEDIATE", "BEGIN"])
def test_busy_store_rejects_enrollment_and_reset_before_profile_changes(parent, monkeypatch, lock):
    admin, manage = parent
    (learner,) = profiles.list_profiles()
    connect = sqlite3.connect
    with closing(connect(config.DATA_DIR / "family.db")) as locked:
        locked.execute(lock)
        locked.execute("SELECT * FROM accounts").fetchall()
        monkeypatch.setattr(
            sqlite3, "connect", lambda *args, **kw: connect(*args, **{**kw, "timeout": 0})
        )
        admin.visit(manage, 503, nickname="Unenrolled", pin="432109")
        admin.visit(manage, 503, profile_id=learner.profile_id, nickname="Changed", pin="432109")
    assert profiles.list_profiles() == [learner]
    assert learner.nickname == "One"
    admin.login(learner.profile_id, "765432")


def test_pin_storage_failure_rolls_back_enrollment_and_existing_access(app, parent, monkeypatch):
    admin, manage = parent
    (learner,) = profiles.list_profiles()
    student = Browser(app)
    base = student.login(learner.profile_id, "765432")
    save = family._set_pin

    def fail_save(*args):
        save(*args)
        raise RuntimeError("write failed")

    monkeypatch.setattr(family, "_set_pin", fail_save)
    for profile_id in ("", learner.profile_id):
        with pytest.raises(RuntimeError, match="write failed"):
            admin.visit(manage, profile_id=profile_id, nickname="Changed", pin="432109")
    assert profiles.list_profiles() == [learner]
    assert learner.nickname == "One"
    student.visit(base + "/")
    student.login(learner.profile_id, "765432")


@pytest.mark.parametrize(
    "column,content",
    [("images_json", '["figure.svg"]'), ("visuals_json", '[{"kind":"image","file":"figure.svg"}]')],
)
def test_household_does_not_score_unavailable_figures(app, parent, column, content):
    (learner,) = profiles.list_profiles()
    student = Browser(app)
    base = student.login(learner.profile_id, "765432")
    with db_context(learner.db_path) as db:
        qid = add_question(db, pool="historical")
        db.execute(f"UPDATE questions SET {column}=? WHERE id=?", (content, qid))
    assert "figures" in student.visit(base + "/begin", 409, mode="error_clinic")
    with db_context(learner.db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
        sid = create_session(db, "error_clinic", count=1)["plan"]["session_id"]
    student.visit(f"{base}/question/{sid}/0", 409)
    student.visit(f"{base}/answer/{sid}/0", 409, question_id=qid, letter="B", confidence=3)
    with db_context(learner.db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 0


def test_failed_profile_publication_preserves_credentials_and_sessions(app, parent, monkeypatch):
    admin, manage = parent
    (learner,) = profiles.list_profiles()
    student = Browser(app)
    base = student.login(learner.profile_id, "765432")

    def fail_move(source, target):
        raise OSError("publication failed")

    for method, owner in [("rename", ""), ("replace", learner.profile_id)]:
        with monkeypatch.context() as patch:
            patch.setattr(Path, method, fail_move)
            with pytest.raises(OSError, match="publication failed"):
                admin.visit(manage, profile_id=owner, nickname="Changed", pin="432109")
    with closing(sqlite3.connect(config.DATA_DIR / "family.db")) as db:
        assert {row[0] for row in db.execute("SELECT owner FROM accounts")} == {
            "parent",
            learner.profile_id,
        }
    assert profiles.list_profiles() == [learner]
    assert learner.nickname == "One"
    student.visit(base + "/")
    admin.visit(manage, 303, profile_id=learner.profile_id, nickname="Renamed", pin="")
    assert "Renamed" in student.visit(base + "/")
    student.login(learner.profile_id, "765432")


def test_rejected_credential_commit_restores_filesystem(app, parent, monkeypatch):
    admin, manage = parent
    (learner,) = profiles.list_profiles()
    connect = sqlite3.connect

    student = Browser(app)
    base = student.login(learner.profile_id, "765432")

    def deny_commit(action, operation, *args):
        if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def guarded(path, *args, **kwargs):
        db = connect(path, *args, **kwargs)
        if path == config.DATA_DIR / "family.db":
            db.set_authorizer(deny_commit)
        return db

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", guarded)
        for owner in ("", learner.profile_id):
            with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
                admin.visit(manage, profile_id=owner, nickname="Changed", pin="432109")
    assert profiles.list_profiles() == [learner]
    assert learner.nickname == "One"
    student.visit(base + "/")
    admin.login(learner.profile_id, "765432")


def _overview_entries(page):
    return {s.get_text(strip=True).split(" · ")[0]: s.get_text() for s in page.select("section")}


def test_parent_overview_week_and_access(app, parent, monkeypatch):
    browser, manage = parent
    path = manage + "/overview"
    assert path in browser.visit(manage)
    (learner,) = profiles.list_profiles()
    browser.visit(manage, 303, nickname="Two", pin="234567")
    second = next(p for p in profiles.list_profiles() if p.nickname == "Two")
    student = Browser(app)
    practice = student.login(second.profile_id, "234567")
    student.visit(practice.replace("/practice/", "/parent/") + "/overview", 403)

    monday = datetime(2026, 3, 2).astimezone()
    now = monday + timedelta(hours=12)
    monkeypatch.setattr(clock, "now_local", lambda: now)
    with db_context(learner.db_path) as db:
        qid = add_question(db)
        later = add_question(db, stem="Later")
        db.executemany(
            "INSERT OR REPLACE INTO question_state(question_id,due_at) VALUES (?,?)",
            [(qid, now.isoformat()), (later, (now + timedelta(seconds=1)).isoformat())],
        )
        db.executemany(
            """INSERT INTO sessions(id,mode,created_at,seed,algo_version,status)
               VALUES (?, 'drill', ?, 'seed', 'v1', ?)""",
            [
                (sid, (monday - timedelta(days=1)).isoformat(), status)
                for sid, status in [
                    ("prior", "completed"),
                    ("done", "completed"),
                    ("partial", "open"),
                ]
            ],
        )
        for sid, seconds, elapsed, mode in [
            ("prior", -1, 8000, "drill"),
            ("done", 0, 12500, "drill"),
            ("done", 10, 0, "drill"),
            ("partial", 300, None, "drill"),
            ("partial", 3600, 3600000, "drill"),
            ("partial", 4000, 2000, "drill"),
            ("import", 5000, 5000, "historical"),
        ]:
            timestamp = (monday + timedelta(seconds=seconds)).astimezone(UTC)
            db.execute(
                """INSERT INTO attempts(session_id,question_id,correct,attempted_at,time_ms,mode)
                          VALUES (?,?,1,?,?,?)""",
                (sid, qid, timestamp.isoformat(), elapsed, mode),
            )
    with db_context(second.db_path) as db:
        qid = add_question(db)
        db.execute(
            """INSERT INTO attempts(session_id,question_id,correct,attempted_at,time_ms,mode)
               VALUES ('partial',?,1,?,7000,'drill')""",
            (qid, now.isoformat()),
        )
    for client in (student, Browser(app)):
        denied = client.visit(path, 403)
        assert learner.profile_id[-8:] not in denied and "Questions answered" not in denied
    before = [p.db_path.read_bytes() for p in (learner, second)]
    page = BeautifulSoup(browser.visit(path), "html.parser")
    assert page.find("a", href=manage, string="Manage learners")
    assert page.find("form", action=manage.replace("/parent/", "/logout/"), method="post")
    entries = _overview_entries(page)
    assert "Questions answered · 1" in entries["Two"]
    assert "7.0 seconds (1 of 1 answers timed)" in entries["Two"]
    first = entries["One"]
    assert "Last practice · 2026-03-02 01:06" in first
    assert "Completed sessions · 1" in first
    assert "Questions answered · 5" in first
    assert "14.5 seconds (2 of 5 answers timed)" in first
    assert "Reviews due now · 1" in first
    assert [p.db_path.read_bytes() for p in (learner, second)] == before
    assert f"Two · {second.profile_id[-8:]}" in student.visit(practice + "/")


def test_overview_distinguishes_unavailable_empty_and_untimed(parent, monkeypatch):
    now = datetime(2026, 3, 4, 12).astimezone()
    monkeypatch.setattr(clock, "now_local", lambda: now)
    browser, manage = parent
    missing = profiles.create_profile("Missing")
    missing.db_path.unlink()
    broken = profiles.create_profile("Broken")
    broken.db_path.write_bytes(b"invalid synthetic database")
    untimed = profiles.create_profile("Untimed")
    with db_context(untimed.db_path) as db:
        qid = add_question(db)
        db.execute(
            """INSERT INTO attempts(session_id,question_id,correct,attempted_at)
                      VALUES ('open',?,1,?)""",
            (qid, now.isoformat()),
        )
    page = BeautifulSoup(browser.visit(manage + "/overview"), "html.parser")
    entries = _overview_entries(page)
    assert "Activity unavailable" in entries["Missing"]
    assert "Activity unavailable" in entries["Broken"]
    assert not missing.db_path.exists()
    assert "No activity this week" in entries["One"]
    assert "Insufficient timing evidence" in entries["Untimed"]
