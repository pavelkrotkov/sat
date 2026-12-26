"""Match normalized imports without conflating different sets of answers."""

import json
import sqlite3

from . import fingerprint as fpmod


def _external_qbank_row(conn, external_id: str) -> sqlite3.Row | None:
    if not external_id:
        return None
    return conn.execute(
        """SELECT * FROM questions
          WHERE active=1
            AND source='college_board_question_bank'
            AND json_valid(provenance_json)
            AND json_extract(provenance_json, '$.external_id')=?
          ORDER BY id DESC""",
        (external_id,),
    ).fetchone()


def _unique_text_match(conn, incoming: dict, fp: str) -> sqlite3.Row | None:
    # Missing options cannot disambiguate two complete questions.
    passage, stem = incoming["passage"], incoming["stem"]
    loose = fpmod.fingerprint_loose(passage, stem)
    match = None
    for row in conn.execute(
        """SELECT * FROM questions WHERE active=1
           AND (? OR choices_json='[]' OR fingerprint=? OR (passage=? AND stem=?))""",
        (not incoming["choices"], fpmod.fingerprint(passage, stem, []), passage, stem),
    ):
        if fpmod.fingerprint_loose(row["passage"], row["stem"]) != loose:
            continue
        if incoming["choices"] and row["choices_json"] != "[]":
            # Earlier enrichments kept the original key; compare actual options.
            texts = [c["text"] for c in json.loads(row["choices_json"])]
            if fpmod.fingerprint(row["passage"], row["stem"], texts) == fp:
                return row
            continue
        if match is not None:
            return None
        match = row
    return match


def storage_key(conn, fp: str) -> str:
    # Fingerprints are globally unique, even for immutable inactive rows.
    key = fp
    while prior := conn.execute(
        "SELECT id FROM questions WHERE fingerprint=? AND active=0", (key,)
    ).fetchone():
        key = f"{fp}:{prior['id']}"
    return key


def match_question(conn, row: dict, fp: str) -> sqlite3.Row | None:
    existing = conn.execute(
        "SELECT * FROM questions WHERE fingerprint=? AND active=1", (storage_key(conn, fp),)
    ).fetchone()
    if existing:
        return existing
    external = _external_qbank_row(conn, row.get("ext_id", ""))
    if external:
        return external
    return _unique_text_match(conn, row, fp)
