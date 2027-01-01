"""Corpus archive: versioned JSONL snapshot + restore (spec section 24).

exports/corpus-v1.jsonl is the photocopy set: one self-contained question per
line (content + tags + provenance, images by reference - never attempt state).
Written atomically after every ingest/fetch; restore rebuilds a fresh database
from the file alone, without artifacts/ or network access.
"""

import hashlib
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from .. import config
from ..clock import utc_now
from .qbank_fetch import sanitize_table
from .questions import Question
from .tags import all_tags_with_origin, restore_tag

ARCHIVE_VERSION = 2
#: Old snapshots (pre-visuals) carry _v: 1 and have no `visuals` field.
#: Restores must accept them: their questions simply read with empty
#: visuals, and a later visual backfill can attach records. The version
#: guard exists to refuse FUTURE/incompatible snapshots, not historical
#: ones that are a strict subset.
LEGACY_ARCHIVE_VERSIONS = {1}


def _question_line(conn, question: Question) -> dict:
    # The archive is faithful: suppressions are decisions worth preserving.
    tags = [{"tag": t, "origin": o} for t, o in all_tags_with_origin(conn, question.id)]
    line = {
        "_v": ARCHIVE_VERSION,
        "fingerprint": question.fingerprint,
        "source": question.source,
        "source_test": question.source_test,
        "source_question_number": question.source_question_number,
        "module": question.module,
        "passage": question.passage,
        "stem": question.stem,
        "choices": [c.as_dict() for c in question.choices],
        "correct_letter": question.correct_letter,
        "rationale": question.rationale,
        "images": list(question.images),
        "visuals": [dict(v) for v in question.visuals],
        "official_domain": question.official_domain,
        "official_skill": question.official_skill,
        "skill_source": question.skill_source,
        "difficulty": question.difficulty,
        "pool": question.pool,
        "is_new_bank": question.is_new_bank,
        "import_batch": question.import_batch,
        "provenance": question.provenance,
        "tags": tags,
    }
    # T4: bluebook_occurrences carry source UIDs and placements that can be
    # the ONLY record of deduplicated occurrences; without them a restore
    # silently drops source identity. Serialize them per question so the
    # standalone archive stays faithful. Optional field: v1 archives without
    # it still restore (occurrences are reconstructible from provenance when
    # they carry fresh fingerprints, but deduplicated ones are not).
    occ = conn.execute(
        """SELECT bluebook_uid, test_name, module, question_number, subject,
                  fingerprint, answer_status, scraped_at
           FROM bluebook_occurrences WHERE question_id=?
           ORDER BY bluebook_uid""",
        (question.id,),
    ).fetchall()
    if occ:
        line["occurrences"] = [dict(r) for r in occ]
    return line


_RESTORE_VISUAL_KINDS = {"image", "table"}


def _restore_visuals(raw) -> list[dict]:
    """Validate/sanitize visual records from an archive before persisting.

    Round-3 finding: a crafted or modified v2 archive can carry arbitrary
    markup in visuals[].html, which the template renders with |safe. Table
    records are re-run through `sanitize_table` (the same allowlist the
    live ingest uses) so no script/event/URL content survives a restore;
    image records are reduced to their filename; anything else is dropped.
    """
    out = []
    for v in raw if isinstance(raw, list) else []:
        if not isinstance(v, dict) or v.get("kind") not in _RESTORE_VISUAL_KINDS:
            continue
        if v["kind"] == "image":
            fname = v.get("file")
            if isinstance(fname, str) and fname:
                out.append({"kind": "image", "file": fname})
            continue
        # table: re-sanitize — never trust archive html verbatim
        html = v.get("html")
        if isinstance(html, str):
            safe = sanitize_table(html)
            if safe is not None:
                out.append({"kind": "table", "html": safe})
    return out


def export_corpus(conn, out_path: Path | None = None, *, profile_id: str | None = None) -> Path:
    """Atomically rewrite the JSONL archive from the live corpus.

    Guard: an empty corpus must never overwrite an existing non-empty
    archive - that archive may be the only surviving copy. A missing
    database now reaches this as an empty corpus, since the caller opened
    the connection; `cli.cmd_export` still checks the file up front so it
    can point at `satprep restore` instead.
    """
    out_path = (
        Path(out_path)
        if out_path
        else config.REPO_ROOT / "exports" / f"corpus-v{ARCHIVE_VERSION}.jsonl"
    )
    empty = not conn.execute("SELECT 1 FROM questions WHERE active=1 LIMIT 1").fetchone()
    if empty and profile_id:
        raise RuntimeError("Cannot export an empty learner corpus.")
    if empty and out_path.exists() and out_path.stat().st_size > 0:
        raise RuntimeError(
            f"Live corpus is empty; refusing to replace non-empty archive {out_path}."
        )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=out_path.parent, delete=False) as fh:
        tmp = Path(fh.name)
    try:
        _write_archive(conn, tmp, profile_id)
        tmp.replace(out_path)
    finally:
        tmp.unlink(missing_ok=True)
    return out_path


def _write_archive(conn, tmp: Path, profile_id: str | None) -> None:
    digest = hashlib.sha256((profile_id or "").encode())
    with tmp.open("wb") as fh:
        for row in conn.execute("SELECT * FROM questions WHERE active=1 ORDER BY id"):
            record = _question_line(conn, Question.from_row(row))
            line = (json.dumps(record, ensure_ascii=False) + "\n").encode()
            fh.write(line)
            digest.update(line)
        if profile_id:
            trailer = {"profile_id": profile_id, "sha256": digest.hexdigest()}
            fh.write((json.dumps(trailer) + "\n").encode())


def _archive_body(path: Path, profile_id: str | None) -> str:
    data = path.read_bytes()
    if profile_id is None:
        return data.decode()
    body, separator, trailer = data.removesuffix(b"\n").rpartition(b"\n")
    if not body or json.loads(trailer) != {
        "profile_id": profile_id,
        "sha256": hashlib.sha256(profile_id.encode() + body + separator).hexdigest(),
    }:
        raise ValueError("Empty, damaged or mismatched learner archive.")
    return body.decode()


def resolve_archive_path(archive_path: str | Path | None) -> Path:
    exports = config.REPO_ROOT / "exports"
    default = exports / f"corpus-v{ARCHIVE_VERSION}.jsonl"
    path = default if archive_path is None else Path(archive_path)
    if path.is_file():
        return path
    if archive_path is None:
        for version in LEGACY_ARCHIVE_VERSIONS:
            legacy = exports / f"corpus-v{version}.jsonl"
            if legacy.is_file():
                return legacy
    raise FileNotFoundError(f"No archive at {path}")


def restore_corpus(
    conn, archive_path: Path | None = None, *, profile_id: str | None = None
) -> dict:
    """Rebuild question content + tags from a JSONL archive. Idempotent.

    Training state (attempts, sessions, weakness cache) is intentionally NOT
    restored - it lives only in data/satprep.db backups. A malformed line
    aborts the whole restore; `db_context` rolls the caller's transaction
    back, so a half-applied archive is never left behind.
    """
    archive_path = resolve_archive_path(archive_path)
    stats = {"lines": 0, "restored": 0, "duplicates": 0, "invalid": 0}
    body = _archive_body(archive_path, profile_id)
    _restore_lines(conn, archive_path, stats, body, merge_details=bool(profile_id))
    if profile_id and stats["invalid"]:
        raise ValueError("Invalid learner archive records.")
    return stats


def _restore_record(conn, rec: dict, stats: dict, *, merge_details: bool) -> None:
    if not rec.get("fingerprint") or not rec.get("correct_letter"):
        stats["invalid"] += 1
        return
    visuals = _restore_visuals(rec.get("visuals", []))
    cur = conn.execute(
        """INSERT OR IGNORE INTO questions
          (fingerprint, source, source_test, source_question_number, module,
           passage, stem, choices_json, correct_letter, rationale, images_json,
           visuals_json,
           official_domain, official_skill, skill_source, difficulty,
           pool, seen_benchmark, is_new_bank, import_batch, imported_at, provenance_json)
          VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,?)""",
        (
            rec["fingerprint"],
            rec.get("source", ""),
            rec.get("source_test", ""),
            str(rec.get("source_question_number", "")),
            rec.get("module", ""),
            rec.get("passage", ""),
            rec.get("stem", ""),
            json.dumps(rec.get("choices", [])),
            rec["correct_letter"],
            rec.get("rationale", ""),
            json.dumps(rec.get("images", [])),
            json.dumps(visuals),
            rec.get("official_domain", ""),
            rec.get("official_skill", ""),
            rec.get("skill_source") or ("archive" if rec.get("official_skill") else "unknown"),
            rec.get("difficulty", ""),
            rec.get("pool", "historical"),
            int(rec.get("is_new_bank", 0)),
            rec.get("import_batch", ""),
            utc_now(),
            json.dumps(rec.get("provenance", {})),
        ),
    )
    if cur.rowcount == 0:
        stats["duplicates"] += 1
        if merge_details:
            row = conn.execute(
                "SELECT id FROM questions WHERE fingerprint=?", (rec["fingerprint"],)
            ).fetchone()
            if row is None:
                raise ValueError("Invalid learner question.")
            _restore_details(conn, row[0], rec)
        return
    qid = cur.lastrowid
    conn.execute("INSERT INTO question_state (question_id) VALUES (?)", (qid,))
    _restore_details(conn, qid, rec)
    stats["restored"] += 1


def _restore_details(conn, qid, rec):
    for item in rec.get("tags", []):
        if isinstance(item, dict):
            tag, origin = item["tag"], item.get("origin", "archive")
        else:
            tag, origin = item, "archive"
        restore_tag(conn, qid, tag, origin)
    for occurrence in rec.get("occurrences", []):
        if not isinstance(occurrence, dict) or not occurrence.get("bluebook_uid"):
            continue
        conn.execute(
            """INSERT OR IGNORE INTO bluebook_occurrences
                 (bluebook_uid, test_name, module, question_number, subject,
                  fingerprint, question_id, answer_status, scraped_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                occurrence["bluebook_uid"],
                occurrence.get("test_name") or "",
                occurrence.get("module") or "",
                str(occurrence.get("question_number") or ""),
                occurrence.get("subject") or "",
                occurrence.get("fingerprint") or "",
                qid,
                occurrence.get("answer_status") or "",
                occurrence.get("scraped_at") or "",
            ),
        )


def _restore_lines(
    conn, archive_path: Path, stats: dict, body: str, *, merge_details: bool
) -> None:
    for line_no, line in enumerate(body.split("\n"), 1):
        line = line.strip()
        if not line:
            continue
        stats["lines"] += 1
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{archive_path.name}:{line_no}: malformed JSON ({exc})") from None
        if not isinstance(rec, dict):
            stats["invalid"] += 1
            continue
        version = rec.get("_v")
        if version not in (ARCHIVE_VERSION, *LEGACY_ARCHIVE_VERSIONS):
            raise ValueError(
                f"{archive_path.name}:{line_no}: Archive schema v{version} unsupported "
                f"by this build (expects v{ARCHIVE_VERSION}); "
                "upgrade satprep or use the matching release."
            )
        _restore_record(conn, rec, stats, merge_details=merge_details)
