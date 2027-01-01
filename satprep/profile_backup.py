"""Online SQLite snapshots and offline recovery of individual profile workspaces."""

import argparse
import hashlib
import json
import re
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from . import config
from .db import SCHEMA_VERSION
from .profiles import (
    PRIVATE_DIRS,
    ProfileError,
    Workspace,
    bind_owner,
    check_assets,
    resolve_profile,
)

_FAMILY_GENERATION = re.compile(r"[0-9]{12}-[a-f0-9]{64}")
_GENERATION = re.compile(r"[0-9]{12}-[0-9]+")
_SQLITE_FILES = {"satprep.db", "satprep.db-wal", "satprep.db-shm", "satprep.db-journal"}


def _store(profile_id: str) -> Path:
    if not re.fullmatch("[0-9a-f]{32}", profile_id):
        raise ProfileError("Expected a full profile ID.")
    store = config.DATA_DIR / "profile-backups" / profile_id
    if (
        (config.DATA_DIR / "profiles").is_symlink()
        or store.parent.is_symlink()
        or store.is_symlink()
    ):
        raise ProfileError("Linked backup directory.")
    return store


def _inventory(root: Path, *, live=False) -> dict[str, str]:
    entries = {}
    pending = [root]
    while pending:
        folder = pending.pop()
        for path in folder.iterdir():
            name = path.relative_to(root).as_posix()
            if live and (name in _SQLITE_FILES or name.startswith(".nickname-")):
                continue
            if path.is_symlink():
                raise ProfileError("Linked workspace entry.")
            if path.is_dir():
                entries[name] = "directory"
                pending.append(path)
                continue
            if not path.is_file() or path.stat().st_nlink != 1:
                raise ProfileError("Expected a private regular file.")
            with path.open("rb") as stream:
                entries[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    return entries


def _verify(root: Path, profile_id: str, entries: dict[str, str]) -> int:
    workspace = Workspace(root)
    uri = workspace.db_path.absolute().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        return _check_workspace(conn, workspace, profile_id, entries)


def _check_workspace(
    conn: sqlite3.Connection, workspace: Workspace, profile_id: str, entries: dict[str, str]
) -> int:
    if any(entries.get(folder) != "directory" for folder in PRIVATE_DIRS):
        raise ProfileError("Missing private directory.")
    marker = workspace.root / "adopted"
    if marker.exists() and marker.read_text() != profile_id:
        raise ProfileError("Mismatched adoption marker.")
    nickname = workspace.nickname
    if not nickname.strip() or not nickname.isprintable():
        raise ProfileError("Invalid nickname.")
    if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ProfileError("Database integrity check failed.")
    if conn.execute("PRAGMA foreign_key_check").fetchone():
        raise ProfileError("Broken database reference.")
    if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        raise ProfileError("Unexpected schema version.")
    if not conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='trigger' AND name='remember_history' AND tbl_name='attempts'"
    ).fetchone():
        raise ProfileError("Missing attempt history trigger.")
    owners = conn.execute("SELECT profile_id, has_history FROM profile_owner").fetchall()
    count = conn.execute("SELECT count(*) FROM attempts").fetchone()[0]
    if owners != [(profile_id, int(count > 0))]:
        raise ProfileError("Profile owner or attempt history mismatch.")
    check_assets(conn, entries)
    return count


def enroll(profile_id: str, database: Path, attempts: int) -> None:
    store = _store(profile_id)
    workspace = resolve_profile(profile_id)
    if database.absolute() != workspace.db_path.absolute():
        raise ProfileError("Expected the verified database path for this profile.")
    if store.exists() and any(_GENERATION.fullmatch(path.name) for path in store.iterdir()):
        raise ProfileError("Profile already has backups. Restore a verified generation.")
    entries = _inventory(workspace.root, live=True)
    uri = database.absolute().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name IN ('profile_owner', 'remember_history')"
        ).fetchone():
            raise ProfileError("Ownership metadata already exists. Refusing to rebind.")
        bind_owner(conn, profile_id)
        if _check_workspace(conn, workspace, profile_id, entries) != attempts:
            raise ProfileError("Unexpected attempt count. Verify the learner's history.")


def _snapshot(workspace: Workspace, root: Path) -> dict[str, str]:
    entries = _inventory(workspace.root, live=True)
    uri = workspace.db_path.absolute().as_uri() + "?mode=ro"
    with (
        closing(sqlite3.connect(uri, uri=True)) as source,
        closing(sqlite3.connect(Workspace(root).db_path)) as target,
    ):
        source.backup(target)
        target.execute("PRAGMA journal_mode=DELETE")
    for name, value in entries.items():
        if value == "directory":
            (root / name).mkdir()
        else:
            shutil.copyfile(workspace.root / name, root / name)
    manifest = _inventory(root)
    copied = {name: value for name, value in manifest.items() if name != "satprep.db"}
    if entries != copied or entries != _inventory(workspace.root, live=True):
        raise ProfileError("Personal files changed during backup.")
    return manifest


def backup(profile_id: str, keep: int = 30) -> Path:
    if keep < 1:
        raise ProfileError("Keep at least one generation.")
    store = _store(profile_id)
    workspace = resolve_profile(profile_id)
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    previous = sorted(path for path in store.iterdir() if _GENERATION.fullmatch(path.name))
    sequence = int(previous[-1].name.split("-")[0]) + 1 if previous else 1
    with TemporaryDirectory(dir=store) as directory:
        staging = Path(directory)
        root = staging / profile_id
        root.mkdir(mode=0o700)
        manifest = _snapshot(workspace, root)
        count = _verify(root, profile_id, manifest)
        if not count and any(not path.name.endswith("-0") for path in previous):
            raise ProfileError("Refusing to rotate established history.")
        index = staging / "manifest.json"
        index.write_text(json.dumps(manifest))
        if json.loads(index.read_text()) != _inventory(root):
            raise ProfileError("Backup verification failed.")
        published = staging.rename(store / f"{sequence:012d}-{count}")
    for expired in previous[: max(0, len(previous) + 1 - keep)]:
        shutil.rmtree(expired)
    return published


def _publish(root: Path, destination: Path) -> None:
    previous = destination.with_name(f".before-{destination.name}-{uuid4().hex}")
    if destination.is_symlink():
        raise ProfileError("Linked restore target.")
    if destination.exists():
        destination.rename(previous)
    try:
        root.rename(destination)
        (config.DATA_DIR / "access" / destination.name).unlink(missing_ok=True)
    except OSError:
        if not root.exists():
            destination.rename(root)
        if previous.exists():
            previous.rename(destination)
        raise


def _stage(profile_id: str, generation: Path, directory: Path) -> Path:
    store = _store(profile_id)
    if (
        not _GENERATION.fullmatch(generation.name)
        or generation.absolute().parent != store.absolute()
    ):
        raise ProfileError("Expected a generation for the requested profile.")
    source = generation / profile_id
    manifest = generation / "manifest.json"
    if generation.is_symlink() or source.is_symlink() or manifest.is_symlink():
        raise ProfileError("Linked backup entry.")
    expected = json.loads(manifest.read_text())
    if _inventory(source) != expected:
        raise ProfileError("Backup checksum mismatch.")
    root = shutil.copytree(source, directory / profile_id)
    count = int(generation.name.split("-")[1])
    if _inventory(root) != expected or _verify(root, profile_id, expected) != count:
        raise ProfileError("Restored files failed verification.")
    return root


def _family_store() -> Path:
    store = config.DATA_DIR / "profile-backups" / "family"
    if store.parent.is_symlink() or store.is_symlink():
        raise ProfileError("Linked household store.")
    return store


def _check_accounts(db, owners: set[str]) -> None:
    accounts = {row[0] for row in db.execute("SELECT owner FROM accounts")}
    if "parent" not in accounts or accounts - {"parent"} - owners:
        raise ProfileError("Check household credentials and learner selection.")
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ProfileError("Household database integrity check failed.")


def _family_digest(folder: Path) -> str:
    entries = _inventory(folder)
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()


def backup_family(owners: set[str], keep: int = 30) -> Path:
    family = config.DATA_DIR / "family.db"
    if family.is_symlink() or family.stat().st_nlink != 1 or keep < 1:
        raise ProfileError("Expected private household credentials and positive retention.")
    store = _family_store()
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    previous = sorted(path for path in store.iterdir() if _FAMILY_GENERATION.fullmatch(path.name))
    sequence = int(previous[-1].name.split("-")[0]) + 1 if previous else 1
    with TemporaryDirectory(dir=store) as directory:
        staged = Path(directory)
        uri = family.absolute().as_uri() + "?mode=ro"
        with (
            closing(sqlite3.connect(uri, uri=True)) as source,
            closing(sqlite3.connect(staged / "family.db")) as db,
        ):
            source.backup(db)
            db.execute("PRAGMA journal_mode=DELETE")
            _check_accounts(db, owners)
            db.execute("DELETE FROM logins")
            db.commit()
            db.execute("VACUUM")
        (staged / "owners.json").write_text(json.dumps(sorted(owners)))
        published = staged.rename(store / f"{sequence:012d}-{_family_digest(staged)}")
    for expired in previous[: max(0, len(previous) + 1 - keep)]:
        shutil.rmtree(expired)
    return published


def _verify_family(generation: Path) -> set[str]:
    if (
        generation.absolute().parent != _family_store().absolute()
        or not _FAMILY_GENERATION.fullmatch(generation.name)
        or generation.is_symlink()
        or _family_digest(generation) != generation.name.split("-")[1]
    ):
        raise ProfileError("Invalid household backup.")
    return set(json.loads((generation / "owners.json").read_text()))


def _transfer_source(profile_id: str, name: str) -> Path:
    if profile_id == "family":
        generation = _family_store() / name
        _verify_family(generation)
        return generation
    generation = _store(profile_id) / name
    source, manifest = generation / profile_id, generation / "manifest.json"
    if (
        not _GENERATION.fullmatch(name)
        or generation.is_symlink()
        or source.is_symlink()
        or manifest.is_symlink()
        or set(generation.iterdir()) != {source, manifest}
        or _inventory(source) != json.loads(manifest.read_text())
    ):
        raise ProfileError("Invalid generation.")
    return generation


def _replica_target(profile_id: str, replica: Path) -> Path:
    target = replica / profile_id
    if (
        not replica.is_absolute()
        or replica.resolve() != replica
        or replica.is_relative_to(config.DATA_DIR.resolve())
        or replica.parent == Path("/")
        or not replica.parent.is_mount()
        or replica.stat().st_mode & 0o077
        or target.is_symlink()
    ):
        raise ProfileError("Expected an independent private replica directory.")
    return target


def replicated(profile_id: str, name: str, replica: Path) -> bool:
    source = _transfer_source(profile_id, name)
    destination = _replica_target(profile_id, replica) / name
    return (
        destination.is_dir()
        and not destination.is_symlink()
        and _inventory(source) == _inventory(destination)
    )


def transfer(profile_id: str, name: str, replica: Path) -> None:
    generation = _transfer_source(profile_id, name)
    target = _replica_target(profile_id, replica)
    target.mkdir(mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=target) as directory:
        expected = _inventory(generation)
        staged = shutil.copytree(generation, Path(directory) / name)
        if _inventory(staged) != expected:
            raise ProfileError("Transfer verification failed.")
        destination = target / name
        if destination.exists():
            if destination.is_symlink() or _inventory(destination) != _inventory(staged):
                raise ProfileError("Conflicting replica generation.")
            return
        staged.rename(destination)


def restore(profile_id: str, generation: Path) -> None:
    registry = config.DATA_DIR / "profiles"
    with TemporaryDirectory(dir=config.DATA_DIR) as directory:
        root = _stage(profile_id, generation, Path(directory))
        registry.mkdir(mode=0o700, exist_ok=True)
        _publish(root, registry / profile_id)


def restore_registry(generations: list[Path], credentials: Path) -> None:
    """Recover offline, publishing the whole verified set into an absent registry."""
    registry = config.DATA_DIR / "profiles"
    if registry.exists() or registry.is_symlink():
        raise ProfileError("Recover only into an absent registry.")
    owners = {path.parent.name for path in generations}
    family = config.DATA_DIR / "family.db"
    if any(config.DATA_DIR.glob("family.db*")) or (config.DATA_DIR / "access").exists():
        raise ProfileError("Recover into a clean household directory.")
    if not owners or owners != _verify_family(credentials) or len(owners) != len(generations):
        raise ProfileError("Select one generation per learner.")
    with TemporaryDirectory(dir=config.DATA_DIR) as directory:
        staged = Path(directory)
        for generation in generations:
            _stage(generation.parent.name, generation, staged)
        database = staged / "family.db"
        shutil.copyfile(credentials / "family.db", database)
        database.chmod(0o600)
        with closing(sqlite3.connect(database)) as db, db:
            _check_accounts(db, owners)
            db.execute("DELETE FROM logins")
        database.rename(family)
        try:
            staged.rename(registry)
        except OSError:
            family.rename(database)
            raise


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, dest="command")
    bind = commands.add_parser("enroll", help="Offline only. Independently verify ownership first.")
    bind.add_argument("profile_id")
    bind.add_argument("--database", type=Path, required=True)
    bind.add_argument("--expected-attempts", type=int, required=True)
    save = commands.add_parser("backup")
    save.add_argument("profile_id")
    save.add_argument("--keep", type=int, default=30)
    recover = commands.add_parser("restore", help="Stop all profile services before restoring.")
    recover.add_argument("profile_id")
    recover.add_argument("generation", type=Path)
    rebuild = commands.add_parser(
        "restore-registry", help="Offline only. Recover into a clean installation."
    )
    rebuild.add_argument("credentials", type=Path)
    rebuild.add_argument("generations", type=Path, nargs="+")
    args = parser.parse_args(argv)
    try:
        if args.command == "enroll":
            enroll(args.profile_id, args.database, args.expected_attempts)
        elif args.command == "backup":
            print(backup(args.profile_id, args.keep))
        elif args.command == "restore-registry":
            restore_registry(args.generations, args.credentials)
        else:
            restore(args.profile_id, args.generation)
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
