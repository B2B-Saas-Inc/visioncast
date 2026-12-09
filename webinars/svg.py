"""SVG logo uploads: parse, sanitize against an allowlist and re-serialize.

SVG is XML that browsers treat as a document, so an uploaded file could carry
scripts, event handlers, external references (``<image href="https://...">``,
``url(https://...)``, ``@import``) or entity bombs. Nothing from the upload is kept
verbatim: the file is parsed (DOCTYPE and entities refused outright), every element
and attribute is checked against the allowlists below, and the tree is written out
again. Anything not listed is dropped, including comments, processing instructions,
editor metadata (Inkscape, Illustrator) and every non-local reference.

The serving view adds a sandboxing CSP on top (``covers.cover_response``), and pages
show logos with ``<img>``, where browsers never run SVG scripts anyway; the sanitizer
means the stored bytes are safe even when opened directly.
"""
import re
import xml.etree.ElementTree as ET

from django.core.exceptions import ValidationError

SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
XML_NS = "http://www.w3.org/XML/1998/namespace"

MAX_ELEMENTS = 20_000
MAX_DEPTH = 64
MAX_SIDE = 100_000  # stored width/height are informational; clamp absurd viewBoxes

ELEMENTS = frozenset({
    "svg", "g", "defs", "symbol", "use", "switch", "title", "desc", "style",
    "path", "rect", "circle", "ellipse", "line", "polyline", "polygon",
    "text", "tspan", "textPath",
    "linearGradient", "radialGradient", "stop", "clipPath", "mask", "pattern", "marker",
    "filter", "feBlend", "feColorMatrix", "feComponentTransfer", "feComposite", "feFlood",
    "feGaussianBlur", "feMerge", "feMergeNode", "feMorphology", "feOffset", "feDropShadow",
    "feFuncA", "feFuncR", "feFuncG", "feFuncB",
})

ATTRIBUTES = frozenset({
    # core and layout
    "id", "class", "style", "lang", "viewBox", "preserveAspectRatio", "version", "width", "height",
    "x", "y", "x1", "y1", "x2", "y2", "cx", "cy", "r", "rx", "ry", "fx", "fy", "fr", "d", "points",
    "transform", "pathLength", "dx", "dy", "rotate", "textLength", "lengthAdjust", "startOffset",
    "role", "aria-label", "aria-hidden", "focusable",
    # presentation
    "fill", "fill-opacity", "fill-rule", "stroke", "stroke-width", "stroke-opacity", "stroke-linecap",
    "stroke-linejoin", "stroke-miterlimit", "stroke-dasharray", "stroke-dashoffset", "opacity",
    "color", "display", "visibility", "overflow", "clip-path", "clip-rule", "mask", "filter",
    "stop-color", "stop-opacity", "mix-blend-mode", "isolation", "paint-order", "vector-effect",
    "shape-rendering", "text-rendering", "color-interpolation", "color-interpolation-filters",
    "font-family", "font-size", "font-weight", "font-style", "font-variant", "font-stretch",
    "letter-spacing", "word-spacing", "text-anchor", "text-decoration", "dominant-baseline",
    "alignment-baseline", "baseline-shift", "writing-mode", "direction", "unicode-bidi",
    "marker-start", "marker-mid", "marker-end", "flood-color", "flood-opacity", "lighting-color",
    # gradients, patterns, clips, markers
    "gradientUnits", "gradientTransform", "spreadMethod", "offset", "patternUnits",
    "patternContentUnits", "patternTransform", "clipPathUnits", "maskUnits", "maskContentUnits",
    "markerWidth", "markerHeight", "markerUnits", "refX", "refY", "orient",
    # filters
    "filterUnits", "primitiveUnits", "in", "in2", "result", "mode", "type", "values", "operator",
    "k1", "k2", "k3", "k4", "stdDeviation", "edgeMode", "radius", "tableValues", "slope",
    "intercept", "amplitude", "exponent",
})

_URL = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.IGNORECASE | re.DOTALL)
_BAD_CSS = re.compile(r"@import|expression\s*\(|javascript:|behavior\s*:|-moz-binding|\\|<", re.IGNORECASE)
_NUMBER = re.compile(r"^\s*([0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?)\s*(px)?\s*$")


def looks_like_svg(data):
    head = data[:1024].lstrip(b"\xef\xbb\xbf \t\r\n")
    return head.startswith((b"<?xml", b"<svg", b"<!--")) and b"<svg" in data[:4096]


def _safe_value(value):
    """No external references: every ``url(...)`` must point at ``#fragment``."""
    if _BAD_CSS.search(value):
        return False
    return all(m.group(2).strip().startswith("#") for m in _URL.finditer(value))


def _split(tag):
    if tag.startswith("{"):
        ns, _, local = tag[1:].partition("}")
        return ns, local
    return "", tag


def _clean(el, depth, counter):
    if depth > MAX_DEPTH:
        raise ValidationError("That SVG is nested too deeply.")
    counter[0] += 1
    if counter[0] > MAX_ELEMENTS:
        raise ValidationError("That SVG has too many elements; simplify or export it again.")
    for name in list(el.attrib):
        ns, local = _split(name)
        value = el.attrib[name]
        keep = False
        if ns == "" and local in ATTRIBUTES:
            keep = _safe_value(value)
        elif (ns, local) in (("", "href"), (XLINK_NS, "href")):
            keep = value.strip().startswith("#") and _safe_value(value)
        elif (ns, local) == (XML_NS, "space"):
            keep = value in ("default", "preserve")
        if not keep:
            del el.attrib[name]
    for child in list(el):
        ns, local = _split(child.tag) if isinstance(child.tag, str) else (None, None)
        if ns != SVG_NS or local not in ELEMENTS:
            el.remove(child)
            continue
        if local == "style":
            css = "".join(child.itertext())
            if not _safe_value(css):
                el.remove(child)
                continue
            for grandchild in list(child):
                child.remove(grandchild)
            child.text = css
            child.attrib.clear()
            continue
        _clean(child, depth + 1, counter)


def _length(value):
    m = _NUMBER.match(value or "")
    return float(m.group(1)) if m else None


def _size(root):
    width, height = _length(root.get("width")), _length(root.get("height"))
    if not (width and height):
        parts = re.split(r"[\s,]+", (root.get("viewBox") or "").strip())
        try:
            width, height = float(parts[2]), float(parts[3])
        except (IndexError, ValueError):
            width = height = None
    if not (width and height) or width <= 0 or height <= 0:
        raise ValidationError("The SVG needs a viewBox or a width and height so pages can size it.")
    clamp = lambda v: max(1, min(MAX_SIDE, round(v)))  # noqa: E731
    return clamp(width), clamp(height)


def sanitize(data):
    """Return ``(clean_bytes, width, height)`` for an uploaded SVG, or raise ``ValidationError``."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValidationError("Save the SVG as UTF-8 and try again.")
    if re.search(r"<!(DOCTYPE|ENTITY)", text, re.IGNORECASE):
        raise ValidationError("SVGs with a DOCTYPE or entities aren't accepted; export it again without them.")
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        raise ValidationError("That file isn't a valid SVG.")
    if root.tag != f"{{{SVG_NS}}}svg":
        raise ValidationError("That file isn't a valid SVG.")
    _clean(root, 0, [0])
    width, height = _size(root)
    if not root.get("viewBox"):
        root.set("viewBox", f"0 0 {_length(root.get('width')):g} {_length(root.get('height')):g}")
    ET.register_namespace("", SVG_NS)
    ET.register_namespace("xlink", XLINK_NS)
    return ET.tostring(root, encoding="unicode").encode("utf-8"), width, height
