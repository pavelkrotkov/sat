"""Exercise the household ASGI app with independent browser cookies."""

import asyncio
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from urllib.parse import urlencode

import pytest
from bs4 import BeautifulSoup
from conftest import add_attempt, add_question
from test_introduction import item

from satprep import clock, config, explanations, family, profiles, reports, server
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
    b.visit("/reports", 404)
    b.visit(base + "/reports")
    for route in ("/figures/secret", "/admin", "/admin/tags/1", "/benchmark"):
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
                "confidence": 3 if i and letter == "A" else 1,
            }
            feedback = browser.visit(answer, 303, **data)
            page = BeautifulSoup(browser.visit(feedback), "html.parser")
            assert f"Private {name}" in page.text
            assert "a" * 64 not in page.text
            if letter == "A":
                assert "Skip reflection" in page.select_one("#advance").text
                assert "Answer saved" in page.text
                assert page.select_one("details select[name=reason][required]")
                assert (
                    "optional" in page.select_one("details:has(select[name=reason]) summary").text
                )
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
                    db,
                    passage=f"Private {learner.nickname} {n}",
                    pool="historical",
                    correct="B",
                    source_test="a" * 64,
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
        assert "a" * 64 not in browser.html
        if name == "One":
            assert "Guessed" in browser.html and "High confidence" in browser.html
        assert (
            "2 missed · 0 correct but unsure"
            if name == "One"
            else "0 missed · 2 correct but unsure"
        ) in browser.html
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


def test_numbered_nicknames_cannot_collide_with_other_accounts(parent):
    admin, manage = parent
    for name in ("One", "One (1)", "Parent · manage learners"):
        admin.visit(manage, 303, nickname=name, pin="912345")
    picker = BeautifulSoup(admin.visit("/"), "html.parser")
    labels = {o["value"]: o.text for o in picker.select("option")}
    assert len(set(labels.values())) == len(labels) == 5
    assert labels.pop("parent") == "Parent · manage learners"
    assert {"One (1)", "One (2)", "One (3)"} <= set(labels.values())
    overview = BeautifulSoup(admin.visit(manage + "/overview"), "html.parser")
    for owner, label in labels.items():
        path = f"{manage}/overview/{owner}"
        assert overview.find("a", href=path).find_parent("section").h2.text == label
        assert f"{label} · Progress" in admin.visit(path)


def test_picker_shows_current_login_and_distinguishes_duplicate_names(app, parent):
    admin, manage = parent
    single = BeautifulSoup(admin.visit("/"), "html.parser")
    assert single.select_one("option").text == "One"
    admin.visit(manage, 303, nickname="One", pin="765432")
    learners = profiles.list_profiles()
    labels = {p.profile_id: f"One ({i})" for i, p in enumerate(learners, 1)}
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
        assert picker.find("option", value=owner).text == labels[owner]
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


@pytest.fixture
def students(app, parent):
    admin, manage = parent
    admin.visit(manage, 303, nickname="Two", pin="987654")
    students = []
    for learner in profiles.list_profiles():
        browser = Browser(app)
        base = browser.login(
            learner.profile_id, "765432" if learner.nickname == "One" else "987654"
        )
        with db_context(learner.db_path) as db:
            qid = add_question(
                db,
                pool="historical",
                passage=f"Private {learner.nickname}",
                choices=["always true", "sometimes true", "third", "fourth"],
                correct="B",
                images=["legacy/graph.svg"],
                rationale=f"Evidence {learner.nickname}",
            )
            db.execute(
                """INSERT INTO attempts(session_id, question_id, chosen_letter, correct,
                confidence, time_ms, mode, attempted_at) VALUES ('first', ?, 'A', 0, 2, 42000,
                'targeted_drill', '2026-03-01T00:00:00+00:00')""",
                (qid,),
            )
        (learner.root / "images/graph.svg").write_text(f"<svg>{learner.nickname}</svg>")
        students.append((learner, browser, base))
    return students


def _check_stale_links(students, links):
    for (learner, browser, base), url in zip(students, links, strict=True):
        browser.visit(base.replace("practice", "logout"), 303, logout=1)
        assert learner.nickname not in browser.visit(url, 403)


def test_figure_rejects_swapped_database(students):
    (learner, browser, base), (other, _, _) = students
    with (
        closing(sqlite3.connect(other.db_path)) as source,
        closing(sqlite3.connect(learner.db_path)) as target,
    ):
        source.backup(target)
    assert learner.nickname not in browser.visit(base + "/figures/graph.svg", 403)


def test_private_figures(students):
    links = []
    for (learner, browser, base), (other, foreign, _) in zip(
        students, reversed(students), strict=True
    ):
        drill = browser.visit(base + "/begin", 303, mode="error_clinic", count=1)
        question = BeautifulSoup(browser.visit(drill), "html.parser")
        url = question.select_one("img")["src"]
        assert browser.visit(url) == f"<svg>{learner.nickname}</svg>"
        assert browser.headers["cache-control"] == "no-store"
        assert learner.nickname not in foreign.visit(url, 403)
        browser.visit("/figures/graph.svg", 404)
        browser.visit(base + "/figures/../satprep.db", 404)
        (learner.root / "images/linked.svg").symlink_to(other.root / "images/graph.svg")
        browser.visit(base + "/figures/linked.svg", 404)
        links.append(url)
    _check_stale_links(students, links)


def _generate(student):
    _, browser, base = student
    return browser.visit(base + "/reports/generate", 303, submit=1)


def _check_renewal(learner):
    with db_context(learner.db_path) as db:
        assert reports.generation_in_progress(db)
        assert reports.run_report_generation(db).status == reports.IN_PROGRESS
        sql = "SELECT lease_expires_at FROM report_runs WHERE id=1 AND status='running'"
        initial = db.execute(sql).fetchone()[0]
        deadline = time.monotonic() + 8
        while db.execute(sql).fetchone()[0] <= initial:
            assert time.monotonic() < deadline, "lease did not advance"
            time.sleep(0.05)


def test_colliding_reports(students, monkeypatch):
    monkeypatch.setenv("SAT_REPORT_LLM", "1")
    monkeypatch.setenv("SAT_EXPLAIN_API_KEY", "synthetic")
    monkeypatch.setattr(reports, "_default_report_name", lambda run: f"weekly-20260301-{run}.html")
    monkeypatch.setattr(explanations, "_load_index", lambda _: pytest.fail("shared index"))
    monkeypatch.setattr(
        reports, "run_report_generation", partial(reports.run_report_generation, lease_seconds=6)
    )
    requester = ContextVar("requester")
    prompts = {}
    opened = []
    connect = reports.connect
    barrier = threading.Barrier(2, timeout=10)

    def generate(student):
        requester.set(student[0])
        return _generate(student)

    def heartbeat(path):
        opened.append(Path(path))
        return connect(path)

    def model(endpoint, model, key, messages):
        learner = requester.get()
        prompts[learner] = str(messages)
        barrier.wait()
        _check_renewal(learner)
        return "{}"

    monkeypatch.setattr(reports, "connect", heartbeat)
    monkeypatch.setattr(explanations, "_call_llm", model)
    with ThreadPoolExecutor() as pool:
        links = list(pool.map(generate, students))
    assert set(opened) == {learner.db_path for learner, _, _ in students}
    assert not config.DB_PATH.exists()
    for i, (learner, browser, base) in enumerate(students):
        other, foreign, _ = students[1 - i]
        assert links[i] == base + "/reports/weekly-20260301-1.html"
        assert links[i] in browser.visit(base + "/reports")
        html = browser.visit(links[i])
        assert "Private " + learner.nickname in html
        assert "Private " + other.nickname not in html
        assert "Evidence " + learner.nickname in prompts[learner]
        assert "Evidence " + other.nickname not in prompts[learner]
        assert "Private " + other.nickname not in prompts[learner]
        assert learner.nickname not in foreign.visit(links[i], 403)
        (learner.root / "reports/orphan.html").write_text("Unregistered")
        browser.visit(base + "/reports/orphan.html", 404)
        browser.visit(base + "/reports/../satprep.db", 404)
        with db_context(learner.db_path) as db:
            assert reports.get_report_watermark(db) == 1
            assert reports.latest_report(db) == learner.root / "reports/weekly-20260301-1.html"
    _check_stale_links(students, links)


def test_report_rejects_foreign_directory(students):
    (learner, _, _), (other, _, _) = students
    with db_context(learner.db_path) as db:
        with pytest.raises(ValueError, match="learner's reports directory"):
            reports.generate_error_report(
                db, after_attempt_id=0, through_attempt_id=0, reports_dir=other.root / "reports"
            )
        result = reports.run_report_generation(db, reports_dir=other.root / "reports")
        assert result.status == reports.FAILED
        assert "learner's reports directory" in result.error
        assert reports.get_report_watermark(db) == 0
    with db_context(other.db_path) as db:
        assert reports.get_report_watermark(db) == 0
    for owner in (learner, other):
        assert not list((owner.root / "reports").iterdir())


def test_private_report_retry(students, monkeypatch):
    first, second = students
    learner, browser, base = first
    other, _, _ = second
    monkeypatch.delenv("SAT_REPORT_LLM", raising=False)
    monkeypatch.setenv("SAT_EXPLAIN_API_KEY", "synthetic")
    monkeypatch.setattr(
        explanations, "_call_llm", lambda *args: pytest.fail("unexpected model call")
    )
    with db_context(learner.db_path) as db:
        reports.mark_report_dirty(db, 1)
    write = reports._atomic_write

    def fail_one(path, content):
        if path.parent == learner.root / "reports":
            raise OSError("write failure")
        write(path, content)

    with monkeypatch.context() as patch, ThreadPoolExecutor() as pool:
        patch.setattr(reports, "_atomic_write", fail_one)
        failed, success = pool.map(_generate, students)
    assert failed == base + "/reports?status=failed"
    assert success.endswith(".html")
    with db_context(other.db_path) as db:
        assert not reports.generation_in_progress(db)
        assert reports.get_report_watermark(db) == 1
        assert not db.execute("SELECT * FROM report_dirty_events").fetchall()
    with db_context(learner.db_path) as db:
        assert reports.get_report_watermark(db) == 0
        assert db.execute("SELECT attempt_id FROM report_dirty_events").fetchone()[0] == 1
    assert learner.nickname in browser.visit(_generate(first))
    with db_context(learner.db_path) as db:
        assert reports.get_report_watermark(db) == 1
        assert not db.execute("SELECT * FROM report_dirty_events").fetchall()


def _overview_entries(page):
    return {s.h2.get_text(strip=True): s.get_text() for s in page.select("section")}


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
    home = BeautifulSoup(student.visit(practice + "/"), "html.parser")
    assert "Signed in as Two" in home.text
    assert second.profile_id[-8:] not in home.text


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


def _progress_data(profile, improved):
    with db_context(profile.db_path) as db:
        qid = add_question(db, pool="fresh_training")
        second = add_question(db, pool="fresh_training", passage="Second")
        db.execute("UPDATE questions SET official_domain=?", (f"Domain {profile.nickname}",))
        for sid, mode, result in [
            ("before", "fresh_benchmark", not improved),
            ("intro", "introduction", True),
            ("other", "foundation", improved),
            ("after", "fresh_benchmark", improved),
        ]:
            db.execute(
                """INSERT INTO sessions(id,mode,created_at,seed,algo_version,status)
                          VALUES (?, ?, '2026-03-01', 'seed', 'v1', 'completed')""",
                (sid, mode),
            )
            add_attempt(db, qid, result, mode=mode, session_id=sid)
            if mode != "introduction":
                db.execute(
                    "UPDATE sessions SET plan_json=json_array(?, ?) WHERE id=?", (qid, second, sid)
                )
                add_attempt(db, second, result, mode=mode, session_id=sid)
        db.execute("""INSERT INTO report_runs(status,started_at,completed_at,
                      after_attempt_id,through_attempt_id,report_name)
                      VALUES ('completed','2026-03-01','2026-03-01',0,4,'same.html')""")
    directory = profile.root / "reports"
    directory.mkdir(exist_ok=True)
    (directory / "same.html").write_text(profile.nickname)
    (directory / "orphan.html").write_text("unregistered")


def test_parent_detail_and_report_scope(parent):
    browser, manage = parent
    browser.visit(manage, 303, nickname="Two", pin="234567")
    overview = manage + "/overview"
    for profile in profiles.list_profiles():
        _progress_data(profile, profile.nickname == "One")
    for profile in profiles.list_profiles():
        before = profile.db_path.read_bytes()
        path = overview + "/" + profile.profile_id
        assert path in browser.visit(overview)
        page = BeautifulSoup(browser.visit(path), "html.parser")
        assert browser.headers["cache-control"] == "no-store"
        assert page.find("a", href=overview)
        assert page.find("form", action=manage.replace("parent", "logout"))
        assert "/practice/" not in browser.html
        assert f"Domain {profile.nickname}" in page.text
        intro = page.find("h2", string="Untimed introduction").find_next("table")
        assert intro.select_one("tbody td").text == "1/1"
        trends = page.find("h2", string="Practice trends").find_next("table")
        assert sorted(h.text for h in trends.select("tbody th")) == [
            "Foundation",
            "Fresh benchmark",
        ]
        trend = trends.find("th", string="Fresh benchmark").parent
        latest, prior = [cell.text for cell in trend.select("td")]
        if profile.nickname == "One":
            assert latest == "2/2 (100.0%)" and prior == "0.0% (1 session, 2 answers)"
            assert "4/6" in page.text
        else:
            assert latest == "0/2 (0.0%)" and prior == "100.0% (1 session, 2 answers)"
            assert "2/6" in page.text
        report = path + "/reports/same.html"
        assert page.find("a", href=report)
        assert browser.visit(report) == profile.nickname
        assert browser.headers["cache-control"] == "no-store"
        assert "sandbox" in browser.headers["content-security-policy"]
        browser.visit(path + "/reports/orphan.html", 404)
        assert profile.db_path.read_bytes() == before


def test_parent_detail_and_report_revoke_old_links(parent):
    browser, manage = parent
    (profile,) = profiles.list_profiles()
    _progress_data(profile, improved=True)
    path = manage + "/overview/" + profile.profile_id
    report = path + "/reports/same.html"
    assert report in browser.visit(path)
    old = browser.cookie
    browser.visit(manage.replace("parent", "logout"), 303, logout=1)
    browser.cookie = old
    browser.visit(path, 403)
    browser.visit(report, 403)
    learner = browser.login(profile.profile_id, "765432")
    for url in (path, report):
        browser.visit(url, 403)
        browser.visit(url.replace(manage, learner.replace("practice", "parent")), 403)


def test_parent_detail_new_and_imported_only(parent):
    browser, manage = parent
    (profile,) = profiles.list_profiles()
    path = manage + "/overview/" + profile.profile_id
    page = browser.visit(path)
    assert "Start with the untimed introduction" not in page
    assert "Add fresh questions" in page
    with db_context(profile.db_path) as db:
        qid = add_question(db, pool="historical")
        add_attempt(db, qid, False)
        db.execute(
            "INSERT OR REPLACE INTO question_state(question_id,due_at) VALUES (?,?)",
            (qid, "2000-01-01T00:00:00+00:00"),
        )
    page = browser.visit(path)
    assert "Imported answers · 1" in page
    assert "No completed practice sessions" in page
    assert "Review the questions due now" in page
    assert "Start with the untimed introduction" not in page


def test_parent_detail_and_registered_report_recheck_owner(parent):
    browser, manage = parent
    (profile,) = profiles.list_profiles()
    _progress_data(profile, improved=True)
    path = manage + "/overview/" + profile.profile_id
    report = path + "/reports/same.html"
    assert report in browser.visit(path)
    assert browser.visit(report) == profile.nickname
    with db_context(profile.db_path) as db:
        db.execute("UPDATE profile_owner SET profile_id='someone-else'")
    browser.visit(path, 404)
    browser.visit(report, 404)


def test_parent_detail_does_not_hide_query_errors(parent):
    browser, manage = parent
    (profile,) = profiles.list_profiles()
    with db_context(profile.db_path) as db:
        db.execute("ALTER TABLE sessions RENAME TO obsolete_sessions")
    with pytest.raises(sqlite3.OperationalError, match="no such table: sessions"):
        browser.visit(manage + "/overview/" + profile.profile_id)


def test_parent_suggestion_checks_available_questions(app, parent):
    browser, manage = parent
    (profile,) = profiles.list_profiles()
    path = manage + "/overview/" + profile.profile_id
    with db_context(profile.db_path) as db:
        for domain in config.OFFICIAL_DOMAINS:
            for n in range(6):
                item(db, domain, n, difficulty="easy")
    before = profile.db_path.read_bytes()
    assert "Start with the untimed introduction" in browser.visit(path)
    assert profile.db_path.read_bytes() == before
    student = Browser(app)
    base = student.login(profile.profile_id, "765432")
    student.visit(base + "/introduction", 303, action="skip")
    with db_context(profile.db_path) as db:
        db.execute("""INSERT INTO sessions(id,mode,created_at,seed,algo_version,status)
                      VALUES ('drill','foundation','2026-03-01','seed','v1','completed')""")
        for row in db.execute(
            "SELECT id FROM questions WHERE official_domain=?", (config.OFFICIAL_DOMAINS[0],)
        ):
            add_attempt(db, row[0], False, mode="foundation", session_id="drill")
    suggestion = f"Keep practicing foundations in {config.OFFICIAL_DOMAINS[0]}"
    assert suggestion in student.visit(base + "/start")
    assert suggestion in browser.visit(path)
    with db_context(profile.db_path) as db:
        db.execute(
            "UPDATE questions SET active=0 WHERE official_domain=?", (config.OFFICIAL_DOMAINS[0],)
        )
    assert suggestion not in browser.visit(path)
    assert suggestion not in student.visit(base + "/start")
    with db_context(profile.db_path) as db:
        db.execute("UPDATE questions SET active=0")
    assert "Add easy or medium questions" in browser.visit(path)


def test_legacy_svg_is_repaired_on_delivery_only(students):
    from xml.etree import ElementTree

    (learner, browser, base), _ = students
    namespace = 'xmlns="http://www.w3.org/2000/svg"'
    raw = (
        '<?xml version="1.0"?>'
        + f'<svg {namespace} width="80" {namespace} {namespace}><text>1&ndash;2&deg; &amp; 3<![CDATA[&nbsp;]]></text></svg>'
    )
    path = learner.root / "images/graph.svg"
    path.write_text(raw)
    svg = browser.visit(base + "/figures/graph.svg")
    assert ElementTree.fromstring(svg)[0].text == "1–2° & 3&nbsp;"
    assert browser.headers["content-type"] == "image/svg+xml"
    assert "sandbox" in browser.headers["content-security-policy"]
    assert path.read_text() == raw


def test_preexisting_drill_cannot_score_a_missing_table(app, parent):
    (learner,) = profiles.list_profiles()
    browser = Browser(app)
    base = browser.login(learner.profile_id, "765432")
    with db_context(learner.db_path) as db:
        qid = add_question(db, pool="historical")
        sid = create_session(db, "error_clinic", count=1)["plan"]["session_id"]
        db.execute(
            "UPDATE questions SET stem='Based on the table, which is true?' WHERE id=?", (qid,)
        )
    assert "incomplete" in browser.visit(f"{base}/question/{sid}/0", 409)
    browser.visit(f"{base}/answer/{sid}/0", 409, question_id=qid, letter="A", confidence=3)
    with db_context(learner.db_path) as db:
        assert not db.execute("SELECT 1 FROM attempts").fetchone()
