#!/usr/bin/env python3
"""Detect text boxes whose width leaves too little room before FigCraft wraps.

The check runs on figma-map.json plus figcraft-plan.json, before a port state
exists. It measures the literal text with the resolved font face and compares
the glyph advance with the planned box width. A Figma text node can be exactly
as wide as its auto-sized advance; FigCraft's renderer then wraps the last
word, and a clipped parent hides the second line.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from measurement.nodes import first_value
except ImportError:  # package import
    from .measurement.nodes import first_value

DEFAULT_MIN_SLACK = 2.0

PATHS = {
    "text": (
        ("characters",), ("text",), ("value",), ("content",),
        ("properties", "characters"), ("properties", "text"),
        ("style", "characters"), ("explicit", "characters"),
    ),
    "family": (
        ("fontFamily",), ("font", "family"), ("fontName", "family"),
        ("properties", "fontFamily"), ("style", "fontFamily"),
    ),
    "style": (
        ("fontStyle",), ("font", "style"), ("fontName", "style"),
        ("properties", "fontStyle"), ("style", "fontStyle"),
    ),
    "weight": (
        ("fontWeight",), ("properties", "fontWeight"), ("style", "fontWeight"),
    ),
    "size": (
        ("fontSize",), ("font", "size"), ("properties", "fontSize"),
        ("style", "fontSize"),
    ),
    "spacing": (
        ("letterSpacing",), ("properties", "letterSpacing"), ("style", "letterSpacing"),
    ),
    "auto_resize": (
        ("textAutoResize",), ("properties", "textAutoResize"),
        ("textAutoResizeHorizontal",), ("autoResize",),
    ),
    "width": (
        ("geometry", "width"), ("absoluteBounds", "width"), ("width",),
        ("properties", "width"), ("explicit", "width"),
    ),
    "parent": (("parent",), ("parentId",), ("properties", "parent")),
    "font_file": (
        ("fontFile",), ("fontPath",), ("properties", "fontFile"),
        ("properties", "fontPath"),
    ),
    "clip": (("clip",), ("properties", "clip"), ("explicit", "clip"), ("style", "clip")),
    "id": (("figcraftId",), ("id",), ("nodeId",)),
}


def number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, dict):
        value = value.get("value")
    if isinstance(value, (int, float)):
        return float(value)
    match = re.search(r"-?\d+(?:\.\d+)?", str(value))
    return float(match.group(0)) if match else None


def nodes_from(data: Any) -> Dict[str, Dict[str, Any]]:
    if not isinstance(data, dict):
        return {}
    nodes = data.get("nodes", data)
    if isinstance(nodes, list):
        return {
            str(node.get("id") or node.get("key") or index): node
            for index, node in enumerate(nodes) if isinstance(node, dict)
        }
    return {str(key): value for key, value in nodes.items() if isinstance(value, dict)}


def get(node: Dict[str, Any], field: str) -> Any:
    return first_value(node, *PATHS[field])


def family_token(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def font_candidates(family: Any, style: Any, workdir: Optional[Path],
                    explicit: Any = None) -> List[Path]:
    candidates: List[Path] = []
    if explicit:
        path = Path(str(explicit)).expanduser()
        if path.is_file():
            candidates.append(path)
    if workdir:
        fonts = Path(workdir) / "fonts"
        if fonts.is_dir():
            token = family_token(family)
            style_token = family_token(style)
            files = sorted(
                path for path in fonts.iterdir()
                if path.is_file() and path.suffix.lower() in (".ttf", ".otf", ".ttc")
            )
            if token:
                files.sort(key=lambda path: style_token and style_token in family_token(path.stem), reverse=True)
                candidates.extend(path for path in files if token in family_token(path.stem))
            else:
                candidates.extend(files)
    if not candidates and family:
        query = str(family)
        if style:
            query += f":style={style}"
        try:
            completed = subprocess.run(
                ["fc-match", "-f", "%{file}", query],
                capture_output=True, text=True, timeout=5,
            )
            path = Path(completed.stdout.strip())
            if path.is_file():
                candidates.append(path)
        except (OSError, subprocess.SubprocessError):
            pass
    return candidates


def measure_text(path: Path, text: str, size: float, spacing: float = 0.0,
                 style: Any = None) -> Tuple[float, Dict[str, str]]:
    from PIL import ImageFont

    scale = 4
    font = ImageFont.truetype(str(path), max(1, int(round(float(size) * scale))))
    applied = False
    if style:
        wanted = family_token(style)
        try:
            names = {
                family_token(name.decode() if isinstance(name, bytes) else name): name
                for name in font.get_variation_names()
            }
        except (AttributeError, OSError, ValueError, TypeError):
            names = {}
        variation = names.get(wanted)
        if variation is not None:
            try:
                font.set_variation_by_name(variation)
            except (AttributeError, OSError, ValueError, TypeError):
                pass
            else:
                applied = True
    advance = float(font.getlength(text)) / scale
    advance += float(spacing) * max(0, len(text) - 1)
    family, loaded_style = font.getname()
    return advance, {
        "family": str(family),
        "style": str(loaded_style),
        "variableStyleApplied": "true" if applied else "false",
    }


def resolve_font(family: Any, style: Any, workdir: Optional[Path],
                 explicit: Any = None) -> Tuple[Optional[Path], Dict[str, Any]]:
    for path in font_candidates(family, style, workdir, explicit):
        try:
            from PIL import ImageFont
            loaded_family, loaded_style = ImageFont.truetype(str(path), 12).getname()
        except Exception as exc:
            continue
        info = {
            "path": str(path),
            "family": str(loaded_family),
            "style": str(loaded_style),
            "source": "explicit" if explicit and Path(str(explicit)) == path else "font",
        }
        wanted = family_token(family)
        found = family_token(loaded_family)
        if wanted and wanted not in found and found not in wanted:
            info["error"] = f"font family fallback: wanted {family}, loaded {loaded_family}"
            continue
        return path, info
    return None, {"error": "no matching font file; install the face in <workdir>/fonts"}


def _parent_clip(figma_nodes: Dict[str, Dict[str, Any]], source: Dict[str, Any]) -> Optional[bool]:
    parent_ref = get(source, "parent")
    if parent_ref is None:
        return None
    parent = figma_nodes.get(str(parent_ref))
    return None if parent is None else bool(get(parent, "clip"))


def check(figma: Dict[str, Any], plan: Dict[str, Any],
          workdir: Optional[Path] = None, min_slack: float = DEFAULT_MIN_SLACK,
          resolver: Optional[Callable[..., Tuple[Optional[Path], Dict[str, Any]]]] = None,
          measurer: Optional[Callable[..., Tuple[float, Dict[str, str]]]] = None
          ) -> Dict[str, Any]:
    figma_nodes = nodes_from(figma)
    plan_nodes = nodes_from(plan)
    resolve = resolver or resolve_font
    measure = measurer or measure_text
    risks: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    checked = 0

    for key, target in plan_nodes.items():
        ref = first_value(target, ("figmaRef",), ("figma", "id"), ("ref",), ("source",))
        source = figma_nodes.get(str(ref)) if ref is not None else None
        if source is None:
            skipped.append({"key": str(key), "reason": "missing figmaRef or source node"})
            continue
        text = get(target, "text")
        if text is None:
            text = get(source, "text")
        if text is None or str(text) == "":
            continue
        checked += 1
        text = str(text)
        box_width = number(get(target, "width"))
        if box_width is None:
            box_width = number(get(source, "width"))
        declared_family = get(source, "family") or get(target, "family")
        declared_style = get(source, "style") or get(target, "style")
        if not declared_style:
            declared_style = get(source, "weight") or get(target, "weight")
        size = number(get(source, "size"))
        if size is None:
            size = number(get(target, "size"))
        spacing = number(get(source, "spacing"))
        if spacing is None:
            spacing = number(get(target, "spacing")) or 0.0
        if size is None or box_width is None:
            risks.append({
                "key": str(key), "figmaRef": str(ref), "text": text,
                "status": "not-computed",
                "reasons": ["missing font size or planned text box width"],
            })
            continue

        explicit = get(target, "font_file") or get(source, "font_file")
        font_path, font_info = resolve(declared_family, declared_style, workdir, explicit)
        if font_path is None:
            risks.append({
                "key": str(key), "figmaRef": str(ref), "text": text,
                "status": "not-computed",
                "font": font_info,
                "reasons": [str(font_info.get("error", "font unresolved"))],
            })
            continue

        advance, loaded = measure(font_path, text, size, spacing, declared_style)
        slack = box_width - advance
        auto_resize = str(get(source, "auto_resize") or get(target, "auto_resize") or "none")
        clip = _parent_clip(figma_nodes, source)
        reasons: List[str] = []
        hard = False
        if auto_resize.lower() in ("none", "fixed", "", "0", "false"):
            if advance > box_width:
                reasons.append("glyph advance exceeds planned box width")
                hard = True
            elif slack < min_slack:
                reasons.append(
                    f"slack {slack:.3f}px below minimum {min_slack:.3f}px"
                )
                hard = True
        loaded_family = family_token(loaded.get("family"))
        wanted_family = family_token(declared_family)
        if wanted_family and loaded_family and wanted_family not in loaded_family \
                and loaded_family not in wanted_family:
            reasons.append(
                f"font family mismatch: declared {declared_family}, loaded {loaded.get('family')}"
            )
            hard = True
        loaded_style = family_token(loaded.get("style"))
        wanted_style = family_token(declared_style)
        if wanted_style and loaded_style and wanted_style != loaded_style:
            reasons.append(
                f"font style mismatch: declared {declared_style}, loaded {loaded.get('style')}"
            )
        if hard and clip:
            reasons.append("parent clip hides a wrapped line")
        if not reasons:
            continue

        status = "fail" if hard else "review"
        risks.append({
            "key": str(key),
            "figmaRef": str(ref),
            "figcraftId": get(target, "id"),
            "text": text,
            "status": status,
            "boxWidth": box_width,
            "measuredWidth": round(advance, 3),
            "slack": round(slack, 3),
            "letterSpacing": spacing,
            "textAutoResize": auto_resize,
            "parentClip": clip,
            "declared": {
                "fontFamily": declared_family,
                "fontStyle": declared_style,
                "fontSize": size,
            },
            "font": font_info,
            "reasons": reasons,
            "recommendation": (
                "Verify the exact face and style first. If they match, keep x/y and "
                f"give the text at least {min_slack:.3f}px of extra horizontal room "
                f"(box width >= {int(advance + min_slack + 0.999)}px), or use "
                "textAutoResize widthAndHeight."
            ),
        })

    statuses = {item["status"] for item in risks}
    if "fail" in statuses:
        overall = "fail"
    elif "not-computed" in statuses:
        overall = "not-computed"
    elif "review" in statuses:
        overall = "review"
    else:
        overall = "pass"
    return {
        "status": overall,
        "minSlack": float(min_slack),
        "checked": checked,
        "skipped": skipped,
        "risks": sorted(risks, key=lambda item: (item.get("slack", 0), str(item["key"]))),
        "notes": [
            "Measured advance uses the resolved font file, fontSize and letterSpacing. "
            "Figma can auto-size a text box to exactly the glyph advance; FigCraft may wrap "
            "the same string and a clipped parent hides the second line.",
        ],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--figma-map", required=True)
    parser.add_argument("--plan", required=True)
    parser.add_argument("--workdir", help="defaults to the figma-map parent directory")
    parser.add_argument("--min-slack", type=float, default=DEFAULT_MIN_SLACK)
    parser.add_argument("--out")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    map_path = Path(args.figma_map).expanduser().resolve()
    plan_path = Path(args.plan).expanduser().resolve()
    with map_path.open(encoding="utf-8") as handle:
        figma = json.load(handle)
    with plan_path.open(encoding="utf-8") as handle:
        plan = json.load(handle)
    workdir = Path(args.workdir).expanduser().resolve() if args.workdir else map_path.parent
    report = check(figma, plan, workdir=workdir, min_slack=args.min_slack)
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.out:
        output = Path(args.out).expanduser().resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text, encoding="utf-8")
    print(text, end="")
    return 1 if report["status"] in ("fail", "not-computed") else 0


if __name__ == "__main__":
    raise SystemExit(main())
