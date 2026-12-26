import argparse
import json
from pathlib import Path

import pytest
from conftest import add_question

from satprep.corpus.archive import export_corpus, restore_corpus
from satprep.db import connect, db_context


def _restore(db_file, archive):
    """Restore into a fresh database, committing as db_context would."""
    conn = connect(str(db_file))
    try:
        stats = restore_corpus(conn, archive)
        conn.commit()
        return stats
    finally:
        conn.close()


def test_round_trip_preserves_content_and_tags(db, tmp_path):
    conn, _path = db
    qid = add_question(
        conn,
        passage="Passage one",
        stem="Stem?",
        choices=["a", "b", "c", "d"],
        correct="B",
        source="bluebook_test",
        pool="historical",
        difficulty="hard",
        skill="Inferences",
        tags=("qualifier_strength",),
    )
    conn.execute(
        "UPDATE questions SET images_json='[\"artifacts/images/fig.svg\"]' WHERE id=?", (qid,)
    )
    conn.commit()
    out = Path(tmp_path) / "corpus.jsonl"
    export_corpus(conn, out)
    lines = [json.loads(line) for line in out.read_text().splitlines()]
    assert len(lines) == 1
    rec = lines[0]
    assert rec["correct_letter"] == "B"
    assert rec["tags"] == [{"tag": "qualifier_strength", "origin": "rule"}]
    assert rec["images"] == ["artifacts/images/fig.svg"]

    # restore into a brand-new database
    fresh = Path(tmp_path) / "fresh.db"
    stats = _restore(fresh, out)
    assert stats["restored"] == 1 and stats["duplicates"] == 0
    c2 = connect(str(fresh))
    row = c2.execute("SELECT * FROM questions").fetchone()
    assert row["fingerprint"] == rec["fingerprint"]
    assert row["pool"] == "historical"  # not re-split as if unseen
    assert json.loads(row["choices_json"])[1]["text"] == "b"
    tags = {(r["tag"], r["origin"]) for r in c2.execute("SELECT tag, origin FROM question_tags")}
    c2.close()
    assert ("qualifier_strength", "rule") in tags


def test_restore_is_idempotent(db, tmp_path):
    conn, _path = db
    add_question(conn)
    conn.commit()
    out = Path(tmp_path) / "corpus.jsonl"
    export_corpus(conn, out)
    fresh = Path(tmp_path) / "fresh.db"
    s1 = _restore(fresh, out)
    s2 = _restore(fresh, out)
    assert s1["restored"] == 1
    assert s2["restored"] == 0 and s2["duplicates"] == 1
    c2 = connect(str(fresh))
    n = c2.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
    c2.close()
    assert n == 1


def test_export_excludes_training_state(db, tmp_path):
    """The archive is content-only: attempts/sessions never appear."""
    conn, _path = db
    add_question(conn)
    conn.commit()
    out = Path(tmp_path) / "corpus.jsonl"
    export_corpus(conn, out)
    text = out.read_text()
    assert "attempts" not in text and "due_at" not in text


def test_suppressed_tag_survives_round_trip(db, tmp_path):
    """Codex P2: removing a rule tag must stay removed after restore + retag."""
    conn, _path = db
    add_question(conn, tags=("qualifier_strength",))
    from satprep.corpus.ingest import utc_now

    conn.execute(
        "INSERT OR REPLACE INTO question_tags (question_id, tag, origin, created_at) VALUES (?,?,'suppressed',?)",
        (1, "qualifier_strength", utc_now()),
    )
    conn.commit()
    out = Path(tmp_path) / "c.jsonl"
    export_corpus(conn, out)
    fresh = Path(tmp_path) / "f.db"
    _restore(fresh, out)
    # simulate a full tagging run: rule re-insert is ignored by tombstone
    c2 = connect(str(fresh))
    c2.execute(
        "INSERT OR IGNORE INTO question_tags (question_id, tag, origin, created_at) VALUES (1,'qualifier_strength','rule','')"
    )
    rows = [(r["tag"], r["origin"]) for r in c2.execute("SELECT tag, origin FROM question_tags")]
    c2.close()
    assert ("qualifier_strength", "suppressed") in rows
    assert ("qualifier_strength", "rule") not in rows


def test_export_refuses_to_clobber_archive_from_missing_db(db, tmp_path, monkeypatch):
    """export_corpus now receives an open connection, so it cannot tell a
    missing database from an empty one - it raises RuntimeError either way.
    The friendlier "run satprep restore" message lives in the CLI, which
    still has the path."""
    import pytest

    from satprep import cli, config

    out = Path(tmp_path) / "keep.jsonl"
    out.write_text('{"_v": 1}\n')

    with pytest.raises(RuntimeError):
        export_corpus(connect(tmp_path / "nonexistent.db"), out)
    assert out.read_text() == '{"_v": 1}\n'  # archive untouched

    monkeypatch.setattr(config, "DB_PATH", tmp_path / "also-missing.db")
    with pytest.raises(SystemExit, match="satprep restore"):
        cli.cmd_export(argparse.Namespace(out=None))


def test_export_refuses_empty_live_corpus_over_nonempty_archive(db, tmp_path):
    conn, _path = db
    out = Path(tmp_path) / "existing.jsonl"
    out.write_text('{"_v": 1}\n')
    import pytest

    with pytest.raises(RuntimeError):
        export_corpus(conn, out)  # live corpus empty here
    assert out.read_text() == '{"_v": 1}\n'


def test_restore_rejects_unsupported_version(db, tmp_path):
    conn, _path = db
    add_question(conn)
    conn.commit()
    out = Path(tmp_path) / "future.jsonl"
    lines = export_corpus(conn, out).read_text().splitlines()
    rec = json.loads(lines[0])
    rec["_v"] = 99
    future = Path(tmp_path) / "future.jsonl"
    future.write_text(json.dumps(rec) + "\n")
    import pytest

    with pytest.raises(ValueError, match="unsupported"):
        _restore(Path(tmp_path) / "x.db", future)


def test_export_with_custom_out_still_requires_a_database(tmp_path, monkeypatch):
    """Regression: the guard was `not args.out and not DB_PATH.exists()`, so
    the documented `satprep export --out path.jsonl` form skipped it entirely.
    db_context then created an empty database and the command reported a
    successful export of nothing."""
    import pytest

    from satprep import cli, config

    monkeypatch.setattr(config, "DB_PATH", tmp_path / "missing.db")
    out = Path(tmp_path) / "custom.jsonl"

    with pytest.raises(SystemExit, match="satprep restore"):
        cli.cmd_export(argparse.Namespace(out=str(out)))

    assert not out.exists()
    assert not (tmp_path / "missing.db").exists()  # no empty database created


def test_restore_validates_the_archive_before_creating_a_database(tmp_path, monkeypatch):
    """Regression: db_context created the database before restore_corpus
    checked the archive, so a mistyped path left an empty database behind -
    which then satisfied cmd_export's missing-database guard."""
    import pytest

    from satprep import cli, config

    db_file = tmp_path / "new.db"
    monkeypatch.setattr(config, "DB_PATH", db_file)

    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    exports = tmp_path / "exports"
    exports.mkdir()
    (exports / "corpus-v1.jsonl").write_text('{"_v":1,"fingerprint":"old","correct_letter":"A"}')
    missing = exports / "typo.jsonl"
    with pytest.raises(SystemExit, match=r"No archive at .*typo\.jsonl"):
        cli.cmd_restore(argparse.Namespace(file=str(missing)))

    assert not db_file.exists()
    with pytest.raises(FileNotFoundError, match=r"typo\.jsonl"):
        _restore(db_file, missing)


def test_restore_default_precedence_and_invalid_counts(db, tmp_path, monkeypatch):
    from satprep import config

    conn, _ = db
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    exports = tmp_path / "exports"
    exports.mkdir()
    (exports / "corpus-v1.jsonl").write_text('{"_v":1,"fingerprint":"old","correct_letter":"A"}')
    current = exports / "corpus-v2.jsonl"
    current.write_text('\n{"_v":2,"fingerprint":"new","correct_letter":"B"}\nnull\n{"_v":2}')
    assert restore_corpus(conn) == {"lines": 3, "restored": 1, "duplicates": 0, "invalid": 2}
    assert conn.execute("SELECT fingerprint FROM questions").fetchone()[0] == "new"
    current.unlink()
    assert restore_corpus(conn)["restored"] == 1


@pytest.mark.parametrize(
    ("last", "error"), [("{", "malformed JSON"), ('{"_v":99}', "v99 unsupported")]
)
def test_restore_rolls_back_late_error(tmp_path, last, error):
    path = tmp_path / "existing.db"
    with db_context(path) as conn:
        qid = add_question(conn)
    archive = tmp_path / "mixed.jsonl"
    archive.write_text('{"_v":2,"fingerprint":"new","correct_letter":"A"}\n\n' + last)
    with pytest.raises(ValueError, match=rf"mixed\.jsonl:3: .*{error}"), db_context(path) as conn:
        restore_corpus(conn, archive)
    with db_context(path) as conn:
        assert [row[0] for row in conn.execute("SELECT id FROM questions")] == [qid]


def test_auto_export_publishes_only_committed_state(db, tmp_path, monkeypatch):
    """The archive is the only copy of question content, so it must never
    hold rows the database later rolls back."""
    import pytest

    from satprep import cli

    _conn, path = db
    out = Path(tmp_path) / "corpus.jsonl"
    monkeypatch.setattr(cli, "_auto_export", lambda c: (c.commit(), export_corpus(c, out))[1])

    with pytest.raises(RuntimeError, match="later failure"), db_context(path) as tx:
        add_question(tx, passage="committed", stem="s?", choices=["a", "b", "c", "d"])
        cli._auto_export(tx)
        add_question(tx, passage="rolled back", stem="r?", choices=["a", "b", "c", "d"])
        raise RuntimeError("later failure")

    archived = [json.loads(line) for line in out.read_text().splitlines()]
    assert [r["passage"] for r in archived] == ["committed"]


def test_restore_rebuilds_without_raw_sources_or_network(tmp_path, monkeypatch):
    """The invariant the corpus/training split makes structural: question
    content is rebuildable from the archive alone. No outputs/, no
    artifacts/, no imports/, no network."""
    from satprep import config
    from satprep.corpus import tags as tagmod

    source = tmp_path / "source.db"
    with db_context(source) as conn:
        for i in range(3):
            add_question(
                conn,
                passage=f"passage {i}",
                stem=f"stem {i}?",
                choices=[f"q{i}{c}" for c in "abcd"],
                correct="C",
                source="bluebook_test",
                pool="historical",
                difficulty="hard",
                skill="Inferences",
                tags=("qualifier_strength",),
            )
        archive = export_corpus(conn, tmp_path / "corpus.jsonl")

    # every raw source now points somewhere empty
    monkeypatch.setattr(config, "BLUEBOOK_JSON", tmp_path / "gone.json")
    monkeypatch.setattr(config, "SNAPSHOT_DIR", tmp_path / "gone-html")
    monkeypatch.setattr(config, "IMPORT_DIR", tmp_path / "gone-imports")

    rebuilt = tmp_path / "rebuilt.db"
    with db_context(rebuilt) as conn:
        stats = restore_corpus(conn, archive)

    assert stats["restored"] == 3
    with db_context(rebuilt) as conn:
        assert conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 3
        row = conn.execute(
            "SELECT difficulty, official_skill, pool FROM questions LIMIT 1"
        ).fetchone()
        assert (row["difficulty"], row["official_skill"], row["pool"]) == (
            "hard",
            "Inferences",
            "historical",
        )
        qid = conn.execute("SELECT id FROM questions LIMIT 1").fetchone()["id"]
        assert tagmod.effective_tags(conn, qid) == ["qualifier_strength"]

        # training state is deliberately NOT in the archive
        assert conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0


def test_archive_preserves_bluebook_occurrences(db, tmp_path):
    """T4: bluebook_occurrences (source UID + placement) survive an
    export/restore round trip, including deduplicated occurrences."""
    conn, _ = db
    qid = add_question(
        conn,
        passage="P",
        stem="Q?",
        choices=["a", "b"],
        correct="A",
        source="bluebook_test",
        pool="historical",
    )
    occs = [
        (f"uid-{qid}-1", "SAT Practice Test 4", "Module 1", "1", "fp1"),
        (f"uid-{qid}-2", "SAT Practice Test 4", "Module 1", "2", "fp2"),
    ]
    for uid, test, mod, qn, fp in occs:
        conn.execute(
            """INSERT INTO bluebook_occurrences
                 (bluebook_uid, test_name, module, question_number, subject,
                  fingerprint, question_id, answer_status, scraped_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (uid, test, mod, qn, "Reading and Writing", fp, qid, "Correct", "2026-01-01"),
        )
    conn.commit()
    out = Path(tmp_path) / "corpus.jsonl"
    export_corpus(conn, out)
    line = json.loads(out.read_text().splitlines()[0])
    assert len(line["occurrences"]) == 2

    fresh = Path(tmp_path) / "fresh.db"
    _restore(fresh, out)
    c2 = connect(str(fresh))
    restored = c2.execute(
        "SELECT bluebook_uid, question_id, fingerprint FROM bluebook_occurrences ORDER BY bluebook_uid"
    ).fetchall()
    c2.close()
    assert len(restored) == 2
    assert {r["bluebook_uid"] for r in restored} == {o[0] for o in occs}
    assert all(r["question_id"] is not None for r in restored)
