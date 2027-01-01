"""Resolve the owner before opening any report or coaching database for writes."""

from . import config, profiles


def add_profile_option(parser):
    parser.add_argument("--profile", action="append", metavar="ID", help="full learner ID")


def database_path(args):
    ids = getattr(args, "profile", None)
    if ids is None:
        if config.legacy_disabled():
            raise profiles.ProfileError("Select one learner with --profile ID.")
        return config.DB_PATH
    if len(ids) != 1:
        raise profiles.ProfileError("Select exactly one learner with --profile ID.")
    return profiles.maintenance_target(ids[0]).db_path
