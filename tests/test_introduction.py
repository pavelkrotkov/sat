from collections import Counter

from conftest import add_attempt, add_question

from satprep import cli, config, profiles
from satprep.db import db_context
from satprep.training.introduction import plan_introduction


def item(conn, domain, marker, *, pool="fresh_training", **kwargs):
    qid = add_question(conn, stem=f"{domain} {marker}", pool=pool, **kwargs)
    conn.execute("UPDATE questions SET official_domain=? WHERE id=?", (domain, qid))
    return qid


def test_new_learner_gets_balanced_repeatable_blocks(db, tmp_path):
    conn, _ = db
    labels = {}
    for domain in config.OFFICIAL_DOMAINS:
        for i, difficulty in enumerate(["easy", "medium", "", "hard"] * 5):
            labels[item(conn, domain, i, difficulty=difficulty)] = (domain, difficulty)

    ids = plan_introduction(conn, tmp_path, seed="first").question_ids
    assert len(ids) == len(set(ids)) == 24
    assert Counter(labels[i] for i in ids) == {
        (domain, level): 3 for domain in config.OFFICIAL_DOMAINS for level in ("easy", "medium")
    }
    for start in range(0, 24, 8):
        assert Counter(labels[i][0] for i in ids[start : start + 8]) == dict.fromkeys(
            config.OFFICIAL_DOMAINS, 2
        )
    conn.execute("PRAGMA reverse_unordered_selects=ON")
    assert plan_introduction(conn, tmp_path, seed="first").question_ids == ids
    assert plan_introduction(conn, tmp_path, seed="second").question_ids != ids
    assert not conn.execute("SELECT 1 FROM sessions").fetchone()


def test_shortage_never_relaxes_eligibility_and_restored_image_unlocks_plan(db, tmp_path):
    conn, _ = db
    domain, *others = config.OFFICIAL_DOMAINS
    eligible = {item(conn, d, i) for d in others for i in range(6)}
    eligible.update(item(conn, domain, i) for i in range(5))
    eligible.add(item(conn, domain, "chart", images=["chart.png"]))
    item(conn, "", "unclassified")
    item(conn, domain, "protected", pool="protected_benchmark")
    item(conn, domain, "history", pool="historical", source="bluebook_test")
    item(conn, domain, "missing choices", choices=())
    item(conn, domain, "missing key", correct="")
    add_attempt(conn, item(conn, domain, "attempted"), False, mode="targeted_drill")
    conn.execute("UPDATE questions SET active=0 WHERE id=?", (item(conn, domain, "inactive"),))
    conn.execute("UPDATE questions SET seen_benchmark=1 WHERE id=?", (item(conn, domain, "seen"),))

    plan = plan_introduction(conn, tmp_path)
    assert plan.shortages == {domain: 5}
    assert not plan.question_ids
    assert plan.practice_available
    (tmp_path / "chart.png").write_bytes(b"synthetic")
    assert set(plan_introduction(conn, tmp_path).question_ids) == eligible
    assert not conn.execute("SELECT 1 FROM questions WHERE difficulty != ''").fetchone()
    assert not conn.execute("SELECT 1 FROM sessions").fetchone()


def test_preview_reports_shortages_and_only_offers_available_practice(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    workspace = profiles.create_profile("Learner")
    command = ["profile", "introduction", workspace.profile_id]
    cli.main(command)
    empty = capsys.readouterr().out
    assert "profile drill" not in empty
    assert "init" in empty
    with db_context(workspace.db_path) as conn:
        item(conn, config.OFFICIAL_DOMAINS[0], "available")
    cli.main(command)
    output = capsys.readouterr().out
    assert f"satprep profile drill {workspace.profile_id}" in output
    assert "refresh" in output
    for domain, count in zip(config.OFFICIAL_DOMAINS, [1, 0, 0, 0], strict=True):
        assert f"{domain}: {count} available, 6 required" in output
    with db_context(workspace.db_path) as conn:
        assert not conn.execute("SELECT 1 FROM sessions").fetchone()


def test_shortage_offers_ordinary_practice_with_only_review_items(db, tmp_path):
    conn, _ = db
    domain = config.OFFICIAL_DOMAINS[0]
    item(conn, domain, "reserved", pool="protected_benchmark")
    item(conn, domain, "missing", images=["missing.png"])
    assert not plan_introduction(conn, tmp_path).practice_available
    history = item(conn, domain, "history", pool="historical", source="bluebook_test")
    assert plan_introduction(conn, tmp_path).practice_available
    conn.execute("UPDATE questions SET active=0 WHERE id=?", (history,))
    add_attempt(conn, item(conn, domain, "prior"), False, mode="targeted_drill")
    plan = plan_introduction(conn, tmp_path)
    assert plan.practice_available
    assert plan.shortages[domain] == 0
