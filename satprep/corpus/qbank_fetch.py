"""Automated ingestion from the public College Board Educator Question Bank.

The EQB web app (satsuiteeducatorquestionbank.collegeboard.org) is public
(no login required) and is backed by an undocumented-but-stable JSON API.
This module uses it read-only, politely, for the private local training
corpus only - never for redistribution (spec section 22).

Endpoints used:
  POST .../questionbank/lookup            -> taxonomy (domains/skills)
  POST .../digital/get-questions          -> metadata search
        {asmtEventId: 99(SAT), test: 1(R&W), domain: "INI,CAS,..."}
  POST .../digital/get-question           -> full content {external_id}
"""

import html as html_mod
import json
import re
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from .. import config
from ..clock import utc_now
from ..config import SKILL_TO_DOMAIN
from . import chart
from . import fingerprint as fpmod
from .identity import match_question, storage_key
from .visual_import import has_visual_markup, normalize_media, visual_fingerprint
from .visual_import import sanitize_table as sanitize_table

BASE = "https://qbank-api.collegeboard.org/msreportingquestionbank-prod/questionbank"
SAT_RW_ASMT = 99  # SAT
SAT_RW_TEST = 1  # Reading and Writing
DOMAINS = ["INI", "CAS", "EOI", "SEC"]

# Inline figures (EQB embeds graphs/diagrams in the stimulus HTML) are written
# here; the server serves this directory at /figures. Overridable for tests.
FIGURE_DIR = config.IMAGES_DIR

_DIFFICULTY_MAP = {"H": "hard", "M": "medium", "L": "easy", "E": "easy"}

_STRIPTAGS = re.compile(r"<[^>]+>")


def _post(url: str, payload: dict, retries: int = 3) -> object:
    body = json.dumps(payload).encode()
    last_exc = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_exc = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"EQB request failed after {retries} tries: {url}: {last_exc}")


def _clean_html(html: str | None) -> str:
    if not html:
        return ""
    text = _STRIPTAGS.sub(" ", html)
    text = html_mod.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def list_questions(
    domains: list[str] | None = None, assessment: int = SAT_RW_ASMT, test: int = SAT_RW_TEST
) -> list[dict]:
    out: list[dict] = []
    for cd in domains or DOMAINS:
        rows = _post(
            f"{BASE}/digital/get-questions",
            {"asmtEventId": assessment, "test": test, "domain": cd},
        )
        if isinstance(rows, list):
            out.extend(rows)
    return out


def fetch_question(external_id: str) -> dict | None:
    try:
        result = _post(f"{BASE}/digital/get-question", {"external_id": external_id})
        return result if isinstance(result, dict) else None
    except RuntimeError:
        return None


def _answers(detail):
    options = detail.get("answerOptions") or []
    if len(options) < 2 or not all(isinstance(o, dict) for o in options):
        return None
    if any(has_visual_markup(option.get("content") or "") for option in options):
        return None
    letters = [chr(ord("A") + i) for i in range(len(options))]
    correct_letter = ""
    ca = detail.get("correct_answer")
    if isinstance(ca, list) and ca:
        correct_letter = str(ca[0]).strip().upper()[:1]
    choices = [
        {"letter": letters[i], "text": _clean_html(o.get("content")), "is_correct": False}
        for i, o in enumerate(options)
    ]
    if not correct_letter:
        keys = set(detail.get("keys") or [])
        for i, o in enumerate(options):
            if o.get("id") in keys:
                correct_letter = letters[i]
                break
    if correct_letter not in letters or not all(c["text"] for c in choices):
        return None
    for c in choices:
        c["is_correct"] = c["letter"] == correct_letter
    return choices, correct_letter


def _normalize(
    detail: dict, meta: dict, image_dir: Path | None = None, *, audit_only=False, assets=None
) -> dict | None:
    answers = _answers(detail)
    if not answers:
        return None
    choices, correct_letter = answers
    difficulty = meta.get("difficulty") or ""
    difficulty = _DIFFICULTY_MAP.get(
        str(difficulty).strip().upper(), str(difficulty).strip().lower()
    )
    ext_id = str(meta.get("external_id") or detail.get("externalid") or "")
    if detail.get("externalid") and str(detail["externalid"]) != ext_id:
        return None
    stimulus = detail.get("stimulus") or ""
    stem = detail.get("stem") or ""
    try:
        media = normalize_media(
            stimulus, stem, None if audit_only else image_dir or FIGURE_DIR, assets=assets
        )
    except ValueError:
        return None
    return {
        **media,
        "choices": choices,
        "correct": correct_letter,
        "domain": meta.get("primary_class_cd_desc", ""),
        "skill": meta.get("skill_desc", ""),
        "difficulty": difficulty if difficulty in ("easy", "medium", "hard") else "",
        "rationale": _clean_html(detail.get("rationale")),
        "ext_id": ext_id,
    }


def _backfill_column(conn, table_id: int, column: str, current: str, value: str) -> None:
    try:
        if json.loads(current or "null"):
            return
    except ValueError:
        current = ""
    conn.execute(f"UPDATE questions SET {column}=? WHERE id=?", (value, table_id))


def _backfill_media(conn, table_id: int, existing: sqlite3.Row, media: tuple) -> None:
    images, visuals, images_json, visuals_json = media
    if images:
        _backfill_column(conn, table_id, "images_json", existing["images_json"] or "", images_json)
    if visuals:
        _backfill_column(
            conn, table_id, "visuals_json", existing["visuals_json"] or "", visuals_json
        )


def _reconcile_choice_less(
    conn, table_id: int, row: dict, existing: sqlite3.Row, fp: str, media: tuple
) -> str:
    # Preserve opaque archive keys; only replace a derived empty-choice key.
    if existing["fingerprint"] != fpmod.fingerprint(row["passage"], row["stem"], []):
        fp = existing["fingerprint"]
    skill = existing["official_skill"] or row.get("skill", "")
    domain = SKILL_TO_DOMAIN.get(skill, "") if skill else ""
    difficulty = (row.get("difficulty") or "").strip().lower()
    conn.execute(
        """UPDATE questions SET fingerprint=?, choices_json=?, correct_letter=?,
               difficulty=CASE WHEN ?!='' THEN ? ELSE difficulty END,
               official_skill=?, official_domain=?,
               skill_source=CASE WHEN official_skill='' AND ?!='' THEN 'reconciled' ELSE skill_source END,
               rationale=CASE WHEN rationale='' THEN ? ELSE rationale END
           WHERE id=?""",
        (
            storage_key(conn, fp),
            json.dumps(row["choices"]),
            row["correct"],
            difficulty,
            difficulty,
            skill,
            domain,
            skill,
            row.get("rationale", ""),
            table_id,
        ),
    )
    _backfill_media(conn, table_id, existing, media)
    return "duplicate"


def _reconcile_duplicate_metadata(
    conn, table_id: int, row: dict, existing: sqlite3.Row, media: tuple
) -> str:
    _images, _visuals, _images_json, _visuals_json = media
    difficulty = (row.get("difficulty") or "").strip().lower()
    skill = row.get("skill", "")
    conn.execute(
        """UPDATE questions SET
              difficulty=CASE WHEN difficulty='' AND ?!='' THEN ? ELSE difficulty END,
              official_skill=CASE WHEN official_skill='' AND ?!='' THEN ? ELSE official_skill END,
              official_domain=CASE WHEN official_skill='' AND ?!='' THEN ? ELSE official_domain END,
              rationale=CASE WHEN rationale='' AND ?!='' THEN ? ELSE rationale END
          WHERE id=?""",
        (
            difficulty,
            difficulty,
            skill,
            skill,
            skill,
            SKILL_TO_DOMAIN.get(skill, ""),
            row.get("rationale", ""),
            row.get("rationale", ""),
            table_id,
        ),
    )
    _backfill_media(conn, table_id, existing, media)
    return "duplicate"


def _insert_new_qbank_row(
    conn, row: dict, batch: str, fingerprint: str, choices: list, media: tuple
) -> str:
    _images, _visuals, images_json, visuals_json = media
    difficulty = (row.get("difficulty") or "").strip().lower()
    conn.execute(
        """INSERT INTO questions
          (fingerprint, source, source_test, source_question_number, module,
           passage, stem, choices_json, correct_letter, rationale, images_json,
           visuals_json,
           official_domain, official_skill, skill_source, difficulty,
           pool, seen_benchmark, is_new_bank, import_batch, imported_at, provenance_json)
          VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,1,?,?,?)""",
        (
            storage_key(conn, fingerprint),
            "college_board_question_bank",
            batch,
            row.get("ext_id", ""),
            "",
            row["passage"],
            row["stem"],
            json.dumps(choices),
            row["correct"],
            row.get("rationale", ""),
            images_json,
            visuals_json,
            row.get("domain", ""),
            row.get("skill", ""),
            "metadata" if row.get("skill") else "unknown",
            difficulty if difficulty in ("easy", "medium", "hard") else "",
            fpmod.pool_for_fingerprint(fingerprint),
            batch,
            utc_now(),
            json.dumps(row.get("_provenance") or {"external_id": row.get("ext_id", "")}),
        ),
    )
    qid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute("INSERT INTO question_state (question_id) VALUES (?)", (qid,))
    return "added"


def insert_qbank_row(conn, row: dict, batch: str) -> str:
    """Shared insertion path for file imports and live fetches.

    Returns one of: 'added', 'duplicate', 'invalid'.
    """
    choices = row["choices"]
    if len(choices) < 2 or not row["correct"]:
        return "invalid"
    images = row.get("images") or []
    visuals = row.get("visuals") or []
    fp = row.get("fingerprint") or visual_fingerprint(
        row["passage"], row["stem"], [c["text"] for c in choices], visuals
    )
    media = (images, visuals, json.dumps(images), json.dumps(visuals))
    existing = _prior_question(conn, row, fp)
    if not existing:
        return _insert_new_qbank_row(conn, row, batch, fp, choices, media)
    if visuals and not _matches_source(existing, row):
        return "invalid"
    if (
        visuals
        and existing["source"] == "college_board_question_bank"
        and existing["visuals_json"] == "[]"
        and existing["images_json"] == "[]"
    ):
        conn.execute(
            "UPDATE questions SET passage=?,stem=? WHERE id=?",
            (row["passage"], row["stem"], existing["id"]),
        )
    if existing["choices_json"] == "[]":
        return _reconcile_choice_less(conn, existing["id"], row, existing, fp, media)
    return _reconcile_duplicate_metadata(conn, existing["id"], row, existing, media)


def known_external_ids(conn) -> set[str]:
    """External_ids already represented by an ACTIVE row.

    Deactivated (active=0) rows are kept as audit history but must not block
    a re-fetch: the live fetch path uses this set as its skip-list, so
    excluding inactive rows lets a deactivated item be re-imported fresh.
    """
    ids = set()
    for r in conn.execute(
        "SELECT source_question_number, provenance_json FROM questions WHERE active=1"
    ):
        try:
            ext = json.loads(r["provenance_json"] or "{}").get("external_id")
        except json.JSONDecodeError:
            ext = None
        if ext:
            ids.add(ext)
        if r["source_question_number"]:
            ids.add(r["source_question_number"])
    return ids


def fetch_qbank(
    conn,
    hard_only: bool = False,
    domains: list[str] | None = None,
    limit: int = 0,
    sleep_s: float = 0.25,
) -> dict:
    """Pull SAT R&W items from the public EQB into the corpus. Idempotent."""
    have = known_external_ids(conn)
    batch = f"eqb-{datetime.now(UTC).strftime('%Y%m%d')}"
    stats = {
        "listed": 0,
        "skipped_known": 0,
        "fetched": 0,
        "added": 0,
        "duplicates": 0,
        "invalid": 0,
        "failed": 0,
    }

    metas = list_questions(domains)
    stats["listed"] = len(metas)
    todo = []
    for m in metas:
        ext = str(m.get("external_id") or "")
        if not ext or ext in have:
            stats["skipped_known"] += 1
            continue
        if hard_only and str(m.get("difficulty", "")).upper() != "H":
            continue
        todo.append(m)
    if limit:
        todo = todo[:limit]

    print(
        f"eqb: {stats['listed']} listed, {len(todo)} to fetch "
        f"(batch {batch}, hard_only={hard_only})"
    )
    for i, m in enumerate(todo, 1):
        detail = fetch_question(str(m["external_id"]))
        if detail is None:
            stats["failed"] += 1
            continue
        stats["fetched"] += 1
        row = _normalize(detail, m)
        if row is None:
            stats["invalid"] += 1
            continue
        row["_legacy"] = legacy_text(detail)
        outcome = insert_qbank_row(conn, row, batch)
        stats[outcome] = stats.get(outcome, 0) + 1
        if i % 50 == 0:
            # Deliberate checkpoint inside the caller's transaction: this loop
            # spans thousands of network round trips, and the batch is
            # documented as resumable. Losing an hour of fetching to one
            # timeout is a worse failure than a partial batch, which the
            # external_id skip makes harmless on the next run.
            conn.commit()
            print(f"  {i}/{len(todo)} … {stats}")
        time.sleep(sleep_s)
    return stats


def _visual_query(hint: bool) -> str:
    sql = (
        "SELECT id,source_question_number,provenance_json,passage,stem,choices_json,correct_letter"
        " FROM questions"
        " WHERE source='college_board_question_bank' AND active=1"
        " AND visuals_json IN ('[]','','null')"
    )
    if hint:
        sql += (
            " AND (stem LIKE '%graph%' OR stem LIKE '%figure%' OR stem LIKE '%diagram%'"
            " OR stem LIKE '%table%' OR stem LIKE '%chart%' OR stem LIKE '%scatterplot%'"
            " OR stem LIKE '%map%' OR stem LIKE '%illustration%' OR stem LIKE '%plot%')"
        )
    return sql + " ORDER BY id"


def _missing_visual_files(conn) -> int:
    missing = 0
    for row in conn.execute(
        "SELECT images_json, visuals_json FROM questions"
        " WHERE source='college_board_question_bank' AND active=1"
    ).fetchall():
        seen: set[str] = set()
        for blob in (row["images_json"] or "[]", row["visuals_json"] or "[]"):
            try:
                refs = json.loads(blob) if blob else []
            except (ValueError, TypeError):
                continue
            for ref in refs or []:
                filename = ref if isinstance(ref, str) else (ref or {}).get("file", "")
                if filename and filename not in seen:
                    seen.add(filename)
                    if not (config.IMAGES_DIR / filename).exists():
                        missing += 1
    return missing


def _fetch_visual_candidate(row, audit_only):
    try:
        external_id = (
            json.loads(row["provenance_json"] or "{}").get("external_id")
            or row["source_question_number"]
        )
    except json.JSONDecodeError:
        external_id = row["source_question_number"]
    if not external_id:
        return None
    detail = fetch_question(str(external_id))
    if detail is None:
        return None
    source = f"{detail.get('stem') or ''} {detail.get('stimulus') or ''}"
    had_markup = has_visual_markup(source)
    if not had_markup:
        return False, None
    meta = {"external_id": str(external_id)}
    assets = {}
    candidate = _normalize(detail, meta, audit_only=True, assets=assets)
    if candidate:
        candidate["_legacy"] = legacy_text(detail)
    if not candidate or not _matches_source(row, candidate):
        return True, None
    if not audit_only:
        chart.publish(assets, FIGURE_DIR)
    return True, candidate


def legacy_text(detail):
    return _clean_html(detail.get("stimulus")), _clean_html(detail.get("stem"))


def _source_texts(row):
    texts = {(row["passage"], row["stem"])}
    for key in ("_legacy", "_raw"):
        if key in row:
            texts.add(row[key])
    return texts


def _matches_source(existing, candidate):
    def normalized(pair):
        return tuple(" ".join(value.split()) for value in pair)

    if normalized((existing["passage"], existing["stem"])) not in {
        normalized(pair) for pair in _source_texts(candidate)
    }:
        return False
    choices = json.loads(existing["choices_json"])
    if not choices:
        return not existing["correct_letter"] or existing["correct_letter"] == candidate["correct"]
    return existing["correct_letter"] == candidate["correct"] and [
        c["text"] for c in candidate["choices"]
    ] == [c.get("text") if isinstance(c, dict) else c for c in choices]


def _prior_question(conn, row, fp):
    match = match_question(conn, row, fp)
    if match or not (row.get("visuals") or "_raw" in row):
        return match
    # Pre-visual imports and Bluebook stored text fingerprints. Never merge
    # two bank records with distinct visuals solely because prose matches.
    for passage, stem in sorted(_source_texts(row)):
        legacy = fpmod.fingerprint(passage, stem, [c["text"] for c in row["choices"]])
        old = match_question(conn, {**row, "passage": passage, "stem": stem}, legacy)
        if old and (
            old["source"] != "college_board_question_bank"
            or old["visuals_json"] == "[]"
            or old["fingerprint"] == legacy
        ):
            return old
    return None


def _checkpoint_backfill(conn, index: int, total: int, stats: dict, label: str) -> None:
    if label != "audit" and index % 50 == 0:
        conn.commit()
        print(f"  {label} {index}/{total} … {stats}")


def _process_visual_candidate(
    conn, row, index: int, total: int, stats: dict, options: tuple[float, bool]
) -> None:
    sleep_s, audit_only = options
    stats["candidate"] += 1
    result = _fetch_visual_candidate(row, audit_only)
    if result is None:
        stats["failed"] += 1
        return
    stats["fetched"] += 1
    had_markup, candidate = result
    visuals = candidate["visuals"] if candidate else []
    images = candidate["images"] if candidate else []
    if not visuals:
        stats["still_empty"] += 1
        if had_markup:
            stats["unsupported_markup"] += 1
    else:
        stats["now_visuals"] += 1
        stats["now_images"] += len(images)
        stats["now_tables"] += sum(1 for visual in visuals if visual.get("kind") == "table")
    if audit_only:
        _checkpoint_backfill(conn, index, total, stats, "audit")
        time.sleep(sleep_s)
        return
    if not candidate:
        _checkpoint_backfill(conn, index, total, stats, "backfill")
        time.sleep(sleep_s)
        return
    conn.execute(
        "UPDATE questions SET images_json=?, visuals_json=?, passage=?,stem=? WHERE id=?",
        (
            json.dumps(images),
            json.dumps(visuals),
            candidate["passage"],
            candidate["stem"],
            row["id"],
        ),
    )
    _checkpoint_backfill(conn, index, total, stats, "backfill")
    time.sleep(sleep_s)


def backfill_visuals(
    conn, hint: bool = True, limit: int = 0, sleep_s: float = 0.25, audit_only: bool = False
) -> dict:
    """Re-fetch bank questions whose visuals (figures/tables) were dropped at
    ingest time and attach them.

    The original EQB ingest stripped all markup from stimulus/stem without
    saving the inline visuals, so graph/diagram/table questions stored empty
    images_json and visuals_json. This exists solely to repair those rows:
    matching is by stored external_id, visuals are re-extracted from the live
    record, and only rows that gain visuals are updated.

    `hint` limits the sweep to rows whose stem cites a visual. Returns a stats
    dict; updates are committed incrementally so the sweep is resumable. With
    `audit_only`, no rows are written — the sweep reports what WOULD change,
    which is the acceptance-criteria audit for issue #46.
    """
    rows = conn.execute(_visual_query(hint)).fetchall()
    if limit:
        rows = rows[:limit]
    stats = {
        "candidate": 0,
        "fetched": 0,
        "failed": 0,
        "now_visuals": 0,
        "now_images": 0,
        "now_tables": 0,
        "still_empty": 0,
        "unsupported_markup": 0,
        "missing_files": 0,
    }
    stats["missing_files"] = _missing_visual_files(conn)
    for index, row in enumerate(rows, 1):
        _process_visual_candidate(conn, row, index, len(rows), stats, (sleep_s, audit_only))
    if not audit_only:
        conn.commit()
    return stats


#: Backward-compatible alias: figure-only backfill is now the visual sweep.
def backfill_figures(
    conn, figure_hint: bool = True, limit: int = 0, sleep_s: float = 0.25, **kwargs
) -> dict:
    """Legacy name for `backfill_visuals` (issue #46 unified the sweep)."""
    return backfill_visuals(conn, hint=figure_hint, limit=limit, sleep_s=sleep_s, **kwargs)


if __name__ == "__main__":
    from ..db import db_context

    with db_context() as _conn:
        print(fetch_qbank(_conn))
