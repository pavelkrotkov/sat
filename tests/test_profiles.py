import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import add_question

from satprep import cli, config, profiles
from satprep.db import db_context


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "legacy.db")
    return tmp_path


def test_same_nickname_rename_preserves_private_files_and_practice(registry, monkeypatch, capsys):
    ids = []
    for marker in ("first", "second"):
        cli.main(["profile", "create", "Twin"])
        profile_id = capsys.readouterr().out.strip()
        ids.append(profile_id)
        workspace = profiles.resolve_profile(profile_id)
        (workspace.root / "reports" / "same.txt").write_text(marker)
        with db_context(workspace.db_path) as conn:
            add_question(conn, pool="fresh_training", skill="Inferences", tags=["scope_shift"])
    first, second = ids
    assert first != second
    cli.main(["profile", "rename", first, "New name"])
    monkeypatch.setattr("builtins.input", lambda _: "B 3")
    cli.main(["profile", "drill", first, "--count", "1"])
    capsys.readouterr()
    cli.main(["profile", "stats", first])
    assert '"attempts_total": 1' in capsys.readouterr().out

    listing = subprocess.check_output(
        [
            sys.executable,
            "-c",
            """
import sys
from pathlib import Path
from satprep import cli, config, profiles
from satprep.db import db_context

config.DATA_DIR = Path(sys.argv[1])
config.DB_PATH = config.DATA_DIR / "legacy.db"
cli.main(["profile", "list"])
for profile_id in sys.argv[2:]:
    workspace = profiles.resolve_profile(profile_id)
    marker = (workspace.root / "reports" / "same.txt").read_text()
    with db_context(workspace.db_path) as conn:
        count = conn.execute("SELECT count(*) FROM attempts").fetchone()[0]
    print(profile_id, marker, count)
""",
            str(registry),
            first,
            second,
        ],
        text=True,
    )
    assert set(listing.splitlines()) == {
        f"{first} New name",
        f"{second} Twin",
        f"{first} first 1",
        f"{second} second 0",
    }

    for profile_id, active in [(first, True), (second, False)]:
        workspace = profiles.resolve_profile(profile_id)
        with db_context(workspace.db_path) as conn:
            for table in ("sessions", "weakness_cache"):
                assert bool(conn.execute(f"SELECT 1 FROM {table}").fetchone()) == active
            assert bool(conn.execute("SELECT due_at FROM question_state").fetchone()[0]) == active
    assert not (registry / "legacy.db").exists()
    cli.main(["stats"])
    assert '"attempts_total": 0' in capsys.readouterr().out
    assert (registry / "legacy.db").is_file()


def forbid_sqlite(monkeypatch):
    def unexpected_open(*args, **kwargs):
        pytest.fail("opened SQLite before validating the target")

    monkeypatch.setattr(sqlite3, "connect", unexpected_open)


def test_invalid_targets_and_unsupported_operations_never_open_sqlite(registry, monkeypatch):
    first = profiles.create_profile("Twin")
    second = profiles.create_profile("Twin")
    forbid_sqlite(monkeypatch)
    for args in [
        ["create", "   "],
        ["stats"],
        ["stats", "Twin"],
        ["drill", first.profile_id, second.profile_id],
        ["drill", "0" * 32],
        ["stats", "../legacy"],
        ["ingest"],
        ["serve", first.profile_id],
    ]:
        with pytest.raises(SystemExit) as exc:
            cli.main(["profile", *args])
        assert exc.value.code == 2
    first.db_path.unlink()
    with pytest.raises(SystemExit):
        cli.main(["profile", "stats", first.profile_id])
    assert not first.db_path.exists()


@pytest.mark.parametrize("entry", [".", "nickname", "satprep.db"])
def test_linked_workspace_entries_cannot_alias_a_learner(registry, monkeypatch, entry):
    owner = profiles.create_profile("Owner")
    alias = profiles.create_profile("Other")
    path = alias.root / entry
    path.rename(path.with_name("original"))
    path.symlink_to(owner.root / entry)
    forbid_sqlite(monkeypatch)

    assert profiles.list_profiles() == [owner]
    with pytest.raises(SystemExit):
        cli.main(["profile", "stats", alias.profile_id])
    with pytest.raises(SystemExit):
        cli.main(["profile", "rename", alias.profile_id, "Changed"])
    assert owner.nickname == "Owner"


def test_failed_nickname_publication_preserves_original(registry, monkeypatch):
    workspace = profiles.create_profile("Original")
    before = set(workspace.root.iterdir())

    def fail_replace(self, target):
        raise OSError("replacement failed")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(OSError, match="replacement failed"):
        workspace.rename("Changed")
    assert profiles.resolve_profile(workspace.profile_id).nickname == "Original"
    assert set(workspace.root.iterdir()) == before


def test_failed_profile_creation_removes_only_staged_files(registry, monkeypatch):
    existing = profiles.create_profile("Existing")
    marker = existing.root / "reports" / "saved.txt"
    marker.write_text("preserved")

    def failed_publish(self, target):
        raise OSError("publication failed")

    monkeypatch.setattr(Path, "rename", failed_publish)
    with pytest.raises(OSError, match="publication failed"):
        profiles.create_profile("Incomplete")
    assert list((registry / "profiles").iterdir()) == [existing.root]
    assert marker.read_text() == "preserved"
    assert profiles.resolve_profile(existing.profile_id).nickname == "Existing"
