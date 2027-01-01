"""Operate on one registered learner's private corpus."""

import argparse
import hashlib
import json
import re
import sqlite3
from contextlib import ExitStack
from pathlib import Path

from . import config
from .corpus.archive import export_corpus, restore_corpus
from .corpus.ingest import ingest_bluebook
from .corpus.repair import repair_bluebook
from .corpus.tagger import run_full_tagging
from .profiles import Workspace, maintenance_connection, maintenance_target
from .provision import install_images
from .training.weakness import compute_weakness


def _validate_source(root: Path, profile_id: str) -> None:
    for path in (
        root,
        root / "outputs",
        root / "artifacts",
        root / "artifacts/html",
        root / "artifacts/images",
    ):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ValueError("Expected private Bluebook directories.")
    for path in (root / "profile_id", root / "outputs/wrong_questions.json"):
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError("Expected private Bluebook files.")
    marker = root / "profile_id"
    if not root.exists() or not any(root.iterdir()):
        return
    if not marker.is_file() or marker.read_text().strip() != profile_id:
        raise ValueError("Missing or mismatched Bluebook source owner.")


def _batch(root: Path, token: str) -> Path:
    if not re.fullmatch("[a-f0-9]{32}", token):
        raise ValueError("Invalid transfer ID.")
    return root / f"batch-{token}"


def _inbox(workspace: Workspace, *, transfer: bool = False) -> Path:
    root = workspace.root / "imports" / "bluebook"
    _validate_source(root, workspace.profile_id)
    current = root / "current"
    if current.is_symlink():
        raise ValueError("Linked Bluebook transfer marker.")
    if (transfer or current.exists()) and (root / "outputs/wrong_questions.json").exists():
        raise ValueError("Choose either local or synced Bluebook inputs for this learner.")
    if not current.exists():
        return root
    active = _batch(root, current.read_text())
    _validate_source(active, workspace.profile_id)
    return active


def _transfer(workspace: Workspace, action: str, token: str) -> None:
    _inbox(workspace, transfer=True)
    root = workspace.root / "imports" / "bluebook"
    batch = _batch(root, token)
    if action == "prepare":
        root.mkdir(exist_ok=True)
        if not any(root.iterdir()):
            (root / "profile_id").write_text(workspace.profile_id)
        batch.mkdir()
        (batch / "profile_id").write_text(workspace.profile_id)
        return
    _validate_source(batch, workspace.profile_id)
    _source(batch)
    pointer = batch / ".publish"
    with pointer.open("x") as stream:
        stream.write(token)
    pointer.replace(root / "current")


def _figure(folder: Path, path: str, assets: dict) -> str:
    if not isinstance(path, str):
        raise ValueError("Invalid Bluebook image path.")
    source = folder / Path(path).name
    if source.is_symlink() or not source.is_file() or source.stat().st_nlink != 1:
        raise ValueError("Missing or linked Bluebook image.")
    data = source.read_bytes()
    name = f"bluebook-{hashlib.sha256(data).hexdigest()}{source.suffix}"
    assets[name] = data
    return name


def _source(root: Path) -> tuple[list, dict]:
    records = json.loads((root / "outputs/wrong_questions.json").read_text())
    if isinstance(records, dict):
        records = list(records.values())
    if (
        not isinstance(records, list)
        or not records
        or not all(isinstance(r, dict) for r in records)
    ):
        raise ValueError("Expected Bluebook records.")
    seen = set()
    assets = {}
    for record in records:
        if record.get("subject_bucket") != config.SUBJECT:
            continue
        uid = record.get("uid")
        if not isinstance(uid, str) or not uid or uid in seen:
            raise ValueError("Missing or duplicate Bluebook UID.")
        seen.add(uid)
        record["images"] = [
            _figure(root / "artifacts/images", path, assets) for path in record.get("images") or []
        ]
        # The scraper supplies image paths, never trusted HTML for the renderer.
        record.pop("visuals", None)
    return records, assets


def _update(workspace: Workspace, archive: Path, action: str) -> None:
    root = _inbox(workspace)
    records, assets = _source(root)
    operation = ingest_bluebook if action == "ingest" else repair_bluebook
    with ExitStack() as rollback, maintenance_connection(workspace) as conn:
        stats = operation(conn, records=records, snapshots=root / "artifacts/html")
        run_full_tagging(conn)
        install_images(workspace.root / "images", assets, rollback)
        conn.commit()
        rollback.pop_all()
        export_corpus(conn, archive, profile_id=workspace.profile_id)
    print({key: value for key, value in stats.items() if isinstance(value, int)})


def run(action: str, profile_id: str, filename: str | None = None) -> None:
    workspace = maintenance_target(profile_id)
    if action in ("check", "check-transfer"):
        workspace.archive()
        inbox = _inbox(workspace, transfer=action == "check-transfer")
        print(f"Target {workspace.nickname} ({profile_id}) → {inbox}")
        return
    if action in ("prepare", "publish"):
        _transfer(workspace, action, filename or "")
        return
    archive = workspace.archive(filename)
    if action in ("ingest", "repair"):
        _update(workspace, archive, action)
        return
    with maintenance_connection(workspace) as conn:
        if action == "analyze":
            compute_weakness(conn)
            print("Analysis complete.")
        elif action == "export":
            print(export_corpus(conn, archive, profile_id=profile_id))
        elif action == "restore":
            print(restore_corpus(conn, archive, profile_id=profile_id))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in (
        "check",
        "check-transfer",
        "prepare",
        "publish",
        "ingest",
        "repair",
        "analyze",
        "export",
        "restore",
    ):
        command = sub.add_parser(action)
        command.add_argument("profile_id")
        if action in ("prepare", "publish"):
            command.add_argument("filename", metavar="transfer_id")
        if action in ("export", "restore"):
            command.add_argument("filename", nargs="?")
    args = parser.parse_args()
    try:
        run(args.action, args.profile_id, getattr(args, "filename", None))
    except (ValueError, OSError, sqlite3.Error, RuntimeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
