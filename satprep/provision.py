"""Initialize or refresh a registered learner's practice bank in place."""

import argparse
import base64
import json
import sqlite3
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import OFFICIAL_DOMAINS
from .corpus.archive import export_corpus
from .corpus.clean_bank import read_bank
from .corpus.fingerprint import fingerprint
from .corpus.qbank_fetch import insert_qbank_row
from .corpus.tags import set_rule_tags
from .profiles import maintenance_connection, maintenance_target
from .training.inventory import ready_questions

POOLS = ("fresh_training", "protected_benchmark")


def readiness(
    conn, images: Path, *, pending: frozenset[str] = frozenset()
) -> dict[str, dict[str, int]]:
    counts = {domain: dict.fromkeys(POOLS, 0) for domain in OFFICIAL_DOMAINS}
    for pool in POOLS:
        for question in ready_questions(conn, images, pool, pending=pending):
            if question.official_domain in counts:
                counts[question.official_domain][pool] += 1
    return counts


def install_images(images: Path, assets: dict, rollback: ExitStack) -> None:
    if images.is_symlink() or not images.is_dir():
        raise ValueError("Restore the learner's private images directory.")
    with TemporaryDirectory(dir=images) as directory:
        for name, data in assets.items():
            temporary = Path(directory) / name
            target = images / name
            if target.is_symlink():
                raise ValueError("Linked image.")
            if target.exists():
                if target.read_bytes() != data:
                    raise ValueError("Existing image differs from its content digest.")
                continue
            temporary.write_bytes(data)
        for temporary in Path(directory).iterdir():
            target = images / temporary.name
            temporary.replace(target)
            rollback.callback(target.unlink, missing_ok=True)


def _retired(conn):
    # Unlike a live fetch, refreshing the local bank respects retired questions.
    conn.execute("""CREATE TABLE IF NOT EXISTS retired_bank_aliases(
        external_id TEXT, fingerprint TEXT, PRIMARY KEY(external_id, fingerprint))""")
    excluded_ids = set()
    excluded = set()
    for ext, fp in conn.execute("SELECT external_id, fingerprint FROM retired_bank_aliases"):
        excluded_ids.add(ext)
        excluded.add(fp)
    for record in conn.execute(
        "SELECT passage, stem, choices_json, source, source_question_number, provenance_json FROM questions WHERE active=0"
    ):
        passage, stem, choices, source, ext, provenance = record
        external = json.loads(provenance or "{}").get("external_id")
        if external:
            excluded_ids.add(external)
        if source == "college_board_question_bank" and ext:
            excluded_ids.add(ext)
        excluded.add(fingerprint(passage, stem, [c["text"] for c in json.loads(choices)]))
    return excluded_ids, excluded


def _import_questions(conn, bank: dict) -> None:
    excluded_ids, excluded = _retired(conn)
    for row in bank["questions"]:
        fp = row["fingerprint"]
        ext = row["ext_id"]
        if (
            ext in excluded_ids
            or fp in excluded
            or fingerprint(row["passage"], row["stem"], [c["text"] for c in row["choices"]])
            in excluded
            or fingerprint(row["passage"], row["stem"], []) in excluded
        ):
            if ext:
                # Bank releases may change wording and IDs on separate refreshes.
                conn.execute("INSERT OR IGNORE INTO retired_bank_aliases VALUES (?,?)", (ext, fp))
            continue
        if insert_qbank_row(conn, row, bank["checksum"]) == "invalid":
            raise ValueError("Visual does not match the existing question")
        match = conn.execute(
            "SELECT id FROM questions WHERE active=1 AND fingerprint=?", (fp,)
        ).fetchone()
        if match:
            set_rule_tags(conn, match[0], row["tags"])


def provision(profile_id: str, source: Path, *, refresh: bool = False) -> dict[str, dict[str, int]]:
    workspace = maintenance_target(profile_id)
    archive = workspace.archive()
    try:
        bank = read_bank(source)
    except (OSError, ValueError) as exc:
        raise ValueError(
            "Rebuild a nonempty bank with satprep.corpus.clean_bank and check the path. "
            "Raster images require --extra bank."
        ) from exc
    images = workspace.root / "images"
    with ExitStack() as rollback, maintenance_connection(workspace) as conn:
        initialized = conn.execute(
            "SELECT 1 FROM questions WHERE source='college_board_question_bank' LIMIT 1"
        ).fetchone()
        if bool(initialized) != refresh:
            raise ValueError(
                "Use refresh for an existing bank." if initialized else "Use init first."
            )
        _import_questions(conn, bank)
        counts = readiness(conn, images, pending=frozenset(bank["assets"]))
        if not refresh and not any(row["fresh_training"] for row in counts.values()):
            raise ValueError("Add fresh training questions to the bank and run init again.")
        install_images(
            images,
            {name: base64.b64decode(data) for name, data in bank["assets"].items()},
            rollback,
        )
        conn.commit()
        rollback.pop_all()
        export_corpus(conn, archive, profile_id=profile_id)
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
