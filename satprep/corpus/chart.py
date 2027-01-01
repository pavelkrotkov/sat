"""Decode bank figures locally. No remote resources or active SVG reach a browser."""

import base64
import hashlib
import math
import os
import re
from io import BytesIO
from pathlib import Path

from bs4 import BeautifulSoup

try:
    from PIL import Image, ImageChops
    from resvg_py import svg_to_bytes
except ModuleNotFoundError:
    _AVAILABLE = False
else:
    _AVAILABLE = True

from .bank_images import clean_image

_FONT = Path(__file__).parents[1] / "fonts/CrimsonText-Regular.ttf"
_CASE = {
    name.lower(): name
    for name in (
        "viewBox",
        "patternUnits",
        "patternTransform",
        "patternContentUnits",
        "markerWidth",
        "markerHeight",
        "markerUnits",
        "refX",
        "refY",
        "preserveAspectRatio",
        "clipPathUnits",
        "textLength",
        "lengthAdjust",
        "gradientUnits",
        "gradientTransform",
    )
}
_ELEMENTS = {
    "svg",
    "g",
    "rect",
    "path",
    "polygon",
    "line",
    "circle",
    "text",
    "tspan",
    "defs",
    "pattern",
    "marker",
    "polyline",
    "ellipse",
    "title",
    "desc",
    "clippath",
    "lineargradient",
    "radialgradient",
    "stop",
}


def _static(root):
    for node in [root, *root.find_all(True)]:
        if node.name not in _ELEMENTS:
            raise ValueError("Unsupported SVG content")
        node.name = {
            "clippath": "clipPath",
            "lineargradient": "linearGradient",
            "radialgradient": "radialGradient",
        }.get(node.name, node.name)
        for key, value in list(node.attrs.items()):
            if key.endswith("href") or key.startswith("on") or key == "style":
                raise ValueError("External or active chart content")
            if "url(" in str(value).lower() and not re.fullmatch(r"url\(#[\w.-]+\)", str(value)):
                raise ValueError("Nonlocal chart reference")
            if key in _CASE:
                node[_CASE[key]] = node.attrs.pop(key)


def _bounds(root, pad):
    box = root.get("viewBox")
    if box:
        values = [float(x) for x in re.split(r"[\s,]+", box.strip())]
    else:
        values = [0.0, 0.0, float(root.get("width", "0")), float(root.get("height", "0"))]
    if len(values) != 4 or not all(map(math.isfinite, values)):
        raise ValueError("Invalid chart coordinates")
    x, y, w, h = values
    if not (0 < w <= 2000 and 0 < h <= 2000 and w * h <= 1_500_000):
        raise ValueError("Invalid chart dimensions")
    # Some EQB axis labels extend beyond the original viewBox.
    root["viewBox"] = f"{x - pad} {y - pad} {w + 2 * pad} {h + 2 * pad}"
    root["width"] = str(w + 2 * pad)
    root["height"] = str(h + 2 * pad)


def _render(root, *, pad=24):
    _static(root)
    _bounds(root, pad)
    root["xmlns"] = "http://www.w3.org/2000/svg"
    try:
        return svg_to_bytes(
            svg_string=str(root),
            zoom=3,
            background="white",
            skip_system_fonts=True,
            font_files=[str(_FONT)],
            font_family="Crimson Text",
        )
    except (ValueError, RuntimeError) as exc:
        raise ValueError("Unable to render chart") from exc


def _payload(node):
    if node.name == "svg":
        return _render(node), True
    match = re.fullmatch(
        r"data:image/(png|jpe?g|gif|webp|svg\+xml);base64,(.*)", node.get("src", ""), re.I | re.S
    )
    if not match:
        raise ValueError("Expected embedded image")
    mime = match[1].lower()
    raw = base64.b64decode(re.sub(r"\s+", "", match[2]), validate=True)
    if mime == "svg+xml":
        doc = BeautifulSoup(raw.decode("utf-8"), "html.parser")
        if len(doc.find_all("svg")) != 1:
            raise ValueError("Malformed SVG image")
        return _render(doc.svg), True
    return clean_image(raw, "." + mime)[0], False


def _require_renderer():
    if not _AVAILABLE:
        raise RuntimeError("Chart verification requires uv run --extra bank satprep …")


def verify_asset(data, suffix):
    _require_renderer()
    if suffix == ".svg":
        root = BeautifulSoup(data.decode("utf-8"), "html.parser").svg
        if root is None:
            raise ValueError("Missing SVG root")
        if not root.get("viewbox") and not root.get("width"):
            root["width"], root["height"] = "300", "150"
        data = _render(root, pad=0)
    with Image.open(BytesIO(data)) as im:
        if not im.convert("RGBA").getchannel("A").getbbox():
            raise ValueError("Transparent chart")
        bg = Image.new("RGB", im.size, "white")
        bg.paste(im, mask=im.convert("RGBA").getchannel("A"))
        if not ImageChops.difference(bg, Image.new("RGB", bg.size, "white")).getbbox():
            raise ValueError("Blank chart")


def chart(node):
    _require_renderer()
    raw, vector = _payload(node)
    with Image.open(BytesIO(raw)) as source:
        canvas = Image.new("RGB", source.size, "white")
        rgba = source.convert("RGBA")
        canvas.paste(rgba, mask=rgba.getchannel("A"))
    ink = ImageChops.difference(canvas, Image.new("RGB", canvas.size, "white")).getbbox()
    if not ink or canvas.getcolors(maxcolors=1) is not None:
        raise ValueError("Blank chart")
    if vector:
        left, top, right, bottom = ink
        if min(left, top, canvas.width - right, canvas.height - bottom) < 2:
            raise ValueError("Chart touches render boundary")
        canvas = canvas.crop(
            (
                max(0, left - 12),
                max(0, top - 12),
                right + min(canvas.width - right, 12),
                bottom + min(canvas.height - bottom, 12),
            )
        )
    out = BytesIO()
    canvas.convert("RGBA").save(out, "PNG")
    return out.getvalue()


def publish(images: dict[str, bytes], directory: Path):
    if not images:
        return
    directory.mkdir(parents=True, exist_ok=True)
    for name, pixels in images.items():
        target = directory / name
        try:
            with target.open("xb") as stream:
                stream.write(pixels)
        except FileExistsError:
            if target.is_symlink() or not target.is_file():
                raise ValueError("Invalid bank image destination") from None
        with open(
            target, "rb", opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW)
        ) as stored:
            if stored.read() != pixels:
                raise ValueError("Bank image differs from verified bytes")


def image_record(node, images, index):
    pixels = chart(node)
    name = f"eqb-{hashlib.sha256(pixels).hexdigest()}-figure-{index}.png"
    images[name] = pixels
    return {"kind": "image", "file": name}
