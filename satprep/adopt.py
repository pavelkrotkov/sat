"""Offline, one-time adoption of this installation's single learner."""

import argparse
import hashlib
import json
import re
import shutil
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from . import config
from .db import SCHEMA_VERSION
from .profiles import ProfileError, Workspace


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _inventory(roots: dict[str, Path]) -> dict[str, str]:
    files = {}
    for folder, root in roots.items():
        try:
            mode = root.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(mode):
            raise ProfileError(f"Expected private directory: {root}")
        pending = list(root.iterdir())
        while pending:
            path = pending.pop()
            if path.is_symlink():
                raise ProfileError(f"Unsupported private file: {path}")
            if path.is_dir():
                pending.extend(path.iterdir())
            elif path.is_file():
                files[str(Path(folder) / path.relative_to(root))] = _digest(path)
            else:
                raise ProfileError(f"Unsupported private file: {path}")
    return files


def _workspace_inventory(root: Path) -> dict[str, str]:
    for name in ("reports", "images", "imports", "exports"):
        if not (root / name).is_dir():
            raise ProfileError(f"Missing private directory: {name}")
    return _inventory({"": root})


def _check_assets(conn: sqlite3.Connection, files: dict[str, str]) -> None:
    for (name,) in conn.execute("SELECT report_name FROM report_runs WHERE status='completed'"):
        if f"reports/{name}" not in files or Path(name).name != name:
            raise ProfileError("Missing registered report.")
    for images, visuals in conn.execute("SELECT images_json, visuals_json FROM questions"):
        refs = json.loads(visuals or "[]")
        names = (
            [v["file"] for v in refs if v["kind"] == "image"]
            if refs
            else json.loads(images or "[]")
        )
        if any(f"images/{Path(name).name}" not in files for name in names):
            raise ProfileError("Missing question figure.")


def _backup(source: Path, destination: Path, files: dict[str, str]) -> int:
    with (
        closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as reader,
        closing(sqlite3.connect(destination)) as copy,
    ):
        reader.backup(copy)
        if copy.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise ProfileError("Use the current single-user schema before adoption.")
        if (
            copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
            or copy.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ProfileError("Invalid SQLite snapshot.")
        attempts = copy.execute("SELECT count(*) FROM attempts").fetchone()[0]
        if not attempts:
            raise ProfileError("Expected an established learner with attempts.")
        _check_assets(copy, files)
        return attempts


def _stage(source: Path, stage: Workspace, nickname: str, profile_id: str) -> dict[str, str]:
    roots = {
        "reports": source.parent / "reports",
        "images": config.IMAGES_DIR,
        "imports": config.IMPORT_DIR,
        "exports": config.REPO_ROOT / "exports",
    }
    files = _inventory(roots)
    attempts = _backup(source, stage.db_path, files)
    for folder in roots:
        (stage.root / folder).mkdir()
    for name in files:
        folder, relative = name.split("/", 1)
        destination = stage.root / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(roots[folder] / relative, destination)
    if _inventory(roots) != files:
        raise ProfileError("Source files changed during adoption.")
    stage.rename(nickname)
    (stage.root / "adopted").write_text(profile_id)
    for name in ("satprep.db", "nickname", "adopted"):
        files[name] = _digest(stage.root / name)
    if _workspace_inventory(stage.root) != files:
        raise ProfileError("Snapshot verification failed.")
    print(f"{attempts} attempts, {len(files)} files including database and profile metadata")
    return files


def _already_adopted(registry: Path) -> bool:
    try:
        entries = list(registry.iterdir())
    except FileNotFoundError:
        return False
    for entry in entries:
        try:
            (entry / "adopted").lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        return True
    return False


def adopt(source: Path, nickname: str, apply: str | None = None) -> Workspace:
    if source != config.DB_PATH or source.is_symlink() or not source.is_file():
        raise ProfileError(f"Confirm this installation's serving database: {config.DB_PATH}")
    profile_id = uuid4().hex if apply is None else apply
    if not re.fullmatch("[0-9a-f]{32}", profile_id):
        raise ProfileError("Use the full target ID from a dry run.")
    snapshot = source.parent / "legacy-adoption"
    registry = source.parent / "profiles"
    target = Workspace(registry / profile_id)
    print(f"Source {source}\nSnapshot {snapshot}\nTarget {target.root}")
    if target.root.exists() or _already_adopted(registry):
        raise ProfileError("Adoption or target already exists. Inspect before continuing.")

    # backup() needs a separate reader while the reservation excludes competing writers.
    with (
        closing(sqlite3.connect(source.as_uri() + "?mode=rw", uri=True, timeout=0)) as lock,
        TemporaryDirectory(dir=source.parent) as temp,
    ):
        lock.execute("BEGIN IMMEDIATE")
        pending = Path(temp) / "snapshot"
        stage = Workspace(pending / "learner")
        pending.mkdir(mode=0o700)
        stage.root.mkdir(mode=0o700)
        files = _stage(source, stage, nickname, profile_id)
        if apply is None:
            print(f"Dry run only. To publish, repeat with --apply {profile_id}")
            return target
        registry.mkdir(exist_ok=True)
        if snapshot.exists():
            if (
                json.loads((snapshot / "inventory.json").read_text()) != files
                or _workspace_inventory(snapshot / "learner") != files
            ):
                raise ProfileError("Snapshot differs. Inspect the failed adoption before retrying.")
            candidate = stage.root
        else:
            (pending / "inventory.json").write_text(json.dumps(files, sort_keys=True))
            pending.rename(snapshot)
            candidate = Path(temp) / "profile"
            shutil.copytree(snapshot / "learner", candidate)
            if _workspace_inventory(candidate) != files:
                raise ProfileError("Profile verification failed.")
        candidate.rename(target.root)
    return target


def restore_legacy(destination: Path) -> None:
    """Recover the pre-adoption layout into a new directory, never over live WAL files."""
    snapshot = config.DATA_DIR / "legacy-adoption"
    learner = snapshot / "learner"
    if _workspace_inventory(learner) != json.loads((snapshot / "inventory.json").read_text()):
        raise ProfileError("Snapshot verification failed.")
    destination.mkdir(mode=0o700)
    data = destination / "data"
    data.mkdir()
    shutil.copyfile(learner / "satprep.db", data / "satprep.db")
    shutil.copytree(learner / "reports", data / "reports")
    shutil.copytree(learner / "images", destination / "artifacts/images")
    for folder in ("imports", "exports"):
        shutil.copytree(learner / folder, destination / folder)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--nickname", required=True)
    parser.add_argument("--apply", metavar="NEW_PROFILE_ID")
    args = parser.parse_args()
    try:
        adopt(args.source, args.nickname, args.apply)
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
