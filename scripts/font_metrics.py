#!/usr/bin/env python3
"""Measure text with a resolved font face using CLI parameters only.

Use this for ad-hoc measurements and box-width checks. The mapping-file gate
is scripts/text_fit.py; this tool does not need a Figma map or FigCraft plan.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from text_fit import DEFAULT_MIN_SLACK, family_token, measure_text, resolve_font
except ImportError:  # package import
    from .text_fit import DEFAULT_MIN_SLACK, family_token, measure_text, resolve_font


def measure_item(name: Optional[str] = None, text: str = "", family: str = "Inter",
                 style: str = "Regular", size: float = 14.0, spacing: float = 0.0,
                 box_width: Optional[float] = None, workdir: Optional[Path] = None,
                 font_file: Optional[str] = None,
                 min_slack: float = DEFAULT_MIN_SLACK) -> Dict[str, Any]:
    """Measure one string and compare it with an optional planned box width."""
    directory = Path(workdir).expanduser().resolve() if workdir else None
    path, font_info = resolve_font(family, style, directory, font_file)
    item: Dict[str, Any] = {
        "name": name or text,
        "text": text,
        "declaredFamily": family,
        "declaredStyle": style,
        "fontSize": float(size),
        "letterSpacing": float(spacing),
        "boxWidth": None if box_width is None else float(box_width),
        "minSlack": float(min_slack),
        "font": font_info,
    }
    if path is None:
        item.update({
            "status": "not-computed",
            "fontPath": None,
            "fontFamily": None,
            "fontStyle": None,
            "width": None,
            "slack": None,
            "reasons": [str(font_info.get("error", "font unresolved"))],
            "recommendation": "Put the exact font in <workdir>/fonts or pass --font-file.",
        })
        return item

    width, loaded = measure_text(path, text, size, spacing, style)
    reasons: List[str] = []
    hard = False
    wanted_family = family_token(family)
    loaded_family = family_token(loaded.get("family"))
    if wanted_family and loaded_family and wanted_family not in loaded_family \
            and loaded_family not in wanted_family:
        reasons.append(
            f"font family mismatch: declared {family}, loaded {loaded.get('family')}"
        )
        hard = True
    wanted_style = family_token(style)
    loaded_style = family_token(loaded.get("style"))
    if wanted_style and loaded_style and wanted_style != loaded_style:
        reasons.append(
            f"font style mismatch: declared {style}, loaded {loaded.get('style')}"
        )

    slack: Optional[float] = None
    if box_width is not None:
        slack = float(box_width) - width
        if width > float(box_width):
            reasons.append(
                f"glyph advance {width:.3f}px exceeds box width {float(box_width):.3f}px"
            )
            hard = True
        elif slack < float(min_slack):
            reasons.append(
                f"slack {slack:.3f}px below minimum {float(min_slack):.3f}px"
            )
            hard = True
    elif not reasons:
        reasons.append("no box width supplied; measurement only")

    status = "fail" if hard else "pass"
    item.update({
        "status": status,
        "fontPath": str(path),
        "fontFamily": loaded.get("family"),
        "fontStyle": loaded.get("style"),
        "variableStyleApplied": loaded.get("variableStyleApplied", "false"),
        "width": round(width, 3),
        "slack": None if slack is None else round(slack, 3),
        "reasons": reasons,
    })
    if box_width is not None:
        item["recommendation"] = (
            "Verify the face and style first. If they match, use a box width of at "
            f"least {int(width + float(min_slack) + 0.999)}px, or set textAutoResize "
            "to widthAndHeight."
        )
    else:
        item["recommendation"] = "Pass --box-width to check wrapping slack."
    return item


def build_report(args: argparse.Namespace) -> Dict[str, Any]:
    """Build a report from simple flags and repeatable --item JSON overrides."""
    entries: List[Dict[str, Any]] = []
    for raw in args.item:
        override = json.loads(raw)
        if not isinstance(override, dict):
            raise ValueError("--item must be a JSON object")
        entries.append(override)

    box_widths = args.box_width or []
    texts = list(args.texts) + list(args.text or [])
    for index, text in enumerate(texts):
        width = None
        if len(box_widths) == 1:
            width = box_widths[0]
        elif index < len(box_widths):
            width = box_widths[index]
        entries.append({"text": text, "boxWidth": width})

    if not entries:
        raise ValueError("pass a text argument, --text, or --item")

    defaults = {
        "family": args.family,
        "style": args.style,
        "size": args.size,
        "spacing": args.spacing,
        "workdir": args.workdir,
        "fontFile": args.font_file,
        "minSlack": args.min_slack,
    }
    items: List[Dict[str, Any]] = []
    for entry in entries:
        merged = dict(defaults)
        merged.update(entry)
        items.append(measure_item(
            name=merged.get("name"),
            text=str(merged.get("text", "")),
            family=str(merged.get("family")),
            style=str(merged.get("style")),
            size=float(merged.get("size")),
            spacing=float(merged.get("spacing", 0.0)),
            box_width=merged.get("boxWidth") if merged.get("boxWidth") is not None else None,
            workdir=merged.get("workdir"),
            font_file=merged.get("fontFile"),
            min_slack=float(merged.get("minSlack")),
        ))
    statuses = {item["status"] for item in items}
    if "fail" in statuses:
        overall = "fail"
    elif "not-computed" in statuses:
        overall = "not-computed"
    else:
        overall = "pass"
    return {"status": overall, "items": items}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("texts", nargs="*", help="text strings to measure")
    parser.add_argument("--text", action="append", default=[], help="repeatable text")
    parser.add_argument("--item", action="append", default=[],
                        help='repeatable JSON object, e.g. \'{"text":"Education","boxWidth":66}\'')
    parser.add_argument("--family", default="Inter")
    parser.add_argument("--style", default="Regular")
    parser.add_argument("--size", type=float, default=14.0)
    parser.add_argument("--spacing", type=float, default=0.0)
    parser.add_argument("--workdir", help="font lookup uses <workdir>/fonts")
    parser.add_argument("--font-file", help="explicit .ttf/.otf/.ttc path")
    parser.add_argument("--box-width", type=float, action="append", default=[])
    parser.add_argument("--min-slack", type=float, default=DEFAULT_MIN_SLACK)
    parser.add_argument("--out", help="write the JSON report here as well")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
        return 2
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.out:
        output = Path(args.out).expanduser().resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text, encoding="utf-8")
    print(text, end="")
    return 1 if report["status"] in ("fail", "not-computed") else 0


if __name__ == "__main__":
    raise SystemExit(main())
