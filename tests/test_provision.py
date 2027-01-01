import json

import pytest

from satprep import config
from satprep.corpus.clean_bank import build_bank
from satprep.corpus.fingerprint import pool_for_fingerprint
from satprep.corpus.ingest import ingest_bluebook
from satprep.db import db_context
from satprep.profiles import create_profile
from satprep.provision import provision, readiness
from satprep.training.sampler import select_drill
from satprep.training.sessions import create_session, submit_answer

DOMAIN = "Information and Ideas"


@pytest.fixture
def bank(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    source = tmp_path / "source.json"
    destination = tmp_path / "bank.json"
    image = tmp_path / "toy.svg"
    image.write_text('<svg xmlns="http://www.w3.org/2000/svg"><circle r="4"/></svg>')
    rows = [
        dict(
            domain=DOMAIN,
            skill="Inferences",
            passage="Toy",
            stem=f"Toy {i}?",
            choices=["yes", "no"],
            correct="A",
            ext_id=f"toy-{i}",
        )
        for i in (0, 1, 7, 8)
    ]
    rows[0]["visuals"] = [{"kind": "image", "file": image.name}]
    source.write_text(json.dumps(rows))
    build_bank(source, destination)
    return destination


def _benchmarks(workspace):
    with db_context(workspace.db_path) as conn:
        items = select_drill(conn, "fresh_benchmark", count=10, seed="all")["items"]
        stems = dict(conn.execute("SELECT id,stem FROM questions"))
        return {stems[item["question_id"]] for item in items}


def test_independent_benchmarks_across_refresh(bank):
    a, b = create_profile("A"), create_profile("B")
    for workspace, stem in ((a, "Toy 7?"), (b, "Toy 8?")):
        counts = provision(workspace.profile_id, bank)
        assert counts[DOMAIN] == {"fresh_training": 2, "protected_benchmark": 2}
        assert _benchmarks(workspace) == {"Toy 7?", "Toy 8?"}
        with db_context(workspace.db_path) as conn:
            plan = create_session(conn, "fresh_benchmark", count=2, seed="both")
            qid = next(q["id"] for q in plan["questions"] if q["stem"] == stem)
            submit_answer(conn, plan["plan"]["session_id"], qid, "A", 2, 300)
    for _ in range(2):
        for workspace in (a, b):
            counts = provision(workspace.profile_id, bank, refresh=True)
            assert counts[DOMAIN] == {"fresh_training": 2, "protected_benchmark": 1}
        assert _benchmarks(a) == {"Toy 8?"}
        assert _benchmarks(b) == {"Toy 7?"}


def test_initial_inventory_and_retirement(bank):
    a = create_profile("A")
    with pytest.raises(ValueError, match="init"):
        provision(a.profile_id, bank, refresh=True)
    provision(a.profile_id, bank)
    with pytest.raises(ValueError, match="refresh"):
        provision(a.profile_id, bank)
    with db_context(a.db_path) as conn:
        for table in (
            "attempts",
            "sessions",
            "bluebook_occurrences",
            "weakness_cache",
            "report_runs",
            "student_error_tags",
        ):
            assert not conn.execute(f"SELECT 1 FROM {table}").fetchone()
        assert not conn.execute(
            "SELECT 1 FROM question_state WHERE due_at IS NOT NULL OR times_seen>0"
        ).fetchone()
        for fp, pool in conn.execute("SELECT fingerprint,pool FROM questions"):
            assert pool == pool_for_fingerprint(fp)
        conn.execute("UPDATE questions SET active=0 WHERE stem='Toy 7?'")
        images = a.root / "images"
        next(images.iterdir()).unlink()
        assert readiness(conn, images)[DOMAIN]["fresh_training"] == 1
    assert provision(a.profile_id, bank, refresh=True)[DOMAIN]["fresh_training"] == 2
    assert _benchmarks(a) == {"Toy 8?"}


@pytest.mark.parametrize("history_first", [True, False])
def test_history_matches_only_one_profile(bank, tmp_path, monkeypatch, history_first):
    a, b = create_profile("A"), create_profile("B")
    provision(b.profile_id, bank)
    snapshot = tmp_path / "toy.html"
    snapshot.write_text('<div class="question-panel"><div>Toy</div><div>Toy 7?</div></div>')
    history = tmp_path / "toy.json"
    history.write_text(
        json.dumps(
            [
                dict(
                    uid="toy",
                    subject_bucket=config.SUBJECT,
                    test_name="Toy",
                    html_snapshot_path=str(snapshot),
                    correct_answer="A",
                    answer_status="Correct",
                )
            ]
        )
    )
    monkeypatch.setattr(config, "BLUEBOOK_JSON", history)
    if history_first:
        with db_context(a.db_path) as conn:
            ingest_bluebook(conn)
    provision(a.profile_id, bank)
    with db_context(a.db_path) as conn:
        ingest_bluebook(conn)
        ingest_bluebook(conn)
    provision(a.profile_id, bank, refresh=True)
    with db_context(a.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM questions").fetchone()[0] == 4
        (attempt,) = conn.execute(
            "SELECT q.pool, q.stem FROM questions q JOIN attempts a ON q.id=a.question_id"
        )
        assert tuple(attempt) == ("historical", "Toy 7?")
    assert _benchmarks(a) == {"Toy 8?"}
    assert _benchmarks(b) == {"Toy 7?", "Toy 8?"}


def test_invalid_bank_never_publishes_questions(bank):
    a = create_profile("A")
    original = bank.read_bytes()
    for data in (b"[]", original.replace(b"Toy 7?", b"Toy 5?")):
        bank.write_bytes(data)
        with pytest.raises(ValueError, match="Rebuild"):
            provision(a.profile_id, bank)
        with db_context(a.db_path) as conn:
            assert not conn.execute("SELECT 1 FROM questions").fetchone()
        assert not list((a.root / "images").iterdir())
    bank.write_bytes(original)
    (a.root / "images").rmdir()
    with pytest.raises(ValueError, match="images"):
        provision(a.profile_id, bank)
    with db_context(a.db_path) as conn:
        assert not conn.execute("SELECT 1 FROM questions").fetchone()
