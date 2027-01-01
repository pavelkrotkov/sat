import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import add_attempt, add_question

from satprep import analytics, config, profiles
from satprep.adopt import adopt, restore_legacy
from satprep.db import db_context
from satprep.profile_backup import backup, restore
from satprep.training import sessions, weakness


class FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 3, 12, tzinfo=UTC).astimezone(tz)


@pytest.fixture
def legacy(tmp_path, monkeypatch):
    data = tmp_path / "data"
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(config, "DATA_DIR", data)
    monkeypatch.setattr(config, "DB_PATH", data / "satprep.db")
    monkeypatch.setattr(config, "IMAGES_DIR", tmp_path / "artifacts/images")
    monkeypatch.setattr(config, "IMPORT_DIR", tmp_path / "imports")
    monkeypatch.setattr(analytics, "datetime", FixedClock)
    monkeypatch.setattr(weakness, "datetime", FixedClock)
    with db_context(config.DB_PATH) as conn:
        conn.execute("PRAGMA wal_autocheckpoint=0")
        qid = add_question(
            conn, source="bluebook_test", tags=["scope_shift"], images=["fixture.png"]
        )
        add_attempt(conn, qid, False)
        conn.execute("""INSERT INTO bluebook_occurrences
            (bluebook_uid,test_name,module,question_number,fingerprint,question_id)
            SELECT 'fake','fixture','M1','3',fingerprint,id FROM questions""")
        conn.execute(
            "UPDATE attempts SET error_tags='[\"scope_shift\"]', self_report_reason='edited'"
        )
        conn.execute("INSERT INTO report_dirty_events(attempt_id) VALUES (1)")
        conn.execute("UPDATE question_state SET due_at='2026-03-13T00:00:00+00:00'")
        conn.execute("""INSERT INTO report_runs
            (status,started_at,after_attempt_id,through_attempt_id,report_name)
            VALUES ('completed','2026-03-02',0,1,'fixture.html')""")
        for i in range(3):
            add_question(conn, passage=f"item{i}", pool="fresh_training")
        add_question(conn, passage="benchmark", pool="protected")
        conn.execute("UPDATE questions SET seen_benchmark=1 WHERE passage='benchmark'")
        drill = sessions.create_session(conn, "targeted_drill", count=2, seed="fixture")
        sessions.submit_answer(
            conn, drill["plan"]["session_id"], drill["questions"][0]["id"], "B", 2, 9000
        )
        conn.commit()
        config.IMAGES_DIR.mkdir(parents=True)
        (config.IMAGES_DIR / "fixture.png").write_bytes(b"figure")
        (data / "reports").mkdir()
        (data / "reports/fixture.html").write_text("synthetic")
        config.IMPORT_DIR.mkdir()
        (config.IMPORT_DIR / "inventory.json").write_text("{}")
        yield conn, drill


def test_wal_dry_run_publish_and_snapshot_recovery(legacy, tmp_path):
    conn, drill = legacy
    before = analytics.full_dashboard(conn)
    conn.commit()
    baseline = list(conn.iterdump())
    assert Path(str(config.DB_PATH) + "-wal").stat().st_size > 0
    other = profiles.create_profile("Twin")
    target = adopt(config.DB_PATH, "Twin")
    snapshot = config.DATA_DIR / "legacy-adoption"
    assert not target.root.exists() and not snapshot.exists()
    adopt(config.DB_PATH, "Twin", target.profile_id)
    assert profiles.resolve_profile(target.profile_id) == target
    assert (target.root / "adopted").read_text() == target.profile_id
    assert (target.root / "images/fixture.png").read_bytes() == b"figure"
    assert (target.root / "reports/fixture.html").read_text() == "synthetic"
    assert (target.root / "imports/inventory.json").read_text() == "{}"
    assert not target.root.stat().st_mode & 0o077
    with closing(sqlite3.connect(":memory:")) as expected, db_context(target.db_path) as live:
        conn.backup(expected)
        profiles.bind_owner(expected, target.profile_id)
        assert list(live.iterdump()) == list(expected.iterdump())
        assert analytics.full_dashboard(live) == before
        sessions.submit_answer(
            live, drill["plan"]["session_id"], drill["questions"][1]["id"], "A", 3, 8000
        )
    with pytest.raises(profiles.ProfileError):
        adopt(config.DB_PATH, "Other", "a" * 32)
    assert len(profiles.list_profiles()) == 2
    with db_context(other.db_path) as untouched:
        assert not untouched.execute("SELECT * FROM attempts").fetchall()
    restored = tmp_path / "recovered"
    restore_legacy(restored)
    assert (restored / "data/reports/fixture.html").read_text() == "synthetic"
    assert (restored / "artifacts/images/fixture.png").read_bytes() == b"figure"
    with db_context(restored / "data/satprep.db") as recovered:
        assert list(recovered.iterdump()) == baseline == list(conn.iterdump())
        assert analytics.full_dashboard(recovered) == before
    (snapshot / "learner/reports/fixture.html").write_text("damaged")
    with pytest.raises(profiles.ProfileError, match="verification"):
        restore_legacy(tmp_path / "another")


def test_refuse_existing_target_missing_asset_and_active_writer(legacy):
    conn, _ = legacy
    other = profiles.create_profile("Twin")
    with pytest.raises(profiles.ProfileError):
        adopt(config.DB_PATH, "Twin", other.profile_id)
    with pytest.raises(profiles.ProfileError, match="serving database"):
        adopt(Path("data/satprep.db"), "Twin", "b" * 32)
    conn.execute("BEGIN IMMEDIATE")
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        adopt(config.DB_PATH, "Twin", "b" * 32)
    conn.rollback()
    (config.IMAGES_DIR / "fixture.png").unlink()
    with pytest.raises(profiles.ProfileError, match="figure"):
        adopt(config.DB_PATH, "Twin", "b" * 32)
    assert profiles.list_profiles() == [other]
    assert not (config.DATA_DIR / "legacy-adoption").exists()


def test_failed_publication_keeps_legacy_and_snapshot(legacy, monkeypatch):
    conn, _ = legacy
    baseline = list(conn.iterdump())
    original = Path.rename

    def fail_publish(self, target):
        if target.parent.name == "profiles":
            raise OSError("cutover")
        return original(self, target)

    monkeypatch.setattr(Path, "rename", fail_publish)
    with pytest.raises(OSError, match="cutover"):
        adopt(config.DB_PATH, "Twin", "c" * 32)
    assert not profiles.list_profiles()
    assert not config.legacy_disabled()
    monkeypatch.setattr(Path, "rename", original)
    with pytest.raises(profiles.ProfileError, match="Snapshot differs"):
        adopt(config.DB_PATH, "Other", "d" * 32)
    empty = config.DATA_DIR / "legacy-adoption/learner/exports"
    empty.rmdir()
    with pytest.raises(profiles.ProfileError, match="exports"):
        adopt(config.DB_PATH, "Twin", "c" * 32)
    with pytest.raises(profiles.ProfileError, match="exports"):
        restore_legacy(config.DATA_DIR / "recovered")
    assert not (config.DATA_DIR / "recovered").exists()
    assert not profiles.list_profiles()
    empty.mkdir()

    def no_space_for_third_copy(*args, **kwargs):
        raise OSError("out of space")

    monkeypatch.setattr("shutil.copytree", no_space_for_third_copy)
    result = adopt(config.DB_PATH, "Twin", "c" * 32)
    assert profiles.resolve_profile("c" * 32) == result
    with (
        db_context(config.DB_PATH) as original_db,
        db_context(config.DATA_DIR / "legacy-adoption/learner/satprep.db") as backup,
    ):
        assert list(original_db.iterdump()) == baseline == list(backup.iterdump())


def test_missing_or_blank_source_cannot_be_adopted(tmp_path, monkeypatch):
    source = tmp_path / "satprep.db"
    monkeypatch.setattr(config, "DB_PATH", source)
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(config, "IMAGES_DIR", tmp_path / "images")
    monkeypatch.setattr(config, "IMPORT_DIR", tmp_path / "imports")
    with pytest.raises(profiles.ProfileError):
        adopt(source, "Twin", "a" * 32)
    assert not source.exists()
    with db_context(source), pytest.raises(profiles.ProfileError, match="attempts"):
        adopt(source, "Twin", "a" * 32)
    assert not (tmp_path / "profiles").exists()


@pytest.mark.parametrize("operation", ["lstat", "iterdir"])
def test_unreadable_directory_aborts_before_publication(legacy, monkeypatch, operation):
    private = config.IMPORT_DIR / "private"
    private.mkdir()
    (private / "history.json").write_text("{}")
    original = getattr(Path, operation)
    blocked = config.IMPORT_DIR if operation == "lstat" else private

    def denied(path):
        if path == blocked:
            raise PermissionError(path)
        return original(path)

    monkeypatch.setattr(Path, operation, denied)
    with pytest.raises(PermissionError):
        adopt(config.DB_PATH, "Example", "a" * 32)
    assert not (config.DATA_DIR / "legacy-adoption").exists()
    assert not profiles.list_profiles()


@pytest.mark.parametrize("operation", ["iterdir", "lstat"])
def test_unreadable_registry_blocks_duplicate_adoption_without_snapshot(
    legacy, monkeypatch, operation
):
    existing = adopt(config.DB_PATH, "Example", "a" * 32)
    (config.DATA_DIR / "legacy-adoption").rename(config.DATA_DIR / "offline")
    original = getattr(Path, operation)
    blocked = existing.root.parent if operation == "iterdir" else existing.root / "adopted"

    def denied(path):
        if path == blocked:
            raise PermissionError(path)
        return original(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, operation, denied)
        with pytest.raises(PermissionError):
            adopt(config.DB_PATH, "Other", "b" * 32)
    assert profiles.list_profiles() == [existing]
    assert not (config.DATA_DIR / "legacy-adoption").exists()


def test_adopted_workspace_can_be_backed_up_and_restored_independently(legacy, tmp_path):
    source, drill = legacy
    baseline = list(source.iterdump())
    owner = adopt(config.DB_PATH, "Twin")
    adopt(config.DB_PATH, "Twin", owner.profile_id)
    snapshot = config.DATA_DIR / "legacy-adoption"
    original = {p: p.read_bytes() for p in snapshot.rglob("*") if p.is_file()}
    saved = backup(owner.profile_id)
    owner.rename("Changed")
    (owner.root / "images/fixture.png").unlink()
    restore(owner.profile_id, saved)
    assert owner.nickname == "Twin"
    assert (owner.root / "adopted").read_text() == owner.profile_id
    assert (owner.root / "images/fixture.png").read_bytes() == b"figure"
    assert (owner.root / "reports/fixture.html").read_text() == "synthetic"
    with db_context(owner.db_path) as live:
        sessions.submit_answer(
            live, drill["plan"]["session_id"], drill["questions"][1]["id"], "A", 3, 8000
        )
        assert live.execute("SELECT count(*) FROM attempts").fetchone()[0] == 3
    assert {p: p.read_bytes() for p in snapshot.rglob("*") if p.is_file()} == original
    restore_legacy(tmp_path / "rollback")
    with db_context(tmp_path / "rollback/data/satprep.db") as recovered:
        assert list(recovered.iterdump()) == baseline == list(source.iterdump())
