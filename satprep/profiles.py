"""Local registry under data/profiles. A nickname file marks each initialized workspace."""

import re
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from . import config
from .db import db_context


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


@contextmanager
def stage_profile(nickname: str):
    """Return a failed enrollment to staging for cleanup before releasing the access lock."""
    name = _nickname(nickname)
    registry = config.DATA_DIR / "profiles"
    registry.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=registry) as directory:
        staging = Workspace(Path(directory))
        for folder in ("reports", "images", "imports", "exports"):
            (staging.root / folder).mkdir()
        with db_context(staging.db_path):
            pass
        staging.rename(name)
        learner = Workspace(registry / uuid4().hex)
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
