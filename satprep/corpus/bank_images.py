"""Reduce permitted bank images to self-contained graphics before packaging."""

import re
from graphlib import TopologicalSorter
from io import BytesIO
from xml.etree import ElementTree

try:
    from PIL import Image, ImageOps
except ModuleNotFoundError:
    _HAS_PILLOW = False
else:
    _HAS_PILLOW = True

_SVG_NS = "http://www.w3.org/2000/svg"
_ELEMENTS = {
    "svg",
    "g",
    "path",
    "rect",
    "circle",
    "ellipse",
    "line",
    "polyline",
    "polygon",
    "text",
    "tspan",
    "defs",
    "clipPath",
    "linearGradient",
    "radialGradient",
    "stop",
}
_ATTRIBUTES = {
    "width",
    "height",
    "viewBox",
    "preserveAspectRatio",
    "transform",
    "x",
    "y",
    "x1",
    "x2",
    "y1",
    "y2",
    "dx",
    "dy",
    "cx",
    "cy",
    "r",
    "rx",
    "ry",
    "d",
    "points",
    "fill",
    "fill-opacity",
    "fill-rule",
    "stroke",
    "stroke-width",
    "stroke-opacity",
    "stroke-linecap",
    "stroke-linejoin",
    "stroke-dasharray",
    "opacity",
    "text-anchor",
    "font-family",
    "font-size",
    "font-style",
    "font-weight",
    "dominant-baseline",
    "clip-path",
    "offset",
    "stop-color",
    "stop-opacity",
    "gradientUnits",
    "gradientTransform",
}
_FORMATS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".gif": "GIF", ".webp": "WEBP"}


_TARGETS = {
    "clip-path": {"clipPath"},
    "fill": {"linearGradient", "radialGradient"},
    "stroke": {"linearGradient", "radialGradient"},
}


def _check_attributes(
    node: ElementTree.Element,
    ids: dict[str, ElementTree.Element],
    refs: list[tuple[ElementTree.Element, str, str]],
) -> None:
    for name, value in node.attrib.items():
        if name == "id" and re.fullmatch(r"[\w-]+", value) and value not in ids:
            node.set("id", f"ref-{len(ids)}")
            ids[value] = node
            continue
        if name not in _ATTRIBUTES or not re.fullmatch(r"[\w .,+%#()\s-]+", value):
            raise ValueError("Unsupported SVG attribute")
        if re.search(r"url\s*\(", value, re.I):
            match = re.fullmatch(r"url\(#([\w-]+)\)", value)
            if not match:
                raise ValueError("Expected a local SVG reference")
            refs.append((node, name, match[1]))


def _parse_svg(data: bytes) -> ElementTree.Element:
    # Parse one encoding only and reject declarations before any DTD can expand.
    text = data.decode("utf-8-sig")
    if "<!" in text or "<?" in text or "\x00" in text:
        raise ValueError("Unexpected SVG declaration")
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError as exc:
        raise ValueError("Invalid bank image format") from exc
    if root.tag not in {"svg", f"{{{_SVG_NS}}}svg"}:
        raise ValueError("Expected SVG root")
    return root


def _validate_clipping(root, refs, ids) -> None:
    targets = {node: ids[ref] for node, name, ref in refs if name == "clip-path"}
    graph = TopologicalSorter()
    for clip in root.iter("clipPath"):
        graph.add(clip, *(targets[node] for node in clip.iter() if node in targets))
    graph.prepare()  # raises CycleError before publication


def _static_svg(data: bytes) -> bytes:
    root = _parse_svg(data)
    ids: dict[str, ElementTree.Element] = {}
    refs: list[tuple[ElementTree.Element, str, str]] = []
    for node in root.iter():
        node.tag = node.tag.removeprefix(f"{{{_SVG_NS}}}")
        if node.tag not in _ELEMENTS:
            raise ValueError("Unsupported SVG element")
        if node.tag not in {"text", "tspan"} and (node.text or "").strip():
            raise ValueError("Unexpected SVG text")
        if (node.tail or "").strip() and node.tag != "tspan":
            raise ValueError("Unexpected SVG tail")
        _check_attributes(node, ids, refs)
    if {ref for _, _, ref in refs} != ids.keys():
        raise ValueError("Missing or unused SVG identifiers")
    for node, name, ref in refs:
        target = ids[ref]
        if target.tag not in _TARGETS.get(name, set()):
            raise ValueError("Invalid SVG reference target")
        node.set(name, f"url(#{target.attrib['id']})")
    _validate_clipping(root, refs, ids)
    root.set("xmlns", _SVG_NS)
    return ElementTree.tostring(root, encoding="utf-8")


def clean_image(data: bytes, suffix: str) -> tuple[bytes, str]:
    if suffix == ".svg":
        return _static_svg(data), suffix
    if not _HAS_PILLOW:
        raise ValueError("Raster figures require the bank extra")
    fmt = _FORMATS.get(suffix)
    if not fmt:
        raise ValueError("Unsupported bank image format")
    try:
        with Image.open(BytesIO(data), formats=[fmt]) as source:
            source.verify()
        # Pillow requires reopening after verify(). Decode the pixels too.
        with Image.open(BytesIO(data), formats=[fmt]) as source:
            if getattr(source, "n_frames", 1) != 1:
                raise ValueError("Expected a single-frame image")
            pixels = ImageOps.exif_transpose(source).convert("RGBA")
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("Invalid bank image format") from exc
    pixels.info.clear()
    output = BytesIO()
    pixels.save(output, "PNG")
    return output.getvalue(), ".png"
