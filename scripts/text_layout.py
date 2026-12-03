#!/usr/bin/env python3
"""Repair text boxes that FigCraft wraps and apply inline run styles.

Figma measures a text layer with its own face, while a port built with a
fallback face can need a wider box for the same characters. The width repair
runs on the plan before the build. Run styles are recorded on the build spec
and applied after the layers exist, because `text.style` works on a range of
an existing text node.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Callable, Optional

try:
    import font_metrics as metrics
    import text_fit as text_fit_module
except ImportError:  # package import
    from . import font_metrics as metrics
    from . import text_fit as text_fit_module

Measure = Callable[[str, Any, Any, Any, Any, Optional[Path]], Optional[float]]


def number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, dict):
        value = value.get("value")
    if isinstance(value, (int, float)):
        return float(value)
    return None


def fallback_measure(text: str, family: Any, style: Any, size: Any,
                     spacing: Any, workdir: Optional[Path]) -> Optional[float]:
    """Measure with the requested face or the nearest installed fallback."""
    candidates = text_fit_module.font_candidates(family or "Inter", style, workdir)
    if not candidates:
        return None
    width, _ = metrics.measure_text(candidates[0], text, float(size or 14),
                                    float(spacing or 0), style)
    return float(width)


def repair_widths(plan: dict[str, Any], workdir: Path, slack: float = 1.0,
                  measure: Optional[Measure] = None) -> dict[str, Any]:
    """Widen text boxes whose glyph advance leaves too little room to fit."""
    measurer = measure or fallback_measure
    nodes = plan.get("nodes")
    if not isinstance(nodes, dict):
        return {"status": "skipped", "checked": 0, "widened": [],
                "reason": "plan has no nodes map"}

    widened: list[dict[str, Any]] = []
    unclipped: list[str] = []
    checked = 0
    for ref, node in nodes.items():
        if not isinstance(node, dict) or node.get("kind") != "text":
            continue
        payload = node.get("payload") or {}
        text = payload.get("text") or {}
        value = text.get("value")
        if not value:
            continue
        checked += 1
        size = number(text.get("fontSize"))
        if size is None:
            continue
        box = number((node.get("geometry") or {}).get("width"))
        if box is None:
            continue
        advance = measurer(str(value), text.get("fontFamily") or "Inter",
                           text.get("fontStyle") or "Regular", size,
                           number(text.get("letterSpacing")) or 0.0, workdir)
        if advance is None or advance <= box - slack:
            continue
        needed = math.ceil(advance + slack)
        node.setdefault("geometry", {})["width"] = needed
        widened.append({"figmaRef": str(ref), "from": box, "to": needed,
                        "measured": round(advance, 3)})

        parent_ref = node.get("parentRef")
        for _ in range(3):
            parent = nodes.get(str(parent_ref)) if parent_ref else None
            if not isinstance(parent, dict):
                break
            parent_width = number((parent.get("geometry") or {}).get("width"))
            if parent_width is None or needed <= parent_width - 2:
                break
            # Changing the ancestor's box would move every sibling that is
            # measured against it. Let the widened label escape the crop
            # instead: that costs one flag and keeps the source geometry.
            parent["_textFitUnclip"] = True
            unclipped.append(str(parent_ref))
            parent_ref = parent.get("parentRef")

    report = {
        "status": "pass" if widened or unclipped else "no-change",
        "checked": checked,
        "widened": widened,
        "unclipped": unclipped,
        "notes": ["Widths use the installed face or its fallback; verify against "
                  "the source face when one is available."],
    }
    return report


def normalize_style_name(value: Any) -> Optional[str]:
    if value is None:
        return None
    name = str(value).strip()
    if name.lower() in ("normal", "regular"):
        return "Regular"
    return name or None


def style_commands(spec: dict[str, Any], ids: dict[str, Any]) -> list[dict[str, Any]]:
    """Build `text.style` commands for ranges that differ from the base run."""
    commands: list[dict[str, Any]] = []
    for node in spec.get("nodes", []):
        if not isinstance(node, dict):
            continue
        runs = node.get("textRuns") or []
        if not isinstance(runs, list) or len(runs) < 2:
            continue
        layer_id = ids.get(str(node.get("figmaRef")))
        if not isinstance(layer_id, int):
            continue
        for run in runs:
            if not isinstance(run, dict):
                continue
            start, end = number(run.get("start")), number(run.get("end"))
            if start is None or end is None or end <= start:
                continue
            style = run.get("style") or {}
            params: dict[str, Any] = {
                "id": layer_id, "start": int(start), "end": int(end),
            }
            color = style.get("color")
            if color:
                params["textFills"] = [{"type": "solid", "color": color}]
            font_style = normalize_style_name(style.get("fontStyle"))
            if font_style:
                params["fontStyle"] = font_style
            weight = number(style.get("fontWeight"))
            if weight is not None:
                params["fontWeight"] = int(weight)
            family = style.get("fontFamily")
            if family:
                params["fontFamily"] = str(family)
            if len(params) > 3:
                commands.append({"command": "text.style", "params": params,
                                 "as": f"textRun{len(commands)}"})
    return commands


def apply_styles(client: Any, commands: list[dict[str, Any]],
                 label: str = "inline text runs") -> dict[str, Any]:
    if not commands:
        return {"status": "no-change", "commands": 0, "results": []}
    results = client.tool("batch", {
        "commands": commands,
        "label": label,
        "onError": "continue",
    })
    if not isinstance(results, list):
        raise RuntimeError(f"batch did not return a result list: {results!r}")
    failed = [item for item in results if isinstance(item, dict) and not item.get("ok")]
    return {"status": "fail" if failed else "pass", "commands": len(commands),
            "failed": len(failed), "results": results}


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True, type=Path)
    parser.add_argument("--plan", default="figcraft-plan.json")
    parser.add_argument("--out", help="write the repair report here as well")
    args = parser.parse_args(argv)

    workdir = args.workdir.resolve()
    plan_path = workdir / args.plan
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    report = repair_widths(plan, workdir)
    plan_path.write_text(json.dumps(plan, indent=2, ensure_ascii=False) + "\n",
                         encoding="utf-8")
    text = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if args.out:
        (workdir / args.out).write_text(text, encoding="utf-8")
    print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
