"""Local registry under data/profiles. A nickname file marks each initialized workspace."""

import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from . import config
from .db import db_context

PRIVATE_DIRS = ("reports", "images", "imports", "exports")


class ProfileError(ValueError):
    pass


@dataclass(frozen=True)
class Workspace:
    root: Path

    @property
    def profile_id(self) -> str:
        return self.root.name

    @property
    def db_path(self) -> Path:
        return self.root / "satprep.db"

    @property
    def nickname(self) -> str:
        return (self.root / "nickname").read_text(encoding="utf-8")

    @contextmanager
    def stage_rename(self, nickname: str):
        previous = self.nickname
        self.rename(nickname)
        try:
            yield self
        except BaseException:
            self.rename(previous)
            raise

    def rename(self, nickname: str) -> None:
        name = _nickname(nickname)
        temporary = self.root / f".nickname-{uuid4().hex}"
        try:
            temporary.write_text(name, encoding="utf-8")
            temporary.replace(self.root / "nickname")
        finally:
            temporary.unlink(missing_ok=True)


def _nickname(value: str) -> str:
    name = value.strip()
    if not name or not name.isprintable():
        raise ProfileError("Provide a nonempty, single-line nickname.")
    return name


def check_assets(conn: sqlite3.Connection, files: dict[str, str]) -> None:
    for (name,) in conn.execute("SELECT report_name FROM report_runs WHERE status='completed'"):
        if (
            not name
            or files.get(f"reports/{name}") in (None, "directory")
            or Path(name).name != name
        ):
            raise ProfileError("Missing registered report.")
    for images, visuals in conn.execute("SELECT images_json, visuals_json FROM questions"):
        refs = json.loads(visuals or "[]")
        names = (
            [v["file"] for v in refs if v["kind"] == "image"]
            if refs
            else json.loads(images or "[]")
        )
        if any(files.get(f"images/{Path(name).name}") in (None, "directory") for name in names):
            raise ProfileError("Missing question figure.")


def database_owner(conn) -> str | None:
    if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='profile_owner'").fetchone():
        return None
    owners = conn.execute("SELECT profile_id FROM profile_owner").fetchall()
    if len(owners) != 1 or not owners[0][0]:
        raise ProfileError("Missing or ambiguous database owner.")
    return owners[0][0]


def bind_owner(conn, profile_id: str) -> None:
    """Bind only at creation or explicit adoption. Never infer ownership during backup."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS profile_owner(profile_id TEXT PRIMARY KEY, has_history INTEGER NOT NULL)"
    )
    owners = conn.execute("SELECT profile_id FROM profile_owner").fetchall()
    if owners and [row[0] for row in owners] != [profile_id]:
        raise ProfileError("Database belongs to a different profile.")
    conn.execute(
        "INSERT OR IGNORE INTO profile_owner SELECT ?, EXISTS(SELECT 1 FROM attempts)",
        (profile_id,),
    )
    conn.execute("""CREATE TRIGGER IF NOT EXISTS remember_history AFTER INSERT ON attempts
                    BEGIN UPDATE profile_owner SET has_history=1 WHERE has_history=0; END""")


@contextmanager
def stage_profile(nickname: str):
    """Return a failed enrollment to staging for cleanup before releasing the access lock."""
    name = _nickname(nickname)
    registry = config.DATA_DIR / "profiles"
    registry.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=registry) as directory:
        staging = Workspace(Path(directory))
        for folder in PRIVATE_DIRS:
            (staging.root / folder).mkdir()
        profile_id = uuid4().hex
        with db_context(staging.db_path) as conn:
            bind_owner(conn, profile_id)
        staging.rename(name)
        learner = Workspace(registry / profile_id)
        staging.root.rename(learner.root)
        try:
            yield learner
        except BaseException:
            learner.root.rename(staging.root)
            raise


def create_profile(nickname: str) -> Workspace:
    with stage_profile(nickname) as learner:
        return learner


def list_profiles() -> list[Workspace]:
    workspaces = []
    for root in sorted((config.DATA_DIR / "profiles").glob("*")):
        if root.is_symlink() or not re.fullmatch("[0-9a-f]{32}", root.name):
            continue
        marker = root / "nickname"
        workspace = Workspace(root)
        if not marker.is_symlink() and marker.is_file() and not workspace.db_path.is_symlink():
            workspaces.append(workspace)
    return workspaces


def resolve_profile(profile_id: str) -> Workspace:
    for workspace in list_profiles():
        if workspace.profile_id != profile_id:
            continue
        if not workspace.db_path.is_file():
            raise ProfileError("Profile database missing.")
        info = workspace.db_path.stat()
        if info.st_size == 0 or info.st_nlink != 1:
            raise ProfileError("Profile database must be nonempty and private to one learner.")
        return workspace
    raise ProfileError("Unknown profile ID. Use 'satprep profile list' to find the full ID.")
