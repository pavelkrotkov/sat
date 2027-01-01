"""Read-only planning for the untimed introduction."""

import random
from dataclasses import dataclass
from pathlib import Path

from ..config import OFFICIAL_DOMAINS
from ..corpus.questions import Question
from .inventory import ready_questions

PER_DOMAIN = 6


@dataclass(frozen=True)
class Introduction:
    counts: dict[str, int]
    practice_count: int
    question_ids: tuple[int, ...] = ()

    @property
    def shortages(self) -> dict[str, int]:
        return {domain: count for domain, count in self.counts.items() if count < PER_DOMAIN}


def _select_domain(questions: list[Question], rng: random.Random) -> list[int]:
    questions.sort(key=lambda q: q.id)
    rng.shuffle(questions)
    easy = [q.id for q in questions if q.difficulty == "easy"]
    medium = [q.id for q in questions if q.difficulty == "medium"]
    other = [q.id for q in questions if q.difficulty not in ("easy", "medium")]
    half = PER_DOMAIN // 2
    return (easy[:half] + medium[:half] + easy[half:] + medium[half:] + other)[:PER_DOMAIN]


def plan_introduction(conn, images: Path, *, seed: str | int | None = None) -> Introduction:
    domains: dict[str, list[Question]] = {domain: [] for domain in OFFICIAL_DOMAINS}
    practice_count = 0
    for question in ready_questions(conn, images, "fresh_training"):
        practice_count += 1
        if question.official_domain in domains:
            domains[question.official_domain].append(question)

    counts = {domain: len(items) for domain, items in domains.items()}
    readiness = Introduction(counts, practice_count)
    if readiness.shortages:
        return readiness

    rng = random.Random(seed)
    selected = [_select_domain(items, rng) for items in domains.values()]
    # Each eight-question block covers every domain twice.
    ids = []
    for group in zip(*selected, strict=True):
        ids.extend(rng.sample(group, len(group)))
    return Introduction(counts, practice_count, tuple(ids))
