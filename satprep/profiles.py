"""Local registry under data/profiles. A nickname file marks each initialized workspace."""

import re
from dataclasses import dataclass
from pathlib import Path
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

    def rename(self, nickname: str) -> None:
        (self.root / "nickname").write_text(_nickname(nickname), encoding="utf-8")


def _nickname(value: str) -> str:
    name = value.strip()
    if not name or not name.isprintable():
        raise ProfileError("Provide a nonempty, single-line nickname.")
    return name


def create_profile(nickname: str) -> Workspace:
    name = _nickname(nickname)
    workspace = Workspace(config.DATA_DIR / "profiles" / uuid4().hex)
    workspace.root.mkdir(mode=0o700, parents=True)
    for directory in ("reports", "images", "imports", "exports"):
        (workspace.root / directory).mkdir()
    with db_context(workspace.db_path):
        pass
    workspace.rename(name)
    return workspace


def list_profiles() -> list[Workspace]:
    return [
        Workspace(marker.parent)
        for marker in sorted((config.DATA_DIR / "profiles").glob("*/nickname"))
        if re.fullmatch("[0-9a-f]{32}", marker.parent.name) and marker.is_file()
    ]


def resolve_profile(profile_id: str) -> Workspace:
    for workspace in list_profiles():
        if workspace.profile_id != profile_id:
            continue
        if not workspace.db_path.is_file():
            raise ProfileError("Profile database missing.")
        return workspace
    raise ProfileError("Unknown profile ID. Use 'satprep profile list' to find the full ID.")
