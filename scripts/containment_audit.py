#!/usr/bin/env python3
"""Audit visible children against clipping ancestors in a FigCraft context.

``text_fit.py`` checks glyph advance; it cannot tell that a second line is
hidden by a parent with ``clip=true``. This script reads the saved FigCraft
context tree, resolves Figma refs through ``port-state.json`` and reports the
parent boxes that must grow (or the child that must move) before a visual gate
is meaningful. It is a diagnostic, not a replacement for text_fit.py.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

Rect = Dict[str, float]


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def context_roots(data: Any) -> List[Dict[str, Any]]:
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if not isinstance(data, dict):
        return []
    for key in ("nodes", "components"):
        value = data.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return [data] if data.get("id") is not None else []


def absolute_rect(node: Dict[str, Any], parent: Optional[Rect]) -> Rect:
    """Return an absolute x/y/width/height rect for one context node."""
    bounds = node.get("absoluteBounds")
    if isinstance(bounds, dict):
        return {key: number(bounds.get(key)) for key in ("x", "y", "width", "height")}
    if isinstance(bounds, (list, tuple)) and len(bounds) == 4:
        return dict(zip(("x", "y", "width", "height"), (number(v) for v in bounds)))
    origin_x = parent["x"] if parent else 0.0
    origin_y = parent["y"] if parent else 0.0
    return {
        "x": origin_x + number(node.get("x")),
        "y": origin_y + number(node.get("y")),
        "width": number(node.get("width")),
        "height": number(node.get("height")),
    }


def flatten_context(data: Any) -> List[Dict[str, Any]]:
    """Walk the context tree and record each node's id, parent and abs rect."""
    records: List[Dict[str, Any]] = []

    def walk(node: Dict[str, Any], parent_id: Optional[str], parent_rect: Optional[Rect]) -> None:
        rect = absolute_rect(node, parent_rect)
        node_id = node.get("id")
        if node_id is not None:
            records.append({
                "id": str(node_id),
                "parentId": str(parent_id) if parent_id is not None else None,
                "name": str(node.get("name") or ""),
                "rect": rect,
                "clip": bool(node.get("clip")),
                "visible": node.get("visible", True) is not False,
            })
        for child in node.get("children") or []:
            if isinstance(child, dict):
                walk(child, str(node_id) if node_id is not None else parent_id, rect)

    for root in context_roots(data):
        walk(root, None, None)
    return records


def state_refs(state: Dict[str, Any]) -> Dict[str, str]:
    """FigCraft id -> Figma ref, from port-state nodes or aliases."""
    aliases = state.get("aliases") or state.get("nodes") or {}
    refs: Dict[str, str] = {}
    if isinstance(aliases, dict):
        for ref, record in aliases.items():
            ident = record.get("id") if isinstance(record, dict) else record
            if ident is not None:
                refs[str(ident)] = str(
                    (isinstance(record, dict) and (record.get("figmaRef") or record.get("source")))
                    or ref
                )
    return refs


def map_nodes(mapping: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    nodes = mapping.get("nodes") if isinstance(mapping, dict) else None
    if isinstance(nodes, dict):
        return nodes
    if isinstance(nodes, list):
        return {str(node.get("id") or node.get("figmaRef")): node
                for node in nodes if isinstance(node, dict)}
    return {}


def _overflow(child: Rect, parent: Rect, tolerance: float) -> Dict[str, float]:
    return {
        "left": round(max(0.0, parent["x"] - child["x"]), 3),
        "top": round(max(0.0, parent["y"] - child["y"]), 3),
        "right": round(max(0.0, child["x"] + child["width"]
                           - parent["x"] - parent["width"]), 3),
        "bottom": round(max(0.0, child["y"] + child["height"]
                            - parent["y"] - parent["height"]), 3),
    }


def _round_rect(rect: Rect) -> Rect:
    return {key: round(value, 3) for key, value in rect.items()}


def audit(context: Any, mapping: Dict[str, Any], state: Dict[str, Any],
          tolerance: float = 1.0, slack: float = 4.0) -> Dict[str, Any]:
    records = flatten_context(context)
    by_id = {record["id"]: record for record in records}
    refs = state_refs(state)
    expected = map_nodes(mapping)
    clipped: List[Dict[str, Any]] = []
    checked = 0

    for child in records:
        if (not child["visible"] or child["rect"]["width"] <= 0
                or child["rect"]["height"] <= 0):
            continue
        ref = refs.get(child["id"], "")
        node = expected.get(ref, {}) if ref else {}
        node_geometry = node.get("geometry") or {} if isinstance(node, dict) else {}
        expected_height = number(node_geometry.get("height"), child["rect"]["height"])
        expected_width = number(node_geometry.get("width"), child["rect"]["width"])

        ancestors: Iterable[Dict[str, Any]] = (
            by_id.get(ancestor_id) for ancestor_id in _ancestors(child, by_id)
        )
        for parent in ancestors:
            if not parent or not parent["clip"] or not parent["visible"]:
                continue
            checked += 1
            overflow = _overflow(child["rect"], parent["rect"], tolerance)
            visible_overflow = {side: value for side, value in overflow.items()
                                if value > tolerance}
            if not visible_overflow:
                continue
            needed_bottom = max(child["rect"]["height"], expected_height)
            needed_right = max(child["rect"]["width"], expected_width)
            item = {
                "id": child["id"],
                "name": child["name"],
                "figmaRef": ref or None,
                "parentId": parent["id"],
                "parentName": parent["name"],
                "childBounds": _round_rect(child["rect"]),
                "parentBounds": _round_rect(parent["rect"]),
                "clipped": True,
                "overflow": visible_overflow,
                "recommendedParentHeight": math.ceil(max(
                    parent["rect"]["height"],
                    child["rect"]["y"] + needed_bottom - parent["rect"]["y"] + slack,
                )) if "bottom" in visible_overflow else None,
                "recommendedParentWidth": math.ceil(max(
                    parent["rect"]["width"],
                    child["rect"]["x"] + needed_right - parent["rect"]["x"] + slack,
                )) if "right" in visible_overflow else None,
            }
            clipped.append(item)

    return {
        "status": "fail" if clipped else "pass",
        "tolerance": tolerance,
        "checkedChildren": sum(1 for record in records if record["visible"]),
        "checkedClippingParents": checked,
        "clipped": clipped,
        "notes": [
            "Bounds are absolute; child geometry uses Figma map height/width when "
            "available so a text node measured too small still gets a useful height.",
        ],
    }


def _ancestors(child: Dict[str, Any], by_id: Dict[str, Dict[str, Any]]) -> List[str]:
    result: List[str] = []
    seen = {child["id"]}
    parent_id = child.get("parentId")
    while parent_id and parent_id not in seen:
        result.append(parent_id)
        seen.add(parent_id)
        parent = by_id.get(parent_id)
        parent_id = parent.get("parentId") if parent else None
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True, help="saved FigCraft context JSON")
    parser.add_argument("--figma-map", required=True, help="figma-map.json")
    parser.add_argument("--state", required=True, help="port-state.json")
    parser.add_argument("--out", help="optional JSON report path")
    parser.add_argument("--tolerance", type=float, default=1.0)
    parser.add_argument("--slack", type=float, default=4.0)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    report = audit(
        read_json(Path(args.context).expanduser().resolve()),
        read_json(Path(args.figma_map).expanduser().resolve()),
        read_json(Path(args.state).expanduser().resolve()),
        tolerance=args.tolerance, slack=args.slack,
    )
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.out:
        output = Path(args.out).expanduser().resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text, encoding="utf-8")
    print(text, end="")
    return 1 if report["status"] == "fail" else 0


if __name__ == "__main__":
    raise SystemExit(main())
