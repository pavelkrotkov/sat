"""Interpret Bluebook source fields without deciding which rows to write."""

import logging
import re
from pathlib import Path

from .. import config
from .parse_snapshot import ParsedQuestion, parse_snapshot


def answer_letter(value: str | None) -> str:
    """Labels like 'Correct Answer: B' yield B, not C."""
    if not value:
        return ""
    matches = re.findall(r"(?:^|[^A-Za-z])([A-H])(?:[^A-Za-z]|$)", str(value).upper())
    return matches[-1] if matches else ""


def historical_correctness(rec: dict) -> int | None:
    status = rec.get("answer_status")
    if status in ("Correct", "Incorrect"):
        return int(status == "Correct")
    my = (rec.get("my_answer") or "").lower()
    if "incorrect" in my:
        return 0
    if "correct" in my and rec.get("correct_answer"):
        return 1
    return None


def _student_letter(rec: dict) -> str:
    my = rec.get("my_answer") or ""
    if ";" not in my and "correct" in my.lower():
        return ""
    return answer_letter(my.split(";")[0])


def _choice(item, position: int) -> tuple[str, str]:
    fallback = chr(ord("A") + position)
    if isinstance(item, dict):
        return str(item.get("letter") or fallback).strip().upper(), str(
            item.get("text") or ""
        ).strip()
    text = str(item).strip()
    label = re.match(r"^\(?([A-H])[.)]\s*", text)
    if label:
        return label[1], text[label.end() :]
    return fallback, text


def _choices(parsed: ParsedQuestion, rec: dict, key: str) -> list[dict]:
    raw = parsed.choices or rec.get("answer_choices") or []
    if isinstance(raw, dict):
        raw = [{"letter": letter, "text": text} for letter, text in raw.items()]
    choices = []
    for index, item in enumerate(raw):
        letter, text = _choice(item, index)
        if text:
            choices.append({"letter": letter, "text": text, "is_correct": letter == key})
    return choices


def _warnings(fields: dict) -> list[str]:
    names = {
        "choices": "answer choices",
        "correct_letter": "answer key",
        "rationale": "rationale",
        "stem": "stem",
        "passage": "passage",
    }
    return [
        f"no {name} in snapshot or JSON record"
        for field, name in names.items()
        if not fields[field]
    ]


def merge_fields(parsed: ParsedQuestion, rec: dict) -> tuple[dict, list[str]]:
    """Snapshot wins per field. The key can come from a different source than the choices."""
    key = parsed.correct_letter or answer_letter(rec.get("correct_answer"))
    fields = {
        "passage": parsed.passage or rec.get("question_text") or "",
        "stem": parsed.stem,
        "choices": _choices(parsed, rec, key),
        "correct_letter": key,
        "student_letter": parsed.student_letter or _student_letter(rec),
        "rationale": parsed.rationale or rec.get("explanation") or "",
        "images": rec.get("images") or [],
    }
    return fields, _warnings(fields)


def interpret(rec: dict, snapshots: Path | None = None) -> tuple[dict, list[str], str, str]:
    path = rec.get("html_snapshot_path") or ""
    file = config.REPO_ROOT / path
    if snapshots is not None and path:
        file = snapshots / Path(path).name
        if file.is_symlink() or file.parent != snapshots or file.name == "..":
            raise ValueError("Invalid private snapshot path.")
    parsed = ParsedQuestion()
    status = "missing"
    if path and file.exists():
        try:
            parsed = parse_snapshot(file.read_text(errors="ignore"))
            status = "parsed"
        except Exception:
            logging.getLogger(__name__).warning("parse failed for %s", rec.get("uid"))
            status = "failed"
    fields, warnings = merge_fields(parsed, rec)
    return fields, warnings, path, status
