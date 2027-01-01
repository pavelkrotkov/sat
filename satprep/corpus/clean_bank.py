"""Offline bank-only source. Never read learner databases or corpus archives."""

import argparse
import base64
import hashlib
import json
import re
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

from ..config import OFFICIAL_SKILLS
from .fingerprint import fingerprint
from .qbank_fetch import sanitize_table
from .tagger import reasoning_tags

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
    return value


def _choices(raw, correct: str) -> list[dict]:
    if not isinstance(raw, list) or not 2 <= len(raw) <= 8:
        raise ValueError("Invalid choice count")
    letters = "ABCDEFGH"[: len(raw)]
    if len(correct) != 1 or correct not in letters:
        raise ValueError("Answer key must identify one choice")
    choices = []
    for letter, item in zip(letters, raw, strict=True):
        if isinstance(item, str):
            item = {"letter": letter, "text": item}
        if not isinstance(item, dict) or item.keys() - {"letter", "text", "is_correct"}:
            raise ValueError("Unexpected choice fields")
        keyed = letter == correct
        if item.get("letter") != letter or item.get("is_correct", keyed) is not keyed:
            raise ValueError("Inconsistent choice label or key")
        choices.append({"letter": letter, "text": _text(item.get("text")), "is_correct": keyed})
    return choices


def _matches_image(data: bytes, suffix: str) -> bool:
    if suffix == ".svg":
        try:
            root = ElementTree.fromstring(data)
        except (ElementTree.ParseError, LookupError):
            return False
        return root.tag in {"svg", "{http://www.w3.org/2000/svg}svg"}
    if suffix == ".webp":
        return data.startswith(b"RIFF") and data[8:12] == b"WEBP"
    signatures = {
        ".png": b"\x89PNG\r\n\x1a\n",
        ".gif": b"GIF8",
        ".jpg": b"\xff\xd8\xff",
        ".jpeg": b"\xff\xd8\xff",
    }
    return data.startswith(signatures[suffix])


def _image(name: str, load: Callable[[str], bytes], assets: dict) -> str:
    if not re.fullmatch(r"[\w-]+\.(png|jpe?g|gif|webp|svg)", name):
        raise ValueError("Expected a bare bank image filename")
    data = load(name)
    suffix = Path(name).suffix
    if not _matches_image(data, suffix):
        raise ValueError("Unexpected bank image format")
    key = hashlib.sha256(data).hexdigest() + suffix
    assets[key] = base64.b64encode(data).decode("ascii")
    return key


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
            html = sanitize_table(_text(item["html"]), id_prefix=f"bank-{index}")
            if not html or "<!--" in html:
                raise ValueError("Invalid bank table")
            visuals.append({"kind": "table", "html": html})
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
    visuals = _visuals(row, load, assets)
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
        "fingerprint": fingerprint(passage, stem, texts),
        "tags": sorted(reasoning_tags(passage, stem, texts)),
        "visuals": visuals,
        "images": [v["file"] for v in visuals if v["kind"] == "image"],
    }


def _encode(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _bank(rows, load: Callable[[str], bytes], *, published=False) -> dict:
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
        fp, ext_id = question["fingerprint"], question["ext_id"]
        if fp in questions or (ext_id and ext_id in ids):
            raise ValueError("Duplicate bank identity")
        ids.add(ext_id)
        questions[fp] = question
    bank = {"version": 1, "questions": [questions[k] for k in sorted(questions)], "assets": assets}
    bank["checksum"] = hashlib.sha256(_encode(bank)).hexdigest()
    return bank


def read_bank(path: Path) -> dict:
    """Recheck identity, asset references and integrity before provisioning."""
    bank = json.loads(path.read_bytes())
    if not isinstance(bank, dict) or not isinstance(bank.get("assets"), dict):
        raise ValueError("Invalid bank format")

    def load(name: str) -> bytes:
        return base64.b64decode(_text(bank["assets"].get(name)), validate=True)

    expected = _bank(bank.get("questions"), load, published=True)
    if _encode(bank) != _encode(expected):
        raise ValueError("Bank validation failed")
    return expected


def build_bank(source: Path, destination: Path) -> dict:
    """Publish only after every record and its referenced assets validate."""

    def load(name: str) -> bytes:
        path = source.with_name(name)
        if path.is_symlink() or not path.is_file():
            raise ValueError("Missing or linked image")
        if path.resolve() == destination.resolve():
            raise ValueError("Cannot overwrite a bank image")
        return path.read_bytes()

    if source.resolve() == destination.resolve():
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
        parser.error("Cannot build bank. Check the input schema, figures and destination.")
    print(len(bank["questions"]), "questions,", len(bank["assets"]), "assets,", bank["checksum"])


if __name__ == "__main__":
    main()
