"""Verify question visuals before publishing any image or referencing it in SQLite."""

import hashlib
import json
import re
from html import unescape
from pathlib import Path

from bs4 import BeautifulSoup

from . import chart
from .fingerprint import fingerprint
from .questions import _VISUAL_PROMPT

#: Sanitized visual records look like {'kind': 'table', 'html': '<table …>'}
#: or {'kind': 'image', 'file': 'eqb-…-figure-1.svg'}. The template renders
#: table html with |safe — sanitization here is the ONLY reason that is
#: acceptable, so the output must be structurally limited to the allowlist.
_TABLE_ALLOWED_TAGS = {
    "table",
    "caption",
    "thead",
    "tbody",
    "tfoot",
    "tr",
    "th",
    "td",
    "col",
    "colgroup",
}
_TABLE_ALLOWED_ATTRS = {
    "th": {"scope", "colspan", "rowspan"},
    "td": {"colspan", "rowspan", "headers"},
    "col": {"span"},
}
#: Inline formatting the EQB wraps around cell values. These are unwrapped —
#: the tag is removed but its text is kept, so a cell written as
#: <td><p>3.1</p></td> or <td><strong>3.1</strong></td> still yields "3.1".
#: Only content-bearing dangerous tags (script/style) are decomposed whole.
_TABLE_UNWRAP_TAGS = {
    "p",
    "div",
    "span",
    "em",
    "strong",
    "b",
    "i",
    "u",
    "sub",
    "sup",
    "br",
    "ul",
    "ol",
    "li",
}
_TABLE_DANGEROUS_TAGS = {"script", "style"}


def _table_id_map(table, id_prefix: str) -> dict[str, str]:
    id_map: dict[str, str] = {}
    for index, th in enumerate(table.find_all("th"), 1):
        source = th.get("id")
        if isinstance(source, str) and source:
            id_map[source] = f"{id_prefix}-th-{index}"
    return id_map


def _attr_value(raw: object) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, (list, tuple)):
        return " ".join(str(part) for part in raw if part is not None)
    return str(raw)


def _normalize_table_attr(tag, attr: str, id_map: dict[str, str]) -> None:
    value = _attr_value(tag.get(attr))
    if tag.name == "th" and attr == "id" and value in id_map:
        tag["id"] = id_map[value]
        return
    if attr == "headers":
        tokens = [id_map[token] for token in value.split() if token in id_map]
        if tokens:
            tag["headers"] = " ".join(tokens)
        else:
            del tag["headers"]
        return
    if tag.name == "th" and attr == "scope":
        if value.lower() not in {"row", "col", "rowgroup", "colgroup"}:
            del tag["scope"]
        return
    if attr not in _TABLE_ALLOWED_ATTRS.get(tag.name, set()) or not re.fullmatch(
        r"[1-9][0-9]*", value or ""
    ):
        del tag[attr]


def _normalize_table_tag(tag, id_map: dict[str, str]) -> None:
    if tag.name in _TABLE_DANGEROUS_TAGS:
        tag.decompose()
        return
    if tag.name not in _TABLE_ALLOWED_TAGS:
        if tag.name in _TABLE_UNWRAP_TAGS:
            if tag.name == "br":
                tag.replace_with(" ")
            else:
                tag.unwrap()
        elif tag.name == "img":
            alt = tag.get("alt")
            if isinstance(alt, str) and alt:
                tag.replace_with(alt)
            else:
                tag.decompose()
        else:
            tag.decompose()
        return
    for attr in list(tag.attrs):
        _normalize_table_attr(tag, attr, id_map)


def sanitize_table(html: str, id_prefix: str = "eqb") -> str | None:
    """Reduce arbitrary `<table>` markup to a safe, accessible subset.

    Issue #46: the EQB embeds data tables as real `<figure class="table">`
    HTML. Persisting them as first-class visuals needs a representation that
    is safe to render with `|safe` in Jinja — the allowlist is the whole
    point: only table-structure tags survive, every attribute except the
    layout ones below is dropped, and no script/style/event/URL content
    (or nested markup) can ride along.

    Cell values wrapped in harmless inline markup (`<p>`, `<strong>`,
    `<sup>`…) are unwrapped so their text survives; only dangerous
    content-bearing tags (`script`/`style`) are decomposed whole.
    `id_prefix` distinguishes the header ids of one table from another so
    several tables in a question never collide on duplicate DOM ids.

    Returns a normalized `<table>…</table>` string with cells' visible text,
    or None when the markup contains no table at all.
    """
    if not html:
        return None
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table")
    if table is None:
        return None
    id_map = _table_id_map(table, id_prefix)
    # Process the root <table> element together with its descendants: the
    # root carries its own attributes that the descendant pass would miss.
    for tag in [table, *table.find_all(True)]:
        _normalize_table_tag(tag, id_map)
    # Tables whose cells carry no text (or whose structure collapsed to
    # nothing) are useless to a student; skip rather than persist a husk.
    if not any((tag.get_text(strip=True)) for tag in table.find_all(["th", "td"])):
        return None
    return str(table)


_SUPERSCRIPTS = str.maketrans("0123456789+-", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻")
_SUBSCRIPTS = str.maketrans("0123456789+-", "₀₁₂₃₄₅₆₇₈₉₊₋")


def _grid(table):
    return [
        (cell.name, " ".join(cell.get_text().split()), cell.get("rowspan"), cell.get("colspan"))
        for cell in table.select("caption,tr,td,th")
    ]


def verified_table(table, prefix):
    if table.select_one("table,svg,img,script,style") or not table.select_one("tr td, tr th"):
        raise ValueError("Unsupported or empty table")
    for alternative in table.select(".sr-only"):
        visible = alternative.find_previous_sibling()
        if visible and visible.get("aria-hidden") == "true":
            alternative.decompose()
    for block in table.select("p,div,li,ul,ol"):
        block.insert_before(" ")
        block.insert_after(" ")
    for br in table.select("br"):
        br.replace_with(" ")
    for tag in table.select("sup,sub"):
        if not re.fullmatch(r"[0-9+-]+", tag.text):
            raise ValueError("Unsupported table exponent or subscript")
        tag.replace_with(tag.text.translate(_SUPERSCRIPTS if tag.name == "sup" else _SUBSCRIPTS))
    html = sanitize_table(str(table), id_prefix=prefix)
    if not html or _grid(table) != _grid(BeautifulSoup(html, "html.parser").table):
        raise ValueError("Table values or layout lost during sanitization")
    return html


def _part(raw, visuals, assets):
    if not re.search(r"</?[a-zA-Z][\w:-]*\b", raw):
        return unescape(raw)
    doc = BeautifulSoup(raw, "html.parser")
    for figure in doc.select("figure"):
        if not figure.select_one("table,svg,img"):
            raise ValueError("Unsupported figure")
        for alt in figure.select('[aria-label^="Long description for"], .sr-only'):
            if alt.name == "div" and not alt.select_one("table,svg,img"):
                alt.decompose()
    for node in doc.select("table,svg,img"):
        if node.name == "table":
            html = verified_table(node, f"eqb-t{len(visuals)}")
            visuals.append({"kind": "table", "html": html})
        else:
            visuals.append(chart.image_record(node, assets, len(assets) + 1))
        node.replace_with(" ")
    return _prose(doc)


def _prose(doc):
    # Only markup creates lines in HTML. Source wrapping inside a paragraph is whitespace.
    for text in list(doc.strings):
        if "\n" in text or "\r" in text:
            text.replace_with(re.sub(r"\s+", " ", text))
    for br in doc.select("br"):
        br.replace_with("\n")
    for block in doc.select("p,li,blockquote"):
        block.insert_after("\n")
    return "\n".join(
        " ".join(line.split()) for line in doc.get_text(" ").splitlines() if line.strip()
    )


def has_visual_markup(value):
    return bool(re.search(r"<(?:table|svg|img|figure)\b", value, re.I))


def require_visual(stem, visuals):
    if not visuals and _VISUAL_PROMPT.search(" ".join(stem.split())):
        raise ValueError("Question requires a missing visual")


def normalize_media(passage: str, stem: str, directory: Path | None, *, assets=None):
    if assets is None:
        assets = {}
    visuals: list[dict] = []
    clean_passage = _part(passage, visuals, assets)
    clean_stem = _part(stem, visuals, assets)
    require_visual(clean_stem, visuals)
    if directory is not None:
        chart.publish(assets, directory)
    return {
        "passage": clean_passage,
        "stem": clean_stem,
        "visuals": visuals,
        "images": list(assets),
    }


def visual_fingerprint(passage, stem, texts, visuals):
    """Use visible cell values and image digests, independent of generated filenames and header IDs."""
    base = fingerprint(passage, stem, texts)
    if not visuals:
        return base
    content = []
    for item in visuals:
        if item["kind"] == "table":
            content.append(_grid(BeautifulSoup(item["html"], "html.parser").table))
        else:
            content.append(item["file"].removeprefix("eqb-").split("-figure-")[0].split(".")[0])
    return hashlib.sha256((base + json.dumps(content)).encode()).hexdigest()
