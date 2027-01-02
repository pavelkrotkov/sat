"""Session lifecycle: record attempts, score, build review payloads."""

import json
import re
import statistics

from .. import config, pacing
from ..clock import utc_now
from ..corpus.ingest import mark_benchmark_seen
from ..corpus.questions import load, load_many
from ..corpus.tagger import diagnose_attempt
from ..corpus.tags import tags_by_question
from ..ids import opaque_id
from .attempt_evidence import diagnosed_attempts, saved_tags
from .progress import finish_covered_sessions
from .sampler import persist_session, select_drill
from .spacing import update_after_attempt


def create_session(
    conn, mode: str, count: int | None = None, seed: str | None = None, focus_tag: str | None = None
) -> dict:
    plan = select_drill(conn, mode, count=count, seed=seed, focus_tag=focus_tag)
    if not plan["session_id"]:
        # benchmark plans have no seed to derive an id from
        plan["session_id"] = opaque_id()
    persist_session(conn, plan)
    by_id = load_many(conn, (item["question_id"] for item in plan["items"]))
    questions = []
    for item in plan["items"]:
        q = by_id.get(item["question_id"])
        if q is None:
            continue
        questions.append(
            {
                "id": q.id,
                "passage": q.passage,
                "stem": q.stem or "Select the best answer.",
                "choices": [c.as_dict() for c in q.choices],
                "images": list(q.images),
                "visuals": [dict(v) for v in q.visuals],
            }
        )
    return {"plan": plan, "questions": questions}


def submit_answer(
    conn, session_id: str, question_id: int, chosen_letter: str, confidence: int, time_ms: int
) -> dict:
    """Finish in the caller's transaction, even if the student never opens results."""
    sess = conn.execute(
        "SELECT status, plan_json, mode FROM sessions WHERE id=?", (session_id,)
    ).fetchone()
    if sess is None:
        raise ValueError(f"Unknown session {session_id}")

    plan_ids = [item["question_id"] for item in json.loads(sess["plan_json"])]
    if question_id not in plan_ids:
        raise ValueError(f"Question {question_id} is not part of session {session_id}")
    if sess["mode"] == "introduction":
        return _stage_answer(conn, session_id, plan_ids, question_id, chosen_letter, confidence)
    prior = conn.execute(
        "SELECT id, correct, chosen_letter FROM attempts WHERE session_id=? AND question_id=?",
        (session_id, question_id),
    ).fetchone()
    if prior is not None:
        # retried submission: never double-count attempts or spacing updates
        return {"correct": bool(prior["correct"]), "key": "", "error_tags": [], "duplicate": True}
    if sess["status"] != "open":
        raise ValueError(f"Session {session_id} is not open")
    elapsed = None if sess["mode"] == "foundation" else time_ms
    result = _record_attempt(conn, session_id, question_id, chosen_letter, confidence, elapsed)
    finish_covered_sessions(conn, (session_id,))
    return result


def _stage_answer(conn, sid, ids, qid, letter, confidence):
    """Keep keys and scoring effects out of history, reports and practice until the last answer."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    raw = conn.execute("SELECT answers FROM onboarding").fetchone()[0]
    if raw is None:
        return {"duplicate": True}
    saved = json.loads(raw)
    if qid in ids[: len(saved)]:
        return {"duplicate": True}
    if qid != ids[len(saved)]:
        raise ValueError("Answer the current introduction question first.")
    saved.append((letter, confidence, utc_now()))
    conn.execute("UPDATE onboarding SET answers=?", (json.dumps(saved),))
    if len(saved) == len(ids):
        for question_id, (choice, rating, when) in zip(ids, saved, strict=True):
            _record_attempt(conn, sid, question_id, choice, rating, None, when)
        finish_covered_sessions(conn, (sid,))
        conn.execute("UPDATE onboarding SET answers=NULL")
    return {"duplicate": False}


def _record_attempt(conn, session_id, question_id, chosen_letter, confidence, time_ms, when=None):
    q = load(conn, question_id)
    if q is None:
        raise ValueError(f"Question {question_id} not found")
    correct = 1 if q.is_correct_answer(chosen_letter) else 0
    confidence = max(1, min(3, int(confidence)))
    cur = conn.execute(
        """INSERT INTO attempts (session_id, question_id, chosen_letter, correct,
                                 confidence, time_ms, mode, attempted_at)
           VALUES (?,?,?,?,?,?,(SELECT mode FROM sessions WHERE id=?),?)""",
        (
            session_id,
            question_id,
            chosen_letter[:1].upper(),
            correct,
            confidence,
            time_ms,
            session_id,
            when or utc_now(),
        ),
    )
    update_after_attempt(conn, question_id, correct, confidence)

    error_tags = []
    if q.pool == "protected_benchmark":
        mark_benchmark_seen(conn, [question_id])
    elif not correct:
        error_tags = diagnose_attempt(
            conn,
            question_id,
            [c.as_dict() for c in q.choices],
            q.correct_letter,
            chosen_letter[:1].upper(),
        )
        # spec section 6/13: diagnoses belong to THIS attempt, so older
        # reviews never inherit a later attempt's trap analysis
        conn.execute(
            "UPDATE attempts SET error_tags=? WHERE id=?", (json.dumps(error_tags), cur.lastrowid)
        )
    return {"correct": bool(correct), "key": q.correct_letter, "error_tags": error_tags}


def _question_context(question) -> dict:
    """Canonical question content for the shared `_question_context.html`
    partial (issue #47).

    The review and feedback surfaces used to receive only the chosen/key
    snippets, so the student was asked to interpret the explanation without
    the question that motivated it. This is the one view model both surfaces
    (and the drill) render: the full passage, stem, every choice with its
    selected/key state, the stored visuals, and the source placement for
    debugging. Never reveals the correct choice before submission:
    `key_letter` is only set by the caller once the student has committed
    an answer.
    """
    choices = []
    for c in question.choices:
        choices.append(
            {
                "letter": c.letter,
                "text": c.text,
                "is_correct": c.is_correct,
            }
        )
    source_parts = [
        p
        for p in (
            question.source_test,
            question.source_question_number,
            question.module,
        )
        if p
    ]
    return {
        "question_id": question.id,
        "passage": question.passage,
        "stem": question.stem,
        "choices": choices,
        "images": list(question.images),
        "visuals": [dict(v) for v in question.visuals],
        "correct_letter": question.correct_letter,
        "source_test": question.source_test,
        "source_question_number": question.source_question_number,
        "module": question.module,
        "official_skill": question.official_skill,
        "source_label": " · ".join(source_parts) if source_parts else "",
    }


def answer_feedback(conn, session_id: str, question_id: int) -> dict | None:
    """What to show in the moment right after one answer.

    The drill used to withhold right/wrong until `/review/{sid}` at the end of
    the session, which is the wrong moment for learning: the recall is
    strongest immediately after committing to a choice. This assembles the
    same material `review_payload` does, for a single question and regardless
    of whether it was correct.

    Returns None when the question has not been answered in this session, so
    the caller can send the student back to it rather than reveal a key for
    an answer never given.
    """
    row = conn.execute(
        """SELECT chosen_letter, correct, confidence, error_tags FROM attempts
           WHERE session_id=? AND question_id=?""",
        (session_id, question_id),
    ).fetchone()
    if row is None:
        return None
    question = load(conn, question_id)
    if question is None:
        return None
    ctx = _question_context(question)
    ctx["chosen_letter"] = row["chosen_letter"]
    ctx["key_letter"] = question.correct_letter
    return {
        "question": ctx,
        "question_id": question_id,
        "correct": bool(row["correct"]),
        "confidence": row["confidence"],
        "chosen_letter": row["chosen_letter"],
        "chosen_text": question.text_of(row["chosen_letter"]),
        "key_letter": question.correct_letter,
        "key_text": question.text_of(question.correct_letter),
        **answer_explanation(
            question.rationale,
            question.correct_letter,
            row["chosen_letter"],
            saved_tags(row["error_tags"]),
        ),
        "official_skill": question.official_skill,
        "visuals": [dict(v) for v in question.visuals],
        "images": list(question.images),
        "streak": current_streak(conn, session_id),
    }


def current_streak(conn, session_id: str) -> int:
    """Consecutive correct answers ending at the most recent attempt.

    A 4px progress bar was the only signal across a 27-question module. This
    is the cheap counter that makes a good run visible while it is happening.
    """
    rows = conn.execute(
        "SELECT correct FROM attempts WHERE session_id=? ORDER BY id DESC",
        (session_id,),
    ).fetchall()
    streak = 0
    for r in rows:
        if not r["correct"]:
            break
        streak += 1
    return streak


def complete_session(conn, session_id: str) -> dict:
    """Read the score without mutating the session or weakness profile."""
    rows = conn.execute(
        """SELECT a.*, q.correct_letter FROM attempts a
           JOIN questions q ON q.id=a.question_id WHERE a.session_id=?""",
        (session_id,),
    ).fetchall()
    times = []
    correct = confident_wrong = low_conf_right = 0
    for row in rows:
        if pacing.measured(row["time_ms"]):
            times.append(row["time_ms"])
        if row["correct"]:
            correct += 1
            low_conf_right += row["confidence"] <= 2
        elif row["confidence"] >= 3:
            confident_wrong += 1
    return {
        "total": len(rows),
        "correct": correct,
        "median_time_s": round(statistics.median(times) / 1000, 1) if times else None,
        "confident_wrong": confident_wrong,
        "low_conf_right": low_conf_right,
    }


def review_payload(conn, session_id: str) -> list[dict]:
    """Rich per-question review for incorrect or low-confidence answers."""
    rows = conn.execute(
        """SELECT * FROM attempts WHERE session_id=? AND (correct=0 OR confidence<=2)
           ORDER BY id""",
        (session_id,),
    ).fetchall()
    qids = {r["question_id"] for r in rows}
    questions = load_many(conn, qids)
    tags_by_q = tags_by_question(conn, qids)

    out = []
    for r, diagnosis in diagnosed_attempts(conn, rows):
        question = questions[r["question_id"]]
        tags = tags_by_q.get(r["question_id"], [])
        trap_tags = diagnosis or _infer_trap(tags)
        skeleton = _logical_skeleton(question.passage)
        ctx = _question_context(question)
        ctx["chosen_letter"] = r["chosen_letter"]
        ctx["key_letter"] = question.correct_letter

        out.append(
            {
                "question": ctx,
                "question_id": r["question_id"],
                "chosen_letter": r["chosen_letter"],
                "chosen_text": question.text_of(r["chosen_letter"]),
                "correct": bool(r["correct"]),
                "confidence": r["confidence"],
                "key_letter": question.correct_letter,
                "key_text": question.text_of(question.correct_letter),
                **answer_explanation(
                    question.rationale, question.correct_letter, r["chosen_letter"], trap_tags
                ),
                "official_skill": question.official_skill,
                "reasoning_tags": tags,
                "trap_tags": trap_tags,
                "passage_skeleton": skeleton,
            }
        )
    return out


def _infer_trap(tags):
    return tags[:2]


# Periods that are not sentence boundaries are protected before splitting:
#   - title abbreviations (Dr., Mr., ...) and always-nonterminal ones
#     (vs., e.g., i.e.) are protected unconditionally — in the corpus
#     (1,965 rationales) these never occur sentence-final;
#   - other abbreviations (etc., Inc., U.S., Co., Jr., Sr., ...) are
#     non-terminal only when a lowercase continuation follows, so
#     "..., etc. Choice B...", "Acme Inc. Choice B..." and
#     "Martin Luther King Jr. Choice B..." still split at the real
#     sentence end.
# Name initials ("J. K. Rowling") are deliberately not special-cased:
# they do not occur in the corpus, and a lone capital-period there would
# be indistinguishable from an answer label ("The correct answer is A.").
_TITLE_ABBREVIATIONS = ("Dr.", "Mr.", "Mrs.", "Ms.", "St.")
_ALWAYS_ABBREVIATIONS = ("e.g.", "i.e.", "vs.")
_OTHER_ABBREVIATIONS = (
    "etc.",
    "Inc.",
    "Co.",
    "Jr.",
    "Sr.",
    "U.S.",
    "U.K.",
    "A.D.",
    "B.C.",
    "Ph.D.",
    "M.D.",
)
# Ellipsis runs (compact "...", spaced ". . .", ".. ..") are protected
# only when a lowercase continuation follows — in the corpus (1,965
# rationales, 257 ellipsis occurrences) every ellipsis is mid-sentence
# inside a quote ("In...walls"). A sentence-final ellipsis before a
# capitalized sentence ("inconclusive... Choice B") stays a boundary.
_ELLIPSIS = re.compile(r"\.(?:\s*\.)+(?=\s+[a-z])")
# Sentence terminator, optional closing quotes/brackets, then whitespace.
# Whether it is a real boundary is decided per-split by
# _is_sentence_start(): a new sentence starts with an uppercase letter
# (Unicode-aware, so "Émile", "Čapek"), a digit, or a quote/bracket.
# A lowercase continuation is an embedded quote or protected abbreviation.
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])([\"'\u201d\u2019)\]]*)\s+")

# Characters that start a sentence even without an uppercase letter.
_NON_LETTER_STARTS = frozenset("\u201c\u2018\"'([")


def _is_sentence_start(text: str) -> bool:
    """True when ``text`` begins a new sentence: an uppercase letter
    (Unicode-aware), a digit, or an opening quote/bracket."""
    if not text:
        return False
    first = text[0]
    return first.isupper() or first.isdigit() or first in _NON_LETTER_STARTS


def _protect_abbreviations(text: str) -> str:
    """Replace non-boundary periods with a placeholder so the sentence
    splitter skips them; restored before returning the excerpt.

    Title and always-nonterminal abbreviations are matched case-insensitively;
    conditional abbreviations keep exact-case matching.
    """
    text = _ELLIPSIS.sub(lambda m: m.group(0).replace(".", "\x00"), text)
    for abbr in _TITLE_ABBREVIATIONS + _ALWAYS_ABBREVIATIONS:
        # protect only the dots in the matched abbreviation, preserving
        # the original casing ("E.g." stays "E.g." after restore).
        # A leading \b (word-start) with a whitespace/end lookahead makes
        # Match "St." as a token, never the suffix of "best.".
        pattern = re.compile(r"\b" + re.escape(abbr) + r"(?=[\s\x00])", re.IGNORECASE)
        text = pattern.sub(lambda m: m.group(0).replace(".", "\x00"), text)
    for abbr in _OTHER_ABBREVIATIONS:
        text = re.sub(re.escape(abbr) + r"(?=\s+[a-z])", abbr.replace(".", "\x00"), text)
    return text


def _split_sentences(text: str) -> list[str]:
    """Split on sentence terminators, keeping closing quotes/brackets with
    the sentence they close. A terminator is a boundary only when the
    following text starts a new sentence (Unicode-aware)."""
    # _SENTENCE_SPLIT.split yields [seg0, close0, seg1, close1, ...]:
    # even indices are sentence text, odd indices the closing punctuation
    # captured between the terminator and the whitespace.
    parts = _SENTENCE_SPLIT.split(_protect_abbreviations(text))
    sentences: list[str] = []
    buf = parts[0]
    for i in range(1, len(parts), 2):
        closing = parts[i]
        nxt = parts[i + 1] if i + 1 < len(parts) else ""
        if nxt and _is_sentence_start(nxt):
            # real boundary: close the current sentence, start the next
            sentences.append(buf + closing)
            buf = nxt
        else:
            # embedded quote/continuation: the closing punctuation and the
            # following text belong to the current sentence (re-add the
            # space the split consumed)
            buf += closing + " " + nxt
    sentences.append(buf)
    return [sentence.replace("\x00", ".") for sentence in sentences]


def excerpt_sentences(text: str, max_chars: int) -> str:
    """Whole sentences from the start of ``text``, capped at ``max_chars``.

    A preview never cuts mid-sentence when a shorter sentence boundary
    exists; a single over-long sentence is cut at a word boundary. Common
    abbreviations and initials (``e.g.``, ``Dr.``, ``U.S.``) are not
    treated as boundaries, and closing quotes/brackets stay attached to
    the sentence they close. The authoritative text itself is always
    rendered in full elsewhere — this is only for compact excerpts.
    """
    if not text:
        return ""
    sentences = _split_sentences(text.strip())
    excerpt: list[str] = []
    total = 0
    for s in sentences:
        # total already includes the separator after the previous sentence.
        if excerpt and total + len(s) > max_chars:
            break
        excerpt.append(s)
        total += len(s) + 1
    out = " ".join(excerpt)
    if len(out) > max_chars:
        out = out[:max_chars].rsplit(" ", 1)[0]
    return out.strip()


_CHOICE_REASON = re.compile(
    r"\bChoice ([A-D]) is (incorrect|wrong|(?:the )?(?:correct|right|best)(?: answer)?)\b", re.I
)


def _choice_sections(paragraphs: list[str]):
    for paragraph in paragraphs:
        section = []
        for sentence in _split_sentences(paragraph):
            if section and re.match(r"Choices?\b", sentence, re.I):
                yield " ".join(section)
                section = []
            section.append(sentence)
        yield " ".join(section)


def answer_explanation(rationale: str | None, key: str, chosen: str, tags=()) -> dict:
    paragraphs = _paragraphs(rationale)
    chosen_reason = ""
    key_reason = ""
    for section in _choice_sections(paragraphs):
        match = _CHOICE_REASON.match(section)
        if not match:
            continue
        letter = match[1].upper()
        if match[2].lower() in ("wrong", "incorrect"):
            if letter == chosen and chosen != key:
                chosen_reason = excerpt_sentences(section, max_chars=200)
        elif letter == key:
            key_reason = section
    lesson = next((config.TAG_LESSONS[t] for t in tags if t in config.TAG_LESSONS), "")
    return {
        "why_key_works": _why_key_works(key_reason),
        "why_chosen_fails": chosen_reason,
        "rationale_official": rationale,
        "rationale_paragraphs": paragraphs,
        "rationale_is_official": bool(paragraphs),
        "lesson": lesson,
        "lesson_source": "derived rule" if lesson else "",
    }


def _why_key_works(rationale: str) -> str:
    """First paragraph of the official rationale: why the key works."""
    if not rationale:
        return ""
    return excerpt_sentences(rationale.split("\n")[0], max_chars=300)


def _paragraphs(text: str | None) -> list[str]:
    """Non-empty paragraphs of a stored text, preserving author boundaries.

    Rationales are stored newline-separated. Rendering each paragraph as
    its own block keeps the official text intact — no character-level
    truncation anywhere on the review page. A NULL or empty rationale
    yields no paragraphs for the template's absence guard.
    """
    if not text:
        return []
    return [p.strip() for p in text.split("\n") if p.strip()]


def _logical_skeleton(passage: str) -> list[str]:
    """Best-effort heuristic logical skeleton; labeled as derived in UI.

    Picks the sentences carrying the argumentative spine: claims, contrasts,
    hypotheses and results.
    """
    sentences = re.split(r"(?<=[.!?])\s+", passage.replace("\n", " "))
    picked = []
    patterns = [
        r"\b(however|but|yet|although|while|instead)\b",
        r"\b(hypothes\w+|predict\w*|expect\w*|theoriz\w*|assum\w*)\b",
        r"\b(found|showed|revealed|observed|demonstrated|data)\w*\b",
        r"\b(therefore|thus|consequently|as a result|hence)\b",
        r"\b(most|many|some|few)\b.*\b(but|however)\b",
    ]
    limit = 4
    for s in sentences:
        low = s.lower()
        if any(re.search(p, low) for p in patterns):
            cleaned = s.strip()
            if cleaned and cleaned not in picked:
                picked.append(cleaned)
        if len(picked) >= limit:
            break
    if not picked and sentences:
        picked = [sentences[0].strip()]
    return picked
