"""Ingestion: raw sources -> normalized SQLite corpus.

* Bluebook history (outputs/wrong_questions.json + artifacts/html snapshots)
  becomes pool='historical' questions plus one historical attempt each.
* Official College Board Question Bank exports (imports/*.csv|json) become
  fresh questions split deterministically into fresh_training vs
  protected_benchmark pools.

Idempotent: fingerprints are unique; rerunning never duplicates questions
or attempt history. Raw sources are only ever read.
"""

import csv
import json
import re
from pathlib import Path

from .. import config
from ..clock import utc_now
from . import fingerprint as fpmod
from . import qbank_fetch
from .bluebook import answer_letter as _letter
from .bluebook import historical_correctness, interpret
from .identity import match_question, storage_key
from .qbank_fetch import insert_qbank_row
from .tagger import diagnose_attempt
from .visual_import import normalize_media


def _parse_bluebook_record(rec: dict, stats: dict, snapshots) -> tuple[dict, str]:
    merged, warnings, snap_path, status = interpret(rec, snapshots)
    if status != "parsed":
        stats["parse_fallbacks"] += 1
    stats["field_warnings"].extend(f"{rec.get('uid')}: {warning}" for warning in warnings)
    return merged, snap_path


def _insert_bluebook_question(conn, rec: dict, merged: dict, fp: str, snap_path: str) -> int:
    provenance = {
        "bluebook_uid": rec.get("uid"),
        "html_snapshot": snap_path,
        "test_name": rec.get("test_name"),
        "module": rec.get("module"),
        "scraped_at": rec.get("scraped_at"),
        "skill_from_metadata": rec.get("skill") or "",
        "domain_from_metadata": rec.get("domain") or "",
    }
    cur = conn.execute(
        """INSERT INTO questions
          (fingerprint, source, source_test, source_question_number, module,
           passage, stem, choices_json, correct_letter, rationale, images_json,
           visuals_json,
           official_domain, official_skill, skill_source, difficulty,
           pool, seen_benchmark, is_new_bank, import_batch, imported_at, provenance_json)
          VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,0,'',?,?)""",
        (
            fp,
            "bluebook_test",
            rec.get("test_name") or "",
            str(rec.get("question_number") or ""),
            rec.get("module") or "",
            merged["passage"],
            merged["stem"],
            json.dumps(merged["choices"]),
            merged["correct_letter"],
            merged["rationale"],
            json.dumps(merged["images"]),
            json.dumps(rec.get("visuals") or []),
            rec.get("domain") or "",
            rec.get("skill") or "",
            "metadata" if rec.get("skill") else "unknown",
            "",
            "historical",
            utc_now(),
            json.dumps(provenance),
        ),
    )
    return cur.lastrowid


def _bluebook_question_id(
    conn, rec: dict, merged: dict, fp: str, snap_path: str, stats: dict
) -> int:
    occurrence = conn.execute(
        """SELECT q.id FROM bluebook_occurrences o JOIN questions q ON q.id=o.question_id
           WHERE o.bluebook_uid=? AND q.active=1""",
        (rec.get("uid") or "",),
    ).fetchone()
    # Revisions to a known UID belong to repair, not re-ingestion.
    if occurrence:
        return occurrence["id"]
    existing = match_question(conn, merged, fp)
    if not existing:
        stats["questions_added"] += 1
        return _insert_bluebook_question(conn, rec, merged, storage_key(conn, fp), snap_path)
    if existing["choices_json"] == "[]" and merged["choices"]:
        conn.execute(
            "UPDATE questions SET fingerprint=?, choices_json=?, correct_letter=? WHERE id=?",
            (
                storage_key(conn, fp),
                json.dumps(merged["choices"]),
                merged["correct_letter"],
                existing["id"],
            ),
        )
    stats["skipped_existing"] += 1
    return existing["id"]


def _record_bluebook_attempt(
    conn, rec: dict, merged: dict, qid: int, student_letter: str, stats: dict
) -> None:
    correctness = historical_correctness(rec)
    session_key = f"hist:{rec.get('uid')}"
    seen = conn.execute("SELECT 1 FROM attempts WHERE session_id=?", (session_key,)).fetchone()
    if correctness is None or seen:
        return
    conn.execute(
        """INSERT INTO attempts (session_id, question_id, chosen_letter, correct,
                                 confidence, time_ms, mode, attempted_at)
           VALUES (?,?,?,?,0,0,'historical',?)""",
        (session_key, qid, student_letter, correctness, rec.get("scraped_at") or utc_now()),
    )
    conn.execute(
        """INSERT INTO question_state (question_id, due_at) VALUES (?, NULL)
           ON CONFLICT(question_id) DO NOTHING""",
        (qid,),
    )
    stats["attempts_added"] += 1
    if correctness == 0 and student_letter and merged["choices"]:
        diagnose_attempt(conn, qid, merged["choices"], merged["correct_letter"], student_letter)


def upsert_bluebook_occurrence(conn, rec: dict, fp: str, qid: int, stats: dict) -> None:
    conn.execute(
        "UPDATE questions SET pool='historical', is_new_bank=0 WHERE id=? AND (pool!='historical' OR is_new_bank!=0)",
        (qid,),
    )
    conn.execute(
        """INSERT INTO bluebook_occurrences
             (bluebook_uid, test_name, module, question_number, subject,
              fingerprint, question_id, answer_status, scraped_at)
           VALUES (?,?,?,?,?,?,?,?,?)
           ON CONFLICT(bluebook_uid) DO UPDATE SET
             test_name=excluded.test_name,
             module=excluded.module,
             question_number=excluded.question_number,
             subject=excluded.subject,
             fingerprint=excluded.fingerprint,
             question_id=excluded.question_id,
             answer_status=excluded.answer_status,
             scraped_at=excluded.scraped_at""",
        (
            rec.get("uid") or "",
            rec.get("test_name") or "",
            rec.get("module") or "",
            str(rec.get("question_number") or ""),
            config.SUBJECT,
            fp,
            qid,
            rec.get("answer_status") or "",
            rec.get("scraped_at") or "",
        ),
    )
    stats["occurrences_upserted"] += 1


def _ingest_bluebook_record(conn, rec: dict, stats: dict, snapshots) -> None:
    if rec.get("subject_bucket") != config.SUBJECT:
        return
    stats["rw_records"] += 1
    merged, snap_path = _parse_bluebook_record(rec, stats, snapshots)
    correct_letter = merged["correct_letter"]
    if not correct_letter:
        return
    choice_texts = [choice["text"] for choice in merged["choices"]]
    fp = fpmod.fingerprint(merged["passage"], merged["stem"], choice_texts)
    qid = _bluebook_question_id(conn, rec, merged, fp, snap_path, stats)
    if merged["images"]:
        conn.execute(
            "UPDATE questions SET images_json=? WHERE id=? AND images_json='[]' AND visuals_json='[]'",
            (json.dumps(merged["images"]), qid),
        )
    _record_bluebook_attempt(conn, rec, merged, qid, merged["student_letter"], stats)
    upsert_bluebook_occurrence(conn, rec, fp, qid, stats)


def ingest_bluebook(conn, *, records=None, snapshots: Path | None = None) -> dict:
    """Ingest the scraped 8-test history. Idempotent."""
    stats = {
        "records_seen": 0,
        "rw_records": 0,
        "questions_added": 0,
        "attempts_added": 0,
        "parse_fallbacks": 0,
        "skipped_existing": 0,
        "field_warnings": [],
        "occurrences_upserted": 0,
    }
    if records is None:
        if not config.BLUEBOOK_JSON.exists():
            return stats
        records = json.loads(config.BLUEBOOK_JSON.read_text())
    if isinstance(records, dict):
        records = list(records.values())
    for rec in records:
        stats["records_seen"] += 1
        _ingest_bluebook_record(conn, rec, stats, snapshots)
    return stats


# --------------------------------------------------------------- qbank -----


def _records(path):
    if path.suffix.lower() == ".ndjson":
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    data = json.loads(path.read_text())
    if isinstance(data, dict):
        return data.get("questions") or data.get("items") or [data]
    return data


def _eqb_detail(item):
    return "answerOptions" in item and (
        "keys" in item or isinstance(item.get("correct_answer"), list)
    )


def _norm_key(k: str) -> str:
    return re.sub(r"[^a-z]", "", k.lower())


def _field(d: dict, *names, default=""):
    keys = {_norm_key(n) for n in names}
    for k, v in d.items():
        if _norm_key(k) in keys:
            return v
    return default


def _qbank_rows_from_file(path: Path) -> list[dict]:
    """Normalize supported official export shapes into row dicts.

    Supported keys (case/space-insensitive): passage, stem/question, choices/
    answer_options (list of strings or {letter,text} dicts), correct/correct_
    answer/answer_key, domain, skill, difficulty, rationale/explanation,
    id/question_id.
    """
    rows: list[dict] = []
    suffix = path.suffix.lower()

    if suffix in (".json", ".ndjson"):
        for item in _records(path):
            if item.get("visuals") or item.get("images"):
                rows.append({"structured": item})
                continue
            if _eqb_detail(item):
                rows.append({"detail": item})
                continue
            rows.append(
                {
                    "passage": str(_field(item, "passage", "stimulus", default="")),
                    "stem": str(_field(item, "stem", "question", "questiontext", default="")),
                    "choices": _field(item, "choices", "answeroptions", "options", default=[]),
                    "correct": str(
                        _field(item, "correct", "correctanswer", "answerkey", "answer", default="")
                    ),
                    "domain": str(_field(item, "domain", "contentdomain", default="")),
                    "skill": str(
                        _field(item, "skill", "skillknowledge", "testingpoint", default="")
                    ),
                    "difficulty": str(
                        _field(item, "difficulty", "level", "hardness", default="")
                    ).lower(),
                    "rationale": str(_field(item, "rationale", "explanation", default="")),
                    "ext_id": str(_field(item, "id", "questionid", default="")),
                }
            )
    elif suffix == ".csv":
        with path.open(newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                rows.append(
                    {
                        "passage": str(_field(row, "passage", "stimulus", default="")),
                        "stem": str(_field(row, "stem", "question", default="")),
                        "choices": [
                            v for k, v in row.items() if _norm_key(k).startswith("choice") and v
                        ],
                        "correct": str(
                            _field(
                                row, "correct", "correctanswer", "answerkey", "answer", default=""
                            )
                        ),
                        "domain": str(_field(row, "domain", default="")),
                        "skill": str(_field(row, "skill", default="")),
                        "difficulty": str(_field(row, "difficulty", "level", default="")).lower(),
                        "rationale": str(_field(row, "rationale", "explanation", default="")),
                        "ext_id": str(_field(row, "id", "questionid", default="")),
                    }
                )
    else:
        raise ValueError(
            f"Unsupported Question Bank format: {path.name} "
            f"(export CSV or JSON from the College Board Question Bank)"
        )
    return rows


def _normalize_qbank_choices(raw) -> list[dict]:
    choices = []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = [p.strip() for p in re.split(r";|\|", raw) if p.strip()]
    if isinstance(raw, dict):
        raw = [{"letter": k, "text": v} for k, v in raw.items()]
    for i, item in enumerate(raw or []):
        if isinstance(item, dict):
            letter = _letter(str(item.get("letter") or chr(ord("A") + i)))
            text = str(item.get("text") or item.get("content") or "")
        else:
            m = re.match(r"^\s*\(?([A-H])[\.\)]\s*(.*)$", str(item))
            letter = m.group(1) if m else chr(ord("A") + i)
            text = m.group(2) if m else str(item)
        choices.append({"letter": letter, "text": text.strip(), "is_correct": False})
    return choices


def _prepare_import(row, path):
    if "structured" in row:
        from .clean_bank import prepare_record

        try:
            return prepare_record(row["structured"], path, qbank_fetch.FIGURE_DIR)
        except (ValueError, OSError):
            return None
    if "detail" in row:
        detail = row["detail"]
        return qbank_fetch._normalize(detail, detail)
    choices = _normalize_qbank_choices(row["choices"])
    correct = _letter(row["correct"])
    if len(choices) < 2 or not correct:
        return None
    for c in choices:
        c["is_correct"] = c["letter"] == correct
    try:
        media = normalize_media(row["passage"], row["stem"], qbank_fetch.FIGURE_DIR)
    except ValueError:
        return None
    return {
        **row,
        **media,
        "choices": choices,
        "correct": correct,
        "_legacy": (qbank_fetch._clean_html(row["passage"]), qbank_fetch._clean_html(row["stem"])),
    }


def ingest_qbank(conn, path_or_dir=None, batch_name: str | None = None) -> dict:
    """Ingest official College Board Question Bank exports from imports/.

    Every file is treated as its own batch (batch defaults to the file name).
    Fingerprints are matched against ALL existing questions so bank items
    duplicated from the eight practice tests are not counted as fresh.
    """
    base = Path(path_or_dir) if path_or_dir else config.IMPORT_DIR
    base.mkdir(parents=True, exist_ok=True)
    files = [
        p
        for p in sorted(base.rglob("*"))
        if p.is_file() and p.suffix.lower() in (".json", ".ndjson", ".csv")
    ]
    stats = {"files": len(files), "rows_seen": 0, "added_fresh": 0, "duplicates": 0, "invalid": 0}

    for path in files:
        batch = batch_name or path.stem
        try:
            rows = _qbank_rows_from_file(path)
        except Exception as exc:
            print(f"[warn] could not parse {path.name}: {exc}")
            continue
        for row in rows:
            stats["rows_seen"] += 1
            row = _prepare_import(row, path)
            if not row:
                stats["invalid"] += 1
                continue
            row["_provenance"] = {"import_file": str(path), "external_id": row.get("ext_id", "")}
            outcome = insert_qbank_row(conn, row, batch)
            if outcome == "added":
                stats["added_fresh"] += 1
            elif outcome == "duplicate":
                stats["duplicates"] += 1
    return stats


def mark_benchmark_seen(conn, question_ids: list[int]) -> None:
    """After a Fresh Benchmark answer, move items into the training pool."""
    for qid in question_ids:
        conn.execute(
            """UPDATE questions SET seen_benchmark=1, pool='fresh_training'
               WHERE id=? AND pool='protected_benchmark'""",
            (qid,),
        )


if __name__ == "__main__":
    from ..db import db_context

    with db_context() as _conn:
        print(ingest_bluebook(_conn))
