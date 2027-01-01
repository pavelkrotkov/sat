import base64
import json
from graphlib import CycleError
from io import BytesIO
from xml.etree import ElementTree

import pytest
from PIL import Image, PngImagePlugin

from satprep.corpus.clean_bank import build_bank, read_bank
from satprep.corpus.fingerprint import fingerprint
from satprep.corpus.qbank_fetch import insert_qbank_row

SENTINEL = "PRIVATE_SYNTHETIC"
ROW = {
    "ext_id": "toy-1",
    "domain": "Information and Ideas",
    "skill": "Inferences",
    "passage": "The toy robot may beep.",
    "stem": "What can we infer?",
    "choices": ["It always beeps.", "It might beep."],
    "correct": "B",
    "rationale": "A beep is possible.",
    "difficulty": "medium",
}


def test_offline_bank_is_reproducible_and_usable(tmp_path, db):
    image = tmp_path / f"{SENTINEL}.svg"
    data = b'<svg xmlns="http://www.w3.org/2000/svg"><circle r="4"/></svg>'
    image.write_bytes(data)
    (tmp_path / "unused.png").write_text(SENTINEL)
    table = f'<table onclick="{SENTINEL}"><tr><th id="x">Sound</th><td headers="x">Beep</td></tr></table>'
    visuals = [{"kind": "table", "html": table}, {"kind": "image", "file": image.name}]
    first = dict(ROW, visuals=visuals, images=[image.name])
    second = dict(ROW, ext_id="toy-2", stem="How loud?", difficulty=SENTINEL)
    source = tmp_path / f"{SENTINEL}.json"
    destination = tmp_path / "bank.json"
    source.write_text(json.dumps([first, second]))
    build_bank(source, destination)
    original = destination.read_bytes()
    source.write_text(json.dumps([second, first]))
    build_bank(source, destination)
    assert destination.read_bytes() == original
    assert SENTINEL.encode() not in original
    image.unlink()
    bank = read_bank(destination)
    assert len(bank["questions"]) == 2
    assert len(bank["assets"]) == 1
    key, encoded = next(iter(bank["assets"].items()))
    assert ElementTree.canonicalize(base64.b64decode(encoded)) == ElementTree.canonicalize(data)
    rows = {q["ext_id"]: q for q in bank["questions"]}
    row = rows["toy-1"]
    assert row["images"] == [key]
    assert row["visuals"] == [
        {
            "kind": "table",
            "html": '<table><tr><th id="bank-0-th-1">Sound</th><td headers="bank-0-th-1">Beep</td></tr></table>',
        },
        {"kind": "image", "file": key},
    ]
    assert row["fingerprint"] == fingerprint(ROW["passage"], ROW["stem"], ROW["choices"])
    assert row["tags"]
    assert row["difficulty"] == "medium"
    assert rows["toy-2"]["difficulty"] == ""
    conn, _ = db
    assert insert_qbank_row(conn, row, "clean") == "added"
    saved = conn.execute("SELECT * FROM questions").fetchone()
    assert saved["fingerprint"] == row["fingerprint"]
    assert saved["correct_letter"] == "B"
    assert saved["rationale"] == ROW["rationale"]
    assert json.loads(saved["choices_json"])[1]["is_correct"] is True
    bank["assets"][key] = base64.b64encode(b"<svg/>").decode()
    destination.write_text(json.dumps(bank))
    with pytest.raises(ValueError):
        read_bank(destination)


@pytest.mark.parametrize(
    "field",
    [
        "provenance",
        "_provenance",
        "source",
        "occurrences",
        "student_answer",
        "review_notes",
        "seen_benchmark",
        "pool",
        "tags",
        "diagnosis",
        "import_batch",
    ],
)
def test_reject_personal_metadata_without_publishing(tmp_path, field):
    source = tmp_path / "input.json"
    source.write_text(json.dumps([{**ROW, field: SENTINEL}]))
    destination = tmp_path / "bank.json"
    with pytest.raises(ValueError, match="Unexpected bank fields"):
        build_bank(source, destination)
    assert not destination.exists()


@pytest.mark.parametrize(
    "bad",
    [
        {"choices": [{"letter": "A", "text": "X", "notes": SENTINEL}, "Y"]},
        {"choices": [{"letter": "A", "text": "X", "is_correct": True}, "Y"]},
        {"correct": "C"},
        {"skill": "Transitions"},
        {"stem": ""},
        {"rationale": chr(0xD800)},
        {
            "visuals": [
                {
                    "kind": "table",
                    "html": "<table><tr><td>42<?review PRIVATE_SYNTHETIC?></td></tr></table>",
                }
            ]
        },
        {
            "visuals": [
                {
                    "kind": "table",
                    "html": '<table><tr><th id="x">A</th><th id="x">B</th><td headers="x">42</td></tr></table>',
                }
            ]
        },
        {"images": ["missing.svg"]},
        {"visuals": [{"kind": "image", "file": "missing.svg"}]},
        {"visuals": [{"kind": "image", "file": "../outside.svg"}]},
        {"visuals": [{"kind": "table", "html": "no cells"}]},
        {"ext_id": ROW["ext_id"]},
        {"stem": ROW["stem"].upper()},
    ],
)
def test_invalid_second_record_preserves_existing_bank(tmp_path, bad):
    source = tmp_path / "input.json"
    destination = tmp_path / "bank.json"
    source.write_text(json.dumps([ROW]))
    build_bank(source, destination)
    prior = destination.read_bytes()
    source.write_text(json.dumps([ROW, {**ROW, "ext_id": "toy-2", "stem": "Other?", **bad}]))
    with pytest.raises(ValueError):
        build_bank(source, destination)
    assert destination.read_bytes() == prior


def test_protect_input_files_and_reject_disguised_documents(tmp_path):
    source = tmp_path / "input.json"
    image = tmp_path / "figure.svg"
    source.write_text(json.dumps([dict(ROW, visuals=[{"kind": "image", "file": image.name}])]))
    image.write_text('<svg><circle r="3"/></svg>')
    linked_source = tmp_path / "INPUT.json"
    linked_image = tmp_path / "FIGURE.svg"
    for original, alias in ((source, linked_source), (image, linked_image)):
        if not alias.exists():
            alias.hardlink_to(original)
    for destination in (source, image, linked_source, linked_image):
        before = destination.read_bytes()
        with pytest.raises(ValueError):
            build_bank(source, destination)
        assert destination.read_bytes() == before
    image.write_text(SENTINEL)
    with pytest.raises(ValueError, match="image format"):
        build_bank(source, tmp_path / "out.json")


def test_prefixed_choice_strings_match_bank_identity(tmp_path):
    source = tmp_path / "input.json"
    destination = tmp_path / "bank.json"
    choices = [f"A. {ROW['choices'][0]}", f"(B) {ROW['choices'][1]}"]
    source.write_text(json.dumps([dict(ROW, choices=choices)]))
    row = build_bank(source, destination)["questions"][0]
    assert row["fingerprint"] == fingerprint(ROW["passage"], ROW["stem"], ROW["choices"])
    source.write_text(json.dumps([dict(ROW, choices=choices[::-1])]))
    with pytest.raises(ValueError):
        build_bank(source, destination)


def _build_figure(tmp_path, name, data):
    source = tmp_path / "input.json"
    (tmp_path / name).write_bytes(data)
    source.write_text(json.dumps([dict(ROW, visuals=[{"kind": "image", "file": name}])]))
    return build_bank(source, tmp_path / "bank.json")


@pytest.mark.parametrize("fmt", ["PNG", "JPEG"])
def test_only_pixels_survive_raster_conversion(tmp_path, fmt):
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("Comment", SENTINEL)
    exif = Image.Exif()
    exif[270] = SENTINEL
    raw = BytesIO()
    Image.new("RGB", (2, 3), "red").save(raw, fmt, pnginfo=metadata, exif=exif)
    assert SENTINEL.encode() in raw.getvalue()
    _build_figure(tmp_path, f"diagram.{fmt.lower()}", raw.getvalue())
    bank = read_bank(tmp_path / "bank.json")
    name, encoded = next(iter(bank["assets"].items()))
    assert name.endswith(".png")
    decoded = base64.b64decode(encoded)
    assert SENTINEL.encode() not in decoded
    with Image.open(BytesIO(decoded)) as image:
        assert image.size == (2, 3)
        assert not image.info
        assert image.getpixel((0, 0))[0] >= 250


def test_reject_animated_or_truncated_raster(tmp_path):
    raw = BytesIO()
    Image.new("RGB", (3, 3), "red").save(
        raw, "GIF", save_all=True, append_images=[Image.new("RGB", (3, 3), "blue")]
    )
    with pytest.raises(ValueError):
        _build_figure(tmp_path, "animated.gif", raw.getvalue())
    with pytest.raises(ValueError):
        _build_figure(tmp_path, "broken.png", b"\x89PNG\r\n\x1a\n")
    assert not (tmp_path / "bank.json").exists()


@pytest.mark.parametrize(
    "extra",
    [
        "<metadata>PRIVATE_SYNTHETIC</metadata>",
        "<script/>",
        "<style/>",
        '<image href="file:///private/figure.png"/>',
        '<circle fill="url(other.svg)"/>',
        '<circle stroke="url(#missing)"/>',
        '<g style="opacity: 0"/>',
        '<g onclick="go()"/>',
        "<desc>PRIVATE_SYNTHETIC</desc>",
        "<!-- PRIVATE_SYNTHETIC -->",
        "<g>PRIVATE_SYNTHETIC</g>",
    ],
)
def test_reject_nonvisual_content_and_external_references(tmp_path, extra):
    data = f'<svg><circle r="4"/>{extra}</svg>'.encode()
    with pytest.raises(ValueError):
        _build_figure(tmp_path, "figure.svg", data)
    assert not (tmp_path / "bank.json").exists()


def test_local_svg_references_round_trip(tmp_path):
    data = b'<svg><defs><clipPath id="PRIVATE_SYNTHETIC"><rect width="2" height="2" clip-path="none"/></clipPath></defs><circle r="4" clip-path="url(#PRIVATE_SYNTHETIC)"/></svg>'
    bank = _build_figure(tmp_path, "figure.svg", data)
    assert read_bank(tmp_path / "bank.json") == bank
    decoded = base64.b64decode(next(iter(bank["assets"].values())))
    assert SENTINEL.encode() not in decoded
    assert b'clip-path="url(#ref-0)"' in decoded


@pytest.mark.parametrize("tag,attr", [("td", "colspan"), ("th", "rowspan"), ("col", "span")])
def test_reject_private_text_in_table_spans(tmp_path, tag, attr):
    source = tmp_path / "input.json"
    html = f'<table><{tag} {attr}="PrivateName"><tr><td>Ok</td></tr></table>'
    source.write_text(json.dumps([dict(ROW, visuals=[{"kind": "table", "html": html}])]))
    with pytest.raises(ValueError, match="table span"):
        build_bank(source, tmp_path / "bank.json")


def test_blank_table_cell_survives_revalidation(tmp_path):
    source = tmp_path / "input.json"
    html = '<table><tr><td colspan="2"><br><br></td><td>Ok</td></tr></table>'
    source.write_text(json.dumps([dict(ROW, visuals=[{"kind": "table", "html": html}])]))
    destination = tmp_path / "bank.json"
    bank = build_bank(source, destination)
    assert read_bank(destination) == bank
    assert '<td colspan="2"> </td><td>Ok</td>' in bank["questions"][0]["visuals"][0]["html"]


def test_reject_ambiguous_multiline_choice_labels(tmp_path):
    source = tmp_path / "input.json"
    source.write_text(json.dumps([dict(ROW, choices=["A. first\nsecond", "B. other"])]))
    with pytest.raises(ValueError, match="multiline"):
        build_bank(source, tmp_path / "bank.json")


@pytest.mark.parametrize(
    "attr,target",
    [
        ("clip-path", "linearGradient"),
        ("fill", "clipPath"),
        ("stroke", "rect"),
        ("width", "linearGradient"),
    ],
)
def test_reject_svg_reference_to_wrong_element_type(tmp_path, attr, target):
    data = f'<svg><defs><{target} id="x"/></defs><circle r="2" {attr}="url(#x)"/></svg>'
    with pytest.raises(ValueError, match="reference target"):
        _build_figure(tmp_path, "figure.svg", data.encode())


@pytest.mark.parametrize(
    "definitions",
    [
        '<clipPath id="a" clip-path="url(#a)"><rect width="2" height="2"/></clipPath>',
        '<clipPath id="a"><rect clip-path="url(#b)"/></clipPath>'
        '<clipPath id="b"><rect clip-path="url(#a)"/></clipPath>',
    ],
)
def test_circular_clips_cannot_replace_a_bank(tmp_path, definitions):
    bank = _build_figure(tmp_path, "figure.svg", b'<svg><circle r="2"/></svg>')
    svg = f'<svg><defs>{definitions}</defs><circle r="4" clip-path="url(#a)"/></svg>'
    with pytest.raises(CycleError):
        _build_figure(tmp_path, "figure.svg", svg.encode())
    assert read_bank(tmp_path / "bank.json") == bank


def test_acyclic_nested_clips_round_trip(tmp_path):
    svg = b"""<svg><defs>
    <clipPath id="a"><rect width="2" height="2" clip-path="url(#b)"/></clipPath>
    <clipPath id="b"><circle r="1"/></clipPath>
    </defs><rect width="4" height="4" clip-path="url(#a)"/></svg>"""
    bank = _build_figure(tmp_path, "figure.svg", svg)
    assert read_bank(tmp_path / "bank.json") == bank
