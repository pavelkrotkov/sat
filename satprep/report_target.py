"""Resolve the owner before opening any report or coaching database for writes."""

import os
import sqlite3
from contextlib import closing

from . import config, profiles


def add_profile_option(parser):
    parser.add_argument("--profile", action="append", metavar="ID", help="full learner ID")


def database_path(args):
    ids = getattr(args, "profile", None)
    if ids is None:
        if os.getenv("SATPREP_FAMILY") == "1" or profiles.list_profiles():
            raise profiles.ProfileError("Select one learner with --profile ID.")
        return config.DB_PATH
    if len(ids) != 1:
        raise profiles.ProfileError("Select exactly one learner with --profile ID.")
    workspace = profiles.resolve_profile(ids[0])
    with closing(sqlite3.connect(workspace.db_path.as_uri() + "?mode=ro", uri=True)) as conn:
        if profiles.database_owner(conn) != workspace.profile_id:
            raise profiles.ProfileError("Database does not belong to this learner.")
    return workspace.db_path
