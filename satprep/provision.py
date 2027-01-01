"""Initialize or refresh a registered learner's practice bank in place."""

import argparse
import base64
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import OFFICIAL_DOMAINS
from .corpus.clean_bank import read_bank
from .corpus.fingerprint import fingerprint
from .corpus.qbank_fetch import insert_qbank_row
from .corpus.tags import set_rule_tags
from .db import db_context
from .profiles import resolve_profile
from .training.inventory import ready_questions

POOLS = ("fresh_training", "protected_benchmark")


def readiness(conn, images: Path) -> dict[str, dict[str, int]]:
    counts = {domain: dict.fromkeys(POOLS, 0) for domain in OFFICIAL_DOMAINS}
    for pool in POOLS:
        for question in ready_questions(conn, images, pool):
            if question.official_domain in counts:
                counts[question.official_domain][pool] += 1
    return counts


def _install_images(images: Path, assets: dict) -> None:
    if images.is_symlink() or not images.is_dir():
        raise ValueError("Restore the learner's private images directory.")
    with TemporaryDirectory(dir=images) as directory:
        for name, encoded in assets.items():
            temporary = Path(directory) / name
            temporary.write_bytes(base64.b64decode(encoded))
            temporary.replace(images / name)


def _import_questions(conn, bank: dict) -> None:
    # Unlike a live fetch, refreshing the local bank respects retired questions.
    retired = conn.execute(
        "SELECT fingerprint, source, source_question_number FROM questions WHERE active=0"
    ).fetchall()
    excluded_ids = {ext for _, src, ext in retired if src == "college_board_question_bank" and ext}
    excluded = {row[0] for row in retired}
    for row in bank["questions"]:
        fp = row["fingerprint"]
        if (
            fp in excluded
            or row["ext_id"] in excluded_ids
            or fingerprint(row["passage"], row["stem"], []) in excluded
        ):
            continue
        insert_qbank_row(conn, row, bank["checksum"])
        match = conn.execute(
            "SELECT id FROM questions WHERE active=1 AND fingerprint=?", (fp,)
        ).fetchone()
        if match:
            set_rule_tags(conn, match[0], row["tags"])


def provision(profile_id: str, source: Path, *, refresh: bool = False) -> dict[str, dict[str, int]]:
    workspace = resolve_profile(profile_id)
    try:
        bank = read_bank(source)
    except (OSError, ValueError) as exc:
        raise ValueError(
            "Rebuild a nonempty bank with satprep.corpus.clean_bank and check the path. "
            "Raster images require --extra bank."
        ) from exc
    images = workspace.root / "images"
    with db_context(workspace.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        initialized = conn.execute(
            "SELECT 1 FROM questions WHERE source='college_board_question_bank' LIMIT 1"
        ).fetchone()
        if bool(initialized) != refresh:
            raise ValueError(
                "Use refresh for an existing bank." if initialized else "Use init first."
            )
        _import_questions(conn, bank)
        _install_images(images, bank["assets"])
        counts = readiness(conn, images)
        if not refresh and not any(row["fresh_training"] for row in counts.values()):
            raise ValueError("Add fresh training questions to the bank and run init again.")
        return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init", "refresh"))
    parser.add_argument("profile_id")
    parser.add_argument("bank", type=Path)
    args = parser.parse_args()
    try:
        counts = provision(args.profile_id, args.bank, refresh=args.action == "refresh")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print("Unseen questions by domain", *POOLS, sep="\t")
    for domain, row in counts.items():
        print(domain, *row.values(), sep="\t")


if __name__ == "__main__":
    main()
