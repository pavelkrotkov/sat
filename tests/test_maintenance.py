import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from satprep import config
from satprep.db import db_context
from satprep.maintenance import run
from satprep.profiles import create_profile
from satprep.provision import provision


@pytest.fixture
def learners(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(config, "BLUEBOOK_JSON", tmp_path / "wrong_questions.json")
    config.BLUEBOOK_JSON.write_text("must never read global history")
    return create_profile("Red"), create_profile("Blue")


def _scrape(workspace, count):
    root = workspace.root / "imports/bluebook"
    for folder in ("outputs", "artifacts/html", "artifacts/images"):
        (root / folder).mkdir(parents=True)
    (root / "profile_id").write_text(workspace.profile_id)
    (root / "artifacts/images/figure.png").write_text(workspace.nickname)
    records = [
        dict(
            uid=f"shared-{i}",
            question_text=f"{workspace.nickname} {i}",
            answer_status="Correct" if count == 1 else "Incorrect",
            correct_answer="A",
            answer_choices=["one", "two"],
            skill="Inferences",
            subject_bucket=config.SUBJECT,
            images=["artifacts/images/figure.png"],
            html_snapshot_path="artifacts/html/example.html",
        )
        for i in range(count)
    ]
    (root / "outputs/wrong_questions.json").write_text(json.dumps(records))
    return root


@pytest.mark.parametrize("reverse", [False, True])
def test_history_identity_figures_and_archives_are_private_on_retry(learners, reverse):
    for count, workspace in enumerate(learners, 1):
        _scrape(workspace, count)
    order = learners[::-1] if reverse else learners
    for action in ("ingest", "ingest", "repair", "analyze"):
        for workspace in order:
            run(action, workspace.profile_id)
    for count, workspace in enumerate(learners, 1):
        with db_context(workspace.db_path) as conn:
            rows = conn.execute("""SELECT q.passage, q.pool, a.correct, o.bluebook_uid, q.images_json
                FROM questions q JOIN attempts a ON a.question_id=q.id
                JOIN bluebook_occurrences o ON o.question_id=q.id ORDER BY o.bluebook_uid""").fetchall()
            assert len(rows) == count
            for i, row in enumerate(rows):
                assert row[:4] == (
                    f"{workspace.nickname} {i}",
                    "historical",
                    count == 1,
                    f"shared-{i}",
                )
                (image,) = json.loads(row[4])
                assert (workspace.root / "images" / image).read_text() == workspace.nickname
            assert conn.execute("SELECT 1 FROM weakness_cache").fetchone()
        *records, trailer = map(json.loads, workspace.archive().read_text().splitlines())
        assert trailer["profile_id"] == workspace.profile_id
        assert [r["passage"] for r in records] == [
            f"{workspace.nickname} {i}" for i in range(count)
        ]
    assert not (config.REPO_ROOT / "exports").exists()


def _files():
    return {p: p.read_bytes() for p in config.DATA_DIR.rglob("*") if p.is_file()}


def test_invalid_targets_leave_workspaces_untouched(learners):
    a, b = learners
    source = _scrape(a, 1)
    (source / "profile_id").write_text(b.profile_id)
    before = _files()
    run("check", b.profile_id)
    with pytest.raises(FileNotFoundError):
        run("ingest", b.profile_id)
    for target in ("", a.nickname, a.profile_id[:5], a.profile_id):
        with pytest.raises(ValueError):
            run("ingest", target)
    assert _files() == before
    (source / "profile_id").unlink()
    with pytest.raises(ValueError, match="owner"):
        run("check", a.profile_id)
    with db_context(b.db_path) as conn:
        conn.execute("UPDATE profile_owner SET profile_id=?", (a.profile_id,))
    before = _files()
    for action in ("check", "ingest", "analyze", "repair", "export", "restore"):
        with pytest.raises(ValueError, match="owner"):
            run(action, b.profile_id)
    with pytest.raises(ValueError, match="owner"):
        provision(b.profile_id, source, refresh=True)
    assert _files() == before


def test_restore_rejects_other_learner_and_late_corruption(learners):
    a, b = learners
    empty = a.db_path.read_bytes()
    _scrape(a, 2)
    run("ingest", a.profile_id)
    run("export", a.profile_id, "saved.jsonl")
    archive = a.archive("saved.jsonl")
    original = archive.read_bytes()
    b.archive().write_bytes(original)
    with pytest.raises(ValueError):
        run("restore", b.profile_id)
    with pytest.raises(ValueError):
        run("restore", b.profile_id, str(archive))
    with db_context(b.db_path) as conn:
        assert not conn.execute("SELECT 1 FROM questions").fetchone()
    a.db_path.write_bytes(empty)
    archive.write_bytes(original.replace(b"Red 1", b"Red 2"))
    with pytest.raises(ValueError):
        run("restore", a.profile_id, archive.name)
    with db_context(a.db_path) as conn:
        assert not conn.execute("SELECT 1 FROM questions").fetchone()
    archive.write_bytes(original)
    for _ in range(2):
        run("restore", a.profile_id, archive.name)
    with db_context(a.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM bluebook_occurrences").fetchone()[0] == 2
        assert not conn.execute("SELECT 1 FROM attempts").fetchone()


def test_transfer_preflight_before_any_copy(learners, tmp_path):
    a, b = learners
    source = _scrape(a, 1)
    script = Path(__file__).resolve().parents[1] / "deploy/sync-to-server.sh"
    for tool in ("ssh", "rsync"):
        path = tmp_path / tool
        path.write_text(f'#!/bin/sh\necho "{tool} $*"\nexit "$RESULT"\n')
        path.chmod(0o755)

    def sync(*args, result=0):
        env = dict(
            os.environ,
            SATPREP_HOST="test",
            PATH=f"{tmp_path}:{Path(sys.executable).parent}:/usr/bin:/bin",
            RESULT=str(result),
        )
        return subprocess.run([script, *args], env=env, capture_output=True, text=True)

    for args in (
        (),
        (b.profile_id, source, "--apply"),
        (a.profile_id, source, "--apply", "--apply"),
    ):
        attempt = sync(*args)
        assert attempt.returncode and not attempt.stdout
    failed = sync(a.profile_id, source, "--apply", result=1)
    assert failed.returncode and "rsync" not in failed.stdout
    preview = sync(a.profile_id, source)
    assert preview.returncode == 0 and "Dry run" in preview.stdout and "rsync" not in preview.stdout
    applied = sync(a.profile_id, source, "--apply")
    assert applied.returncode == 0
    log = applied.stdout
    assert (
        log.index("check")
        < log.index("prepare")
        < log.index("rsync")
        < log.index("publish")
        < log.index("ingest")
        < log.index("analyze")
    )
    assert f"data/profiles/{a.profile_id}/imports/bluebook/" in log.split("rsync")[1]


def test_snapshot_and_linked_inbox_are_scoped(learners):
    a, b = learners
    root = _scrape(a, 1)
    snapshot = root / "artifacts/html/example.html"
    snapshot.write_text('<div class="question-panel"><div>Local</div><div>Which toy?</div></div>')
    (b.root / "imports/bluebook").symlink_to(root)
    with pytest.raises(ValueError):
        run("check", b.profile_id)
    run("ingest", a.profile_id)
    assert json.loads(a.archive().read_text().splitlines()[0])["stem"] == "Which toy?"


def test_transfer_can_resume_after_empty_directory_or_partial_copy(learners):
    a, _ = learners
    root = a.root / "imports/bluebook"
    root.mkdir()
    run("check", a.profile_id)
    assert not list(root.iterdir())
    first, second = "a" * 32, "b" * 32
    run("prepare", a.profile_id, first)
    partial = root / f"batch-{first}"
    (partial / "outputs").mkdir()
    (partial / "outputs/wrong_questions.json").write_text("[]")
    with pytest.raises(FileNotFoundError):
        run("ingest", a.profile_id)
    with pytest.raises(ValueError):
        run("publish", a.profile_id, first)
    run("check", a.profile_id)
    run("prepare", a.profile_id, second)
    assert (root / "profile_id").read_text() == a.profile_id
    assert not (root / "current").exists()


def test_only_completed_transfer_supplies_snapshot_and_images(learners):
    a, b = learners
    root = a.root / "imports/bluebook"
    other = _scrape(b, 1)
    other_data = (other / "outputs/wrong_questions.json").read_text()
    scrape_data = other_data.replace("Blue 0", "Red 0")
    first, second = "a" * 32, "b" * 32
    for token in (first, second):
        run("prepare", a.profile_id, token)
        batch = root / f"batch-{token}"
        for folder in ("outputs", "artifacts/html", "artifacts/images"):
            (batch / folder).mkdir(parents=True)
        (batch / "outputs/wrong_questions.json").write_text(scrape_data)
    old = root / f"batch-{first}"
    (old / "artifacts/images/figure.png").write_text("old")
    (old / "artifacts/html/example.html").write_text(
        '<div class="question-panel"><div>Stale</div><div>Old?</div></div>'
    )
    run("publish", a.profile_id, first)
    with pytest.raises(ValueError, match="image"):
        run("publish", a.profile_id, second)
    assert (root / "current").read_text() == first
    (root / f"batch-{second}/artifacts/images/figure.png").write_text("new")
    run("publish", a.profile_id, second)
    run("ingest", a.profile_id)
    record = json.loads(a.archive().read_text().splitlines()[0])
    assert record["passage"] == "Red 0"
    assert (a.root / "images" / record["images"][0]).read_text() == "new"
    assert (other / "outputs/wrong_questions.json").read_text() == other_data


def test_repeated_empty_export_never_creates_an_archive(learners):
    a, _ = learners
    for _ in range(2):
        with pytest.raises(RuntimeError, match="empty"):
            run("export", a.profile_id)
        assert not list((a.root / "exports").iterdir())


@pytest.mark.parametrize("sidecar", [".db-wal", ".db-shm"])
def test_check_never_creates_missing_sidecar(learners, sidecar):
    a, _ = learners
    a.db_path.with_suffix(sidecar).touch()
    before = _files()
    with pytest.raises(ValueError, match="sidecars"):
        run("check", a.profile_id)
    assert _files() == before


def test_local_source_blocks_transfer_and_mixed_layout_blocks_ingest(learners):
    a, _ = learners
    root = _scrape(a, 1)
    token = "c" * 32
    run("check", a.profile_id)
    before = _files()
    for action in ("check-transfer", "prepare", "publish"):
        with pytest.raises(ValueError, match="local or synced"):
            run(action, a.profile_id, token)
    assert _files() == before
    (root / "current").write_text(token)
    before = _files()
    for action in ("check", "check-transfer", "ingest", "repair"):
        with pytest.raises(ValueError, match="local or synced"):
            run(action, a.profile_id)
    assert _files() == before


def test_live_owner_probe_honors_wal_without_changing_shared_memory(learners):
    a, b = learners
    with db_context(a.db_path) as writer:
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        writer.execute("UPDATE profile_owner SET profile_id=?", (b.profile_id,))
        writer.commit()
        before = _files()
        with pytest.raises(ValueError, match="owner"):
            run("check-transfer", a.profile_id)
        assert _files() == before
        writer.execute("UPDATE profile_owner SET profile_id=?", (a.profile_id,))
        writer.commit()
        before = _files()
        run("check-transfer", a.profile_id)
        assert _files() == before


def test_restore_fills_missing_details_for_existing_questions(learners):
    learner, _ = learners
    _scrape(learner, 2)
    run("ingest", learner.profile_id)
    with db_context(learner.db_path) as conn:
        qid = conn.execute("SELECT min(id) FROM questions").fetchone()[0]
        conn.execute("INSERT INTO question_tags VALUES (?, 'synthetic', 'manual', '')", (qid,))
    run("export", learner.profile_id)
    with db_context(learner.db_path) as conn:
        conn.execute("DELETE FROM question_tags")
        conn.execute("DELETE FROM bluebook_occurrences")
        conn.execute("UPDATE questions SET rationale='current' WHERE id=?", (qid,))
    for _ in range(2):
        run("restore", learner.profile_id)
    with db_context(learner.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM bluebook_occurrences").fetchone()[0] == 2
        assert (
            conn.execute("SELECT question_id FROM question_tags WHERE tag='synthetic'").fetchone()[
                0
            ]
            == qid
        )
        assert (
            conn.execute("SELECT rationale FROM questions WHERE id=?", (qid,)).fetchone()[0]
            == "current"
        )
