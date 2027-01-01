import sqlite3
import subprocess
import sys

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
    listing = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "import sys; from pathlib import Path; from satprep import cli, config; "
            "config.DATA_DIR = Path(sys.argv[1]); cli.main(['profile', 'list'])",
            str(registry),
        ],
        text=True,
    )
    assert set(listing.splitlines()) == {f"{first} New name", f"{second} Twin"}

    monkeypatch.setattr("builtins.input", lambda _: "B 3")
    cli.main(["profile", "drill", first, "--count", "1"])
    capsys.readouterr()
    cli.main(["profile", "stats", first])
    assert '"attempts_total": 1' in capsys.readouterr().out

    for profile_id, marker, active in [(first, "first", True), (second, "second", False)]:
        workspace = profiles.resolve_profile(profile_id)
        assert (workspace.root / "reports" / "same.txt").read_text() == marker
        with db_context(workspace.db_path) as conn:
            for table in ("sessions", "attempts", "weakness_cache"):
                assert bool(conn.execute(f"SELECT 1 FROM {table}").fetchone()) == active
            assert bool(conn.execute("SELECT due_at FROM question_state").fetchone()[0]) == active
    assert not (registry / "legacy.db").exists()
    cli.main(["stats"])
    assert '"attempts_total": 0' in capsys.readouterr().out
    assert (registry / "legacy.db").is_file()


def test_invalid_targets_and_unsupported_operations_never_open_sqlite(registry, monkeypatch):
    first = profiles.create_profile("Twin")
    second = profiles.create_profile("Twin")

    def unexpected_open(*args, **kwargs):
        pytest.fail("opened SQLite before validating the target")

    monkeypatch.setattr(sqlite3, "connect", unexpected_open)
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
