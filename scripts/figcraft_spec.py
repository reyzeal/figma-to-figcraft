#!/usr/bin/env python3
"""Small reusable helpers for building FigCraft node trees in Python.

The functions return plain dicts matching the `create_node` argument shape, so
they can be printed, stored as JSON, or passed straight to `mcp_client.Client`.
They deliberately contain no project-specific geometry.
"""

import json
import re
from pathlib import Path

WEIGHTS = {
    "Thin": 100,
    "ExtraLight": 200,
    "Light": 300,
    "Regular": 400,
    "Italic": 400,
    "Medium": 500,
    "SemiBold": 600,
    "Bold": 700,
    "ExtraBold": 800,
    "Black": 900,
}

PATH_RE = re.compile(r'<path\b[^>]*\sd="([^"]+)"')
FILL_RE = re.compile(r'\sfill="([^"]+)"')

TEXT_ALIGNS = ("left", "center", "right")
TEXT_VALIGNS = ("top", "middle", "bottom")


def normalize_weight(value):
    """Resolve Figma style names and numeric weights to a canonical key."""
    raw = str(value).strip()
    if raw.isdigit():
        number = int(raw)
        return next((name for name, weight in WEIGHTS.items()
                     if weight == number), "Regular")
    compact = re.sub(r"[\s_-]+", "", raw).lower()
    return next((name for name in WEIGHTS
                 if re.sub(r"[\s_-]+", "", name).lower() == compact),
                "Regular")


def frame(name, x, y, width, height, children=None, **props):
    """Return a frame node spec. `props` become create_node properties."""
    node = {
        "type": "frame",
        "name": name,
        "x": x,
        "y": y,
        "width": width,
        "height": height,
        "props": props,
    }
    if children:
        node["children"] = children
    return node


def text(name, x, y, width, height, value, size=14, weight="Regular",
         color="#0A0A0A", line_height=20, font_family="Inter",
         letter_spacing=0, align=None, valign=None):
    """Return a text node spec with explicit size, line height and weight.

    `align`/`valign` are optional so existing specs stay unchanged. `valign`
    uses FigCraft values `top|middle|bottom`; `center` is invalid.
    """
    if align is not None and align not in TEXT_ALIGNS:
        raise ValueError(
            f"align must be one of {', '.join(TEXT_ALIGNS)} (got {align!r})"
        )
    if valign is not None and valign not in TEXT_VALIGNS:
        raise ValueError(
            f"valign must be one of {', '.join(TEXT_VALIGNS)}; "
            f"use 'middle', not 'center' (got {valign!r})"
        )
    canonical_weight = normalize_weight(weight)
    props = {
        "fontFamily": font_family,
        "fontStyle": weight,
        "fontWeight": WEIGHTS[canonical_weight],
        "fontSize": size,
        "lineHeight": f"{line_height}px",
        "letterSpacing": letter_spacing,
        "textAutoResize": "none",
        "fills": [color],
    }
    if align is not None:
        props["textAlign"] = align
    if valign is not None:
        props["textAlignVertical"] = valign
    return {
        "type": "text",
        "name": name,
        "x": x,
        "y": y,
        "width": width,
        "height": height,
        "text": value,
        "props": props,
    }


def vector(name, x, y, width, height, path, color="#0A0A0A", stroke=False,
           stroke_weight=1):
    """Return a vector node spec. Pass a path copied from the SVG asset."""
    props = ({"strokes": [color], "strokeWeight": stroke_weight} if stroke
             else {"fills": [color]})
    return {
        "type": "vector",
        "name": name,
        "x": x,
        "y": y,
        "width": width,
        "height": height,
        "path": path,
        "props": props,
    }


def icon_data(asset_path):
    """Return (path_d, fill_color) from a single-path SVG asset."""
    source = Path(asset_path).read_text(encoding="utf-8")
    match = PATH_RE.search(source)
    if not match:
        raise ValueError(f"{asset_path}: no <path d=\"...\"> found")
    fills = FILL_RE.findall(source)
    fill = next((f for f in fills if f.lower() != "none"), "#0A0A0A")
    return match.group(1), fill


def icon(name, x, y, assets_dir, color=None, width=16, height=16,
         suffix=".svg"):
    """Return a vector node spec from `<assets_dir>/<name><suffix>`."""
    path, fill = icon_data(Path(assets_dir) / f"{name}{suffix}")
    return vector(f"icon-{name}", x, y, width, height, path, color or fill)


def create_tree(client, parent, spec, index=0):
    """Create a whole node tree with one `create_node` call."""
    return client.tool("create_node", {"parent": parent, "index": index,
                                       **spec})


def dump(spec):
    """Pretty-print a node spec, useful with --dry-run."""
    return json.dumps(spec, indent=2, ensure_ascii=False)
