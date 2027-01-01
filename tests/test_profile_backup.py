import hashlib
import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from conftest import add_attempt, add_question

from satprep import config
from satprep.db import db_context
from satprep.profile_backup import backup, enroll, main, restore
from satprep.profiles import (
    ProfileError,
    bind_owner,
    create_profile,
    list_profiles,
    resolve_profile,
)
from satprep.training.progress import session_progress
from satprep.training.sessions import create_session, submit_answer


@pytest.fixture
def pair(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    (tmp_path / "access").mkdir()
    return create_profile("Twin"), create_profile("Twin")


def prepare(workspace, label):
    (config.DATA_DIR / "access" / workspace.profile_id).write_text(label)
    for folder in ("reports", "images", "imports", "exports"):
        (workspace.root / folder / "same").write_text(label)
    with db_context(workspace.db_path) as conn:
        for i in range(2):
            add_question(conn, stem=f"{label}{i}", pool="fresh_training", images=["same"])
        session = create_session(conn, "targeted_drill", count=2)
        sid = session["plan"]["session_id"]
        submit_answer(conn, sid, session["questions"][0]["id"], "A", 2, 100)
    return sid


def tree(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_live_snapshots_offline_recovery_and_session_resume(pair):
    first, other = pair
    sid = prepare(first, "first")
    prepare(other, "other")
    with db_context(first.db_path) as a, db_context(other.db_path) as b:
        for conn in (a, b):
            add_attempt(conn, 1, True)
        saved = backup(first.profile_id)
        second = backup(other.profile_id)
    untouched = tree(other.root), tree(second.parent)
    access = config.DATA_DIR / "access"
    first.rename("Changed")
    (first.root / "images" / "same").unlink()
    with pytest.raises(ProfileError):
        restore(other.profile_id, saved)
    restore(first.profile_id, saved)
    assert resolve_profile(first.profile_id).nickname == "Twin"
    assert not (access / first.profile_id).exists()
    assert (access / other.profile_id).read_text() == "other"
    assert untouched == (tree(other.root), tree(second.parent))
    for folder in ("reports", "images", "imports", "exports"):
        assert (first.root / folder / "same").read_text() == "first"
    with db_context(first.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM attempts").fetchone()[0] == 1
        progress = session_progress(conn, sid)
        assert progress.next_index == 1
        submit_answer(conn, sid, progress.ids[1], "B", 3, 300)
        assert session_progress(conn, sid).next_index is None
    with db_context(second / other.profile_id / "satprep.db") as conn:
        assert conn.execute("SELECT count(*) FROM attempts").fetchone()[0] == 1


def test_registry_rebuild_and_retention(pair):
    first, other = pair
    prepare(first, "first")
    first_copy = backup(first.profile_id, keep=1)
    expired = backup(other.profile_id, keep=1)
    second = backup(other.profile_id, keep=1)
    assert not expired.exists()
    shutil.rmtree(config.DATA_DIR / "profiles")
    for workspace, saved in [(first, first_copy), (other, second)]:
        restore(workspace.profile_id, saved)
    assert set(list_profiles()) == set(pair)
    for workspace, count in [(first, 1), (other, 0)]:
        with db_context(resolve_profile(workspace.profile_id).db_path) as conn:
            assert conn.execute("SELECT count(*) FROM attempts").fetchone()[0] == count


@pytest.mark.parametrize(
    "damage", ["empty", "rollback", "missing", "corrupt", "swap", "image", "link"]
)
def test_failed_verification_preserves_good_generation(pair, damage):
    first, other = pair
    pristine = first.db_path.read_bytes()
    prepare(first, "first")
    good = backup(first.profile_id, keep=1)
    before = tree(good.parent)
    if damage == "empty":
        with db_context(first.db_path) as conn:
            conn.execute("DELETE FROM attempts")
    elif damage == "rollback":
        first.db_path.write_bytes(pristine)
    elif damage == "missing":
        first.db_path.unlink()
    elif damage == "corrupt":
        first.db_path.write_bytes(b"broken")
    elif damage == "swap":
        shutil.copyfile(other.db_path, first.db_path)
    elif damage == "image":
        (first.root / "images" / "same").unlink()
    else:
        (first.root / "reports" / "linked").symlink_to(other.db_path)
    with pytest.raises((ProfileError, sqlite3.Error)):
        backup(first.profile_id, keep=1)
    assert tree(good.parent) == before


def test_corrupt_archive_never_changes_live_target(pair):
    first, _ = pair
    prepare(first, "first")
    saved = backup(first.profile_id)
    (saved / first.profile_id / "reports" / "same").write_text("damaged")
    before = tree(config.DATA_DIR)
    with pytest.raises(ProfileError, match="checksum"):
        restore(first.profile_id, saved)
    assert tree(config.DATA_DIR) == before


def test_owner_binding_preserves_existing_history(pair):
    first, other = pair
    with db_context(first.db_path) as conn:
        conn.execute("DROP TRIGGER remember_history")
        conn.execute("DROP TABLE profile_owner")
        add_attempt(conn, add_question(conn), True)
        bind_owner(conn, first.profile_id)
        bind_owner(conn, first.profile_id)
        with pytest.raises(ProfileError):
            bind_owner(conn, other.profile_id)
        conn.execute("DELETE FROM attempts")
    with pytest.raises(ProfileError, match="history"):
        backup(first.profile_id)


def test_failed_cutover_preserves_previous_workspace(pair, monkeypatch):
    first, _ = pair
    saved = backup(first.profile_id)
    first.rename("Updated")
    marker = config.DATA_DIR / "access" / first.profile_id
    marker.write_text("old")
    before = tree(config.DATA_DIR)
    rename = Path.rename

    def fail_publish(self, target):
        if target == first.root and self.name == first.profile_id:
            raise OSError("publication failed")
        return rename(self, target)

    monkeypatch.setattr(Path, "rename", fail_publish)
    with pytest.raises(OSError, match="publication failed"):
        restore(first.profile_id, saved)
    assert tree(config.DATA_DIR) == before


def test_personal_files_changed_during_copy_cannot_rotate_backup(pair, monkeypatch):
    first, _ = pair
    prepare(first, "first")
    saved = backup(first.profile_id)
    copyfile = shutil.copyfile

    def change_report(source, target):
        result = copyfile(source, target)
        if source == first.root / "reports" / "same":
            source.write_text("updated")
        return result

    monkeypatch.setattr(shutil, "copyfile", change_report)
    with pytest.raises(ProfileError, match="changed"):
        backup(first.profile_id, keep=1)
    assert (saved / first.profile_id / "reports" / "same").read_text() == "first"


def test_missing_history_trigger_blocks_rotation_and_restore(pair):
    first, _ = pair
    saved = backup(first.profile_id)
    before = tree(saved.parent)
    with db_context(first.db_path) as conn:
        conn.execute("DROP TRIGGER remember_history")
        add_attempt(conn, add_question(conn), True)
        conn.execute("DELETE FROM attempts")
    with pytest.raises(ProfileError, match="trigger"):
        backup(first.profile_id, keep=1)
    assert tree(saved.parent) == before

    # Simulate a self-consistent snapshot produced with an incomplete schema.
    db = saved / first.profile_id / "satprep.db"
    shutil.copyfile(first.db_path, db)
    manifest = saved / "manifest.json"
    entries = json.loads(manifest.read_text())
    entries["satprep.db"] = hashlib.sha256(db.read_bytes()).hexdigest()
    manifest.write_text(json.dumps(entries))
    first.rename("Updated")
    with pytest.raises(ProfileError, match="trigger"):
        restore(first.profile_id, saved)
    assert first.nickname == "Updated"


def test_failed_access_revocation_rolls_back_workspace(pair, monkeypatch):
    first, _ = pair
    prepare(first, "first")
    saved = backup(first.profile_id)
    first.rename("Updated")
    before = tree(config.DATA_DIR)
    unlink = Path.unlink

    def fail_revocation(self, **kwargs):
        if self == config.DATA_DIR / "access" / first.profile_id:
            raise PermissionError("revocation failed")
        return unlink(self, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_revocation)
    with pytest.raises(PermissionError, match="revocation failed"):
        restore(first.profile_id, saved)
    assert tree(config.DATA_DIR) == before


def test_relative_data_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "DATA_DIR", Path("relative"))
    first = create_profile("Original")
    saved = backup(first.profile_id)
    first.rename("Updated")
    restore(first.profile_id, saved)
    assert first.nickname == "Original"


def test_enroll_existing_workspace_then_recover(pair):
    first, other = pair
    sid = prepare(first, "first")
    with db_context(first.db_path) as conn:
        conn.execute("DROP TRIGGER remember_history")
        conn.execute("DROP TABLE profile_owner")
    with pytest.raises(ProfileError, match="trigger"):
        backup(first.profile_id)
    with pytest.raises(ProfileError, match="path"):
        enroll(first.profile_id, other.db_path, 1)
    with pytest.raises(ProfileError, match="count"):
        enroll(first.profile_id, first.db_path, 2)
    main(["enroll", first.profile_id, "--database", str(first.db_path), "--expected-attempts", "1"])
    saved = backup(first.profile_id)
    shutil.rmtree(first.root)
    restore(first.profile_id, saved)
    with db_context(first.db_path) as conn:
        assert session_progress(conn, sid).next_index == 1
        conn.execute("DELETE FROM attempts")
    with pytest.raises(ProfileError, match="history"):
        backup(first.profile_id)


@pytest.mark.parametrize("damage", ["wrong_owner", "lost_trigger", "lost_owner", "empty"])
def test_enrollment_cannot_repair_or_reassign_damaged_ownership(pair, damage):
    first, other = pair
    with db_context(first.db_path) as conn:
        if damage == "wrong_owner":
            conn.execute("UPDATE profile_owner SET profile_id=?", (other.profile_id,))
        elif damage == "lost_trigger":
            conn.execute("DROP TRIGGER remember_history")
        elif damage == "lost_owner":
            conn.execute("DROP TABLE profile_owner")
        else:
            add_attempt(conn, add_question(conn), True)
            conn.execute("DELETE FROM attempts")
    with pytest.raises(ProfileError, match="rebind"):
        enroll(first.profile_id, first.db_path, 0)
    with pytest.raises((ProfileError, sqlite3.Error)):
        backup(first.profile_id)
