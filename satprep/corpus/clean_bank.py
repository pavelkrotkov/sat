"""Offline bank-only source. Never read learner databases or corpus archives."""

import argparse
import base64
import hashlib
import json
import re
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory

from bs4 import BeautifulSoup

from ..config import OFFICIAL_SKILLS
from . import chart
from .bank_images import clean_image
from .bluebook import answer_letter as _letter
from .fingerprint import fingerprint
from .tagger import reasoning_tags
from .visual_import import (
    has_visual_markup,
    normalize_media,
    require_visual,
    verified_table,
    visual_fingerprint,
)

_FIELDS = {
    "ext_id",
    "passage",
    "stem",
    "choices",
    "correct",
    "rationale",
    "domain",
    "skill",
    "difficulty",
    "visuals",
    "images",
}


def _text(value, *, optional=False) -> str:
    if not isinstance(value, str) or (not optional and not value.strip()):
        raise ValueError("Expected bank text")
    value.encode("utf-8")  # SQLite cannot store lone surrogates accepted by JSON.
    return value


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


def _choices(raw, correct: str) -> list[dict]:
    if not isinstance(raw, list) or not 2 <= len(raw) <= 8:
        raise ValueError("Invalid choice count")
    letters = "ABCDEFGH"[: len(raw)]
    if len(correct) != 1 or correct not in letters:
        raise ValueError("Answer key must identify one choice")
    if any(
        isinstance(item, str) and len(item.splitlines()) > 1 and re.match(r"^\s*\(?[A-H][.)]", item)
        for item in raw
    ):
        raise ValueError("Use structured choices for multiline labels")
    normalized = _normalize_qbank_choices(raw)
    choices = []
    for letter, item, parsed in zip(letters, raw, normalized, strict=True):
        if isinstance(item, str):
            item = {"letter": parsed["letter"], "text": parsed["text"]}
        if not isinstance(item, dict) or item.keys() - {"letter", "text", "is_correct"}:
            raise ValueError("Unexpected choice fields")
        keyed = letter == correct
        if item.get("letter") != letter or item.get("is_correct", keyed) is not keyed:
            raise ValueError("Inconsistent choice label or key")
        choices.append({"letter": letter, "text": _text(item.get("text")), "is_correct": keyed})
    return choices


def _image(name: str, load: Callable[[str], bytes], assets: dict) -> str:
    if not re.fullmatch(r"[\w-]+\.(png|jpe?g|gif|webp|svg)", name):
        raise ValueError("Expected a bare bank image filename")
    data, suffix = clean_image(load(name), Path(name).suffix)
    chart.verify_asset(data, suffix)
    key = hashlib.sha256(data).hexdigest() + suffix
    assets[key] = base64.b64encode(data).decode("ascii")
    return key


def _table(raw, index: int) -> str:
    raw = _text(raw)
    if "<?" in raw or "<!" in raw:
        raise ValueError("Unexpected table markup")
    table = BeautifulSoup(raw, "html.parser")
    ids = [th["id"] for th in table.find_all("th") if th.get("id")]
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate bank table header ID")
    for node in table.find_all(["th", "td", "col"]):
        for attr in ("colspan", "rowspan", "span"):
            if attr in node.attrs and not re.fullmatch(r"[0-9]+", str(node[attr])):
                raise ValueError("Invalid bank table span")
    if len(table.find_all("table")) != 1:
        raise ValueError("Expected one table")
    html = verified_table(table.table, f"bank-{index}")
    if not html or "<!--" in html:
        raise ValueError("Invalid bank table")
    # Adjacent breaks become spaces that collapse on the next HTML parse.
    return str(BeautifulSoup(html, "html.parser"))


def _visuals(row: dict, load: Callable[[str], bytes], assets: dict) -> list[dict]:
    raw = row.get("visuals", [])
    if not isinstance(raw, list):
        raise ValueError("Expected a visual list")
    visuals = []
    filenames = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError("Expected a visual record")
        if item.get("kind") == "image" and item.keys() == {"kind", "file"}:
            name = _text(item["file"])
            filenames.append(name)
            visuals.append({"kind": "image", "file": _image(name, load, assets)})
        elif item.get("kind") == "table" and item.keys() == {"kind", "html"}:
            visuals.append({"kind": "table", "html": _table(item["html"], index)})
        else:
            raise ValueError("Unexpected visual fields")
    if row.get("images", filenames) != filenames:
        raise ValueError("Image references must match visuals")
    return visuals


def _question(row: dict, load: Callable[[str], bytes], assets: dict) -> dict:
    ext_id = _text(row.get("ext_id", ""), optional=True)
    if ext_id and not re.fullmatch(r"[a-zA-Z0-9_-]+", ext_id):
        raise ValueError("Invalid external bank ID")
    domain = _text(row.get("domain"))
    skill = _text(row.get("skill"))
    if skill not in OFFICIAL_SKILLS.get(domain, []):
        raise ValueError("Invalid bank domain or skill")
    passage = _text(row.get("passage", ""), optional=True)
    stem = _text(row.get("stem"))
    correct = _text(row.get("correct"))
    choices = _choices(row.get("choices"), correct)
    texts = [c["text"] for c in choices]
    if any(has_visual_markup(text) for text in texts):
        raise ValueError("Visual answer choices are unsupported")
    if has_visual_markup(passage + stem):
        if row.get("images") or row.get("visuals"):
            raise ValueError("Ambiguous mixed bank visual sources")
        inline = {}
        media = normalize_media(passage, stem, None, assets=inline)
        passage, stem = media["passage"], media["stem"]
        row = {**row, **media}
        load = inline.__getitem__
    visuals = _visuals(row, load, assets)
    require_visual(stem, visuals)
    difficulty = row.get("difficulty")
    return {
        "ext_id": ext_id,
        "domain": domain,
        "skill": skill,
        "passage": passage,
        "stem": stem,
        "correct": correct,
        "choices": choices,
        "difficulty": difficulty if difficulty in ("easy", "medium", "hard") else "",
        "rationale": _text(row.get("rationale", ""), optional=True),
        "fingerprint": visual_fingerprint(passage, stem, texts, visuals),
        "tags": sorted(reasoning_tags(passage, stem, texts)),
        "visuals": visuals,
        "images": [v["file"] for v in visuals if v["kind"] == "image"],
    }


def _encode(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _bank(rows, load: Callable[[str], bytes], *, published=False, version=2) -> dict:
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected a non-empty bank array")
    allowed = _FIELDS | {"fingerprint", "tags"} if published else _FIELDS
    assets = {}
    questions = {}
    ids = set()
    for row in rows:
        if not isinstance(row, dict) or row.keys() - allowed:
            raise ValueError("Unexpected bank fields")
        question = _question(row, load, assets)
        if version == 1:
            question["fingerprint"] = fingerprint(
                question["passage"], question["stem"], [c["text"] for c in question["choices"]]
            )
        fp, ext_id = question["fingerprint"], question["ext_id"]
        if fp in questions or (ext_id and ext_id in ids):
            raise ValueError("Duplicate bank identity")
        if ext_id:
            ids.add(ext_id)
        questions[fp] = question
    bank = {
        "version": version,
        "questions": [questions[k] for k in sorted(questions)],
        "assets": assets,
    }
    bank["checksum"] = hashlib.sha256(_encode(bank)).hexdigest()
    return bank


def read_bank(path: Path) -> dict:
    """Recheck identity, asset references and integrity before provisioning."""
    bank = json.loads(path.read_bytes())
    if not isinstance(bank, dict) or not isinstance(bank.get("assets"), dict):
        raise ValueError("Invalid bank format")

    def load(name: str) -> bytes:
        return base64.b64decode(_text(bank["assets"].get(name)), validate=True)

    version = bank.get("version")
    if version not in (1, 2):
        raise ValueError("Unknown bank version")
    expected = _bank(bank.get("questions"), load, published=True, version=version)
    if _encode(bank) != _encode(expected):
        raise ValueError("Bank validation failed")
    return expected


def prepare_visuals(record, source, directory):
    def load(name):
        path = source.with_name(name)
        if path.is_symlink() or not path.is_file():
            raise ValueError("Missing or linked image")
        return path.read_bytes()

    assets = {}
    if has_visual_markup(record["passage"] + record["stem"]):
        raise ValueError("Ambiguous mixed bank visual sources")
    visuals = _visuals(record, load, assets)
    require_visual(record["stem"], visuals)
    chart.publish({name: base64.b64decode(value) for name, value in assets.items()}, directory)
    return {"images": [v["file"] for v in visuals if v["kind"] == "image"], "visuals": visuals}


def build_bank(source: Path, destination: Path) -> dict:
    """Publish only after every record and its referenced assets validate."""

    def load(name: str) -> bytes:
        path = source.with_name(name)
        if path.is_symlink() or not path.is_file():
            raise ValueError("Missing or linked image")
        if destination.exists() and path.samefile(destination):
            raise ValueError("Cannot overwrite a bank image")
        return path.read_bytes()

    if destination.exists() and source.samefile(destination):
        raise ValueError("Choose a separate bank destination")
    bank = _bank(json.loads(source.read_bytes()), load)
    with TemporaryDirectory(dir=destination.parent) as staging:
        temporary = Path(staging) / "bank.json"
        temporary.touch(mode=0o600)
        temporary.write_bytes(_encode(bank))
        read_bank(temporary)
        temporary.replace(destination)
    return bank


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        bank = build_bank(args.source, args.destination)
    except (ValueError, OSError):
        parser.error(
            "Check the bank schema, figures and destination. Raster figures require --extra bank."
        )
    print(len(bank["questions"]), "questions,", len(bank["assets"]), "assets,", bank["checksum"])


if __name__ == "__main__":
    main()
