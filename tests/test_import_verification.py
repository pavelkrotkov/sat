"""Source verification on import, using only synthetic records."""

import csv
import json

import pytest
from bs4 import BeautifulSoup
from PIL import Image

from satprep.corpus import qbank_fetch as qb
from satprep.corpus.clean_bank import build_bank, read_bank
from satprep.corpus.ingest import ingest_qbank
from tests.test_clean_bank import ROW
from tests.test_qbank_fetch import DETAIL, META, SVG

TABLE = """<figure><table><caption>Test data</caption><tr><th scope="col">cm<sup>2</sup></th>
<th scope="col">H<sub>2</sub>O</th></tr>
<tr><td><span aria-hidden="true">−5</span><span class="sr-only">negative five</span></td>
<td>10</td></tr></table></figure>"""
CHART = """<figure><svg viewbox="0 0 120 100"><text x="-9" y="30" font-size="12">&lt;100</text>
<rect x="35" y="60" width="30" height="40" fill="black"/></svg>
<div class="sr-only">Long alternate description</div></figure>"""


@pytest.fixture
def figures(tmp_path, monkeypatch):
    directory = tmp_path / "images"
    monkeypatch.setattr(qb, "FIGURE_DIR", directory)
    return directory


def test_live_mixed_visuals_verified_before_publication(db, figures, monkeypatch):
    conn, _ = db
    monkeypatch.setattr(qb, "list_questions", lambda domains: [META])
    monkeypatch.setattr(
        qb, "fetch_question", lambda ext: dict(DETAIL, stimulus=TABLE + CHART + "Use the chart.")
    )
    assert qb.fetch_qbank(conn, sleep_s=0)["added"] == 1
    row = conn.execute("SELECT * FROM questions").fetchone()
    assert row["passage"] == "Use the chart."
    table, graph = json.loads(row["visuals_json"])
    assert graph["file"] == json.loads(row["images_json"])[0]
    assert [c.text for c in BeautifulSoup(table["html"], "html.parser").select("th,td")] == [
        "cm²",
        "H₂O",
        "−5",
        "10",
    ]
    with Image.open(figures / graph["file"]) as im:
        assert im.format == "PNG" and im.getpixel((0, 0)) == (255, 255, 255, 255)
        assert im.width > 210  # label starts left of the declared viewBox
    assert qb.fetch_qbank(conn, sleep_s=0)["skipped_known"] == 1


@pytest.mark.parametrize(
    "bad",
    [
        "<figure>not data</figure>",
        '<img src="https://example.org/figure">',
        "<table><tr><td></td></tr></table>",
        '<svg viewBox="0 0 30 40"></svg>',
        '<svg viewBox="0 0 40 40"><script>unsafe</script></svg>',
    ],
)
def test_incomplete_sets_leave_no_image_or_question(db, figures, monkeypatch, bad):
    conn, _ = db
    monkeypatch.setattr(qb, "list_questions", lambda domains: [META])
    monkeypatch.setattr(qb, "fetch_question", lambda ext: dict(DETAIL, stimulus=SVG + bad))
    assert qb.fetch_qbank(conn, sleep_s=0)["invalid"] == 1
    assert not figures.exists()
    assert not conn.execute("SELECT 1 FROM questions").fetchall()


def test_backfill_rejects_wrong_question_and_audit_writes_nothing(db, figures, monkeypatch):
    conn, _ = db
    qb.insert_qbank_row(conn, qb._normalize(DETAIL, META), "test")
    for change in ({"externalid": "other"}, {"stem": "Unrelated?"}, {"stimulus": "New passage"}):
        changed = {**DETAIL, **change}
        changed["stimulus"] += SVG
        monkeypatch.setattr(qb, "fetch_question", lambda ext, value=changed: value)
        assert qb.backfill_visuals(conn, hint=False, sleep_s=0)["now_visuals"] == 0
    monkeypatch.setattr(
        qb, "fetch_question", lambda ext: dict(DETAIL, stimulus=DETAIL["stimulus"] + SVG)
    )
    assert qb.backfill_visuals(conn, hint=False, audit_only=True, sleep_s=0)["now_visuals"] == 1
    assert not figures.exists()
    assert conn.execute("SELECT visuals_json FROM questions").fetchone()[0] == "[]"


def test_exports_share_verification(db, figures, tmp_path):
    conn, _ = db
    folder = tmp_path / "imports"
    folder.mkdir()
    (folder / "raw.ndjson").write_text(json.dumps(dict(DETAIL, stimulus=CHART + "Prompt.")))
    with (folder / "export.csv").open("w") as stream:
        writer = csv.writer(stream)
        writer.writerow(["id", "passage", "question", "choice1", "choice2", "correct"])
        for i, passage in enumerate((TABLE, "Missing")):
            writer.writerow([i, passage, "According to the table, which?", "One", "Two", "A"])
    stats = ingest_qbank(conn, folder)
    assert stats["added_fresh"] == 2 and stats["invalid"] == 1
    assert {
        json.loads(row[0])[0]["kind"] for row in conn.execute("SELECT visuals_json FROM questions")
    } == {"image", "table"}


def test_household_release_roundtrip(tmp_path):
    source, destination = tmp_path / "in.json", tmp_path / "bank.json"
    source.write_text(json.dumps([dict(ROW, passage=CHART + TABLE + "Example")]))
    build_bank(source, destination)
    row = read_bank(destination)["questions"][0]
    assert row["passage"] == "Example"
    assert [v["kind"] for v in row["visuals"]] == ["image", "table"]
    saved = destination.read_bytes()
    source.write_text(json.dumps([dict(ROW, stem="Based on the graph, which?")]))
    with pytest.raises(ValueError):
        build_bank(source, destination)
    assert destination.read_bytes() == saved


def test_same_words_different_cells_stay_distinct_across_paths(tmp_path, figures, db):
    source, destination = tmp_path / "in.json", tmp_path / "bank.json"
    records = [
        dict(ROW, ext_id=str(i), passage=TABLE.replace("−5", str(i)) + "Example") for i in (3, 7)
    ]
    source.write_text(json.dumps(records))
    build_bank(source, destination)
    bank = read_bank(destination)
    conn, _ = db
    for record in records:
        detail = dict(
            stimulus=record["passage"],
            stem=record["stem"],
            answerOptions=[{"content": x} for x in record["choices"]],
            correct_answer=["B"],
        )
        assert (
            qb.insert_qbank_row(
                conn, qb._normalize(detail, {"external_id": record["ext_id"]}), "live"
            )
            == "added"
        )
    identities = {r[0] for r in conn.execute("SELECT fingerprint FROM questions")}
    assert len(identities) == 2
    assert identities == {r["fingerprint"] for r in bank["questions"]}


def test_changed_source_cannot_attach_a_different_chart(db, figures):
    conn, _ = db
    qb.insert_qbank_row(conn, qb._normalize(DETAIL, META), "initial")
    changed = qb._normalize(dict(DETAIL, stimulus="A revised passage" + CHART), META)
    assert qb.insert_qbank_row(conn, changed, "repeat") == "invalid"
    assert conn.execute("SELECT visuals_json FROM questions").fetchone()[0] == "[]"


def test_string_options_and_multiple_blocks_survive_import(tmp_path, figures, db):
    conn, _ = db
    table = "<table><tr><td><p>12</p><p>34</p></td></tr></table>"
    file = tmp_path / "questions.json"
    file.write_text(
        json.dumps(
            {
                "stimulus": table,
                "question": "According to the table, which?",
                "answerOptions": ["X", "Y"],
                "correct_answer": ["A"],
            }
        )
    )
    assert ingest_qbank(conn, tmp_path)["added_fresh"] == 1
    html = json.loads(conn.execute("SELECT visuals_json FROM questions").fetchone()[0])[0]["html"]
    assert BeautifulSoup(html, "html.parser").td.text.split() == ["12", "34"]


def test_refuse_blank_or_invalid_structured_art(tmp_path):
    source, destination = tmp_path / "in.json", tmp_path / "bank.json"
    Image.new("RGB", (10, 10), "white").save(tmp_path / "empty.png")
    (tmp_path / "empty.svg").write_text('<svg width="8" height="8"></svg>')
    for visual in [
        {"kind": "image", "file": "empty.png"},
        {"kind": "image", "file": "empty.svg"},
        {"kind": "table", "html": '<table><tr><td colspan="1a">3</td></tr></table>'},
    ]:
        source.write_text(json.dumps([dict(ROW, visuals=[visual])]))
        with pytest.raises(ValueError):
            build_bank(source, destination)
        assert not destination.exists()


def test_normalized_output_roundtrips_through_package(tmp_path):
    detail = dict(DETAIL, stimulus=CHART + TABLE + "Example")
    row = qb._normalize(detail, META, tmp_path)
    source, destination = tmp_path / "in.json", tmp_path / "bank.json"
    source.write_text(json.dumps([row]))
    bank = build_bank(source, destination)
    packed = bank["questions"][0]
    assert packed["passage"] == "Example"
    assert packed["visuals"][0]["file"] in bank["assets"]
    assert packed["visuals"][1]["kind"] == "table"


def test_generic_visual_exports_preserve_aliases_and_lines(db, tmp_path, figures):
    conn, _ = db
    row = {
        "question_id": "a1",
        "passage": "One\n\nTwo",
        "question": "Which?",
        "answer_options": ["A", "B"],
        "answer_key": "B",
        "visuals": [{"kind": "table", "html": "<table><tr><td>Value</td></tr></table>"}],
    }
    (tmp_path / "generic.json").write_text(
        json.dumps([row, dict(row, question_id="b2", question="Second?", visuals=[])])
    )
    assert ingest_qbank(conn, tmp_path)["added_fresh"] == 2
    assert dict(conn.execute("SELECT source_question_number,passage FROM questions")) == {
        "a1": "One\n\nTwo",
        "b2": "One\n\nTwo",
    }


@pytest.mark.parametrize("missing_choices", [True, False])
def test_visual_question_never_reenters_fresh_pool_from_history(db, figures, missing_choices):
    conn, _ = db
    source = qb._normalize(dict(DETAIL, stimulus="Example" + TABLE), META)
    old = dict(source, visuals=[], images=[], ext_id="")
    assert qb.insert_qbank_row(conn, old, "history") == "added"
    conn.execute(
        "UPDATE questions SET source='bluebook_test',pool='historical',provenance_json='{}',fingerprint='historical'"
    )
    if missing_choices:
        conn.execute("UPDATE questions SET choices_json='[]'")
    assert qb.insert_qbank_row(conn, source, "new") == "duplicate"
    rows = conn.execute("SELECT pool,choices_json,visuals_json FROM questions").fetchall()
    assert len(rows) == 1 and rows[0][0] == "historical"
    assert json.loads(rows[0][1]) == source["choices"]
    assert json.loads(rows[0][2]) == source["visuals"]


def test_retired_visual_stays_retired_even_with_new_source_id(db, figures):
    from satprep.provision import _import_questions

    conn, _ = db
    source = qb._normalize(dict(DETAIL, stimulus="Example" + TABLE), META)
    qb.insert_qbank_row(conn, source, "retire")
    conn.execute("UPDATE questions SET active=0")
    row = conn.execute("SELECT fingerprint FROM questions").fetchone()
    _import_questions(
        conn,
        {
            "questions": [dict(source, ext_id="reissued", fingerprint=row[0], tags=[])],
            "checksum": "test",
        },
    )
    assert not conn.execute("SELECT id FROM questions WHERE active=1").fetchall()


def test_bad_key_and_missing_visual_across_lines_are_invalid(db, tmp_path, figures):
    conn, _ = db
    rows = [
        dict(ROW, stem="According to\nthe table, which?"),
        dict(ROW, correct="D", visuals=[{"kind": "table", "html": TABLE}]),
    ]
    (tmp_path / "invalid.json").write_text(json.dumps(rows))
    assert ingest_qbank(conn, tmp_path)["invalid"] == 2


def test_invisible_asset_outside_original_viewport_is_rejected(tmp_path):
    (tmp_path / "bad.svg").write_text(
        '<svg viewBox="0 0 10 10"><circle cx="15" cy="15" r="1"/></svg>'
    )
    source = tmp_path / "input.json"
    source.write_text(json.dumps([dict(ROW, visuals=[{"kind": "image", "file": "bad.svg"}])]))
    with pytest.raises(ValueError):
        build_bank(source, tmp_path / "release.json")


def test_html_wrapping_preserves_paragraphs_and_plain_text_lines(figures):
    html = "<p><b>Hello</b>\n<i>world</i></p><p>Next.</p>"
    assert qb._normalize(dict(DETAIL, stimulus=html), META)["passage"] == "Hello world\nNext."
    text = "One & two\n\nThree."
    assert qb._normalize(dict(DETAIL, stimulus=text), META)["passage"] == text


def test_rejects_unsupported_choice_visual_without_dropping_it(figures):
    detail = dict(
        DETAIL,
        answerOptions=[{"content": "First" + SVG}, {"content": "Second"}],
        correct_answer=["A"],
    )
    assert qb._normalize(detail, META) is None
    assert not figures.exists()
