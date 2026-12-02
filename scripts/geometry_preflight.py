#!/usr/bin/env python3
"""Check FigCraft layers against Figma metadata before pixel comparison.

The design context contains CSS classes and layout hints. Figma metadata and
build-spec geometry are the source of truth for explicit boxes, fills, text
weight and asset targets. This check catches placement mistakes that a pixel
percentage alone cannot explain.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

VERSION = 1
WEIGHTS = {
    "Thin": 100, "ExtraLight": 200, "Light": 300, "Regular": 400,
    "Medium": 500, "SemiBold": 600, "Bold": 700, "ExtraBold": 800,
    "Black": 900,
}


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        match = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)(?:px)?\s*", value)
        if match:
            return float(match.group(1))
    return None


def canonical_weight(value: Any) -> Optional[int]:
    raw = str(value or "").strip()
    if raw.isdigit():
        return int(raw)
    compact = re.sub(r"[\s_-]+", "", raw).lower()
    for name, weight in WEIGHTS.items():
        if re.sub(r"[\s_-]+", "", name).lower() == compact:
            return weight
    return None


def flatten_figcraft(tree: Dict[str, Any]) -> Dict[int, Dict[str, Any]]:
    flat: Dict[int, Dict[str, Any]] = {}

    def walk(node: Dict[str, Any], parent: Optional[int]) -> None:
        layer_id = node.get("id")
        if not isinstance(layer_id, int):
            return
        flat[layer_id] = {
            "id": layer_id,
            "parent": parent,
            "name": node.get("name") or "",
            "type": node.get("type") or "",
            "explicit": node.get("explicit") or {},
        }
        for child in node.get("children") or []:
            if isinstance(child, dict):
                walk(child, layer_id)

    for root in tree.get("nodes") or []:
        if isinstance(root, dict):
            walk(root, None)
    return flat


def descendant_ids(layer_id: int, flat: Dict[int, Dict[str, Any]]) -> Iterable[int]:
    children: Dict[Optional[int], List[int]] = {}
    for node_id, node in flat.items():
        children.setdefault(node.get("parent"), []).append(node_id)
    stack = [layer_id]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(children.get(current, []))


def fills_of(explicit: Dict[str, Any]) -> List[Dict[str, Any]]:
    fills = explicit.get("fills") or []
    return [fill for fill in fills if isinstance(fill, dict)]


def fill_colors(fills: List[Dict[str, Any]]) -> List[str]:
    return [str(fill.get("color")).upper() for fill in fills
            if fill.get("color") is not None]


def has_image(layer_id: int, flat: Dict[int, Dict[str, Any]]) -> bool:
    for node_id in descendant_ids(layer_id, flat):
        node = flat.get(node_id)
        if not node:
            continue
        for fill in fills_of(node["explicit"]):
            if fill.get("type") == "image" or fill.get("image"):
                return True
    return False


def run(args: argparse.Namespace) -> Dict[str, Any]:
    figma = load_json(args.figma_map)
    figcraft = load_json(args.figcraft_context)
    build_result = load_json(args.build_result)
    ids = build_result.get("ids") or {}
    flat = flatten_figcraft(figcraft)
    build_spec = load_json(args.build_spec) if args.build_spec.is_file() else {}
    plan = load_json(args.plan) if args.plan.is_file() else {}
    placement = load_json(args.asset_placement) if args.asset_placement.is_file() else {}
    placed_assets = {
        str(item.get("asset")) for item in placement.get("placements") or []
        if isinstance(item, dict) and item.get("asset")
    } if placement.get("status") == "pass" else set()
    kinds = {item.get("figmaRef"): item.get("kind")
             for item in build_spec.get("nodes") or []}
    layout_sources = {ref: node.get("layoutSource")
                      for ref, node in (plan.get("nodes") or {}).items()}
    figma_nodes = figma.get("nodes") or {}
    root_ref = str((figma.get("source") or {}).get("nodeId") or "")
    parent_refs = {node.get("parentRef") or node.get("parent")
                   for node in figma_nodes.values()}

    failures: List[str] = []
    checked = {"geometry": 0, "fills": 0, "textWeight": 0, "assets": 0}
    skipped = {"unmapped": 0, "noFigcraftNode": 0, "noGeometry": 0}

    for ref, node in figma_nodes.items():
        layer_id = ids.get(ref)
        if not isinstance(layer_id, int):
            skipped["unmapped"] += 1
            continue
        layer = flat.get(layer_id)
        if not layer:
            skipped["noFigcraftNode"] += 1
            continue
        explicit = layer["explicit"]
        label = f"{ref} -> {layer_id} {node.get('name') or layer['name']}".strip()

        geometry = node.get("geometry") or {}
        axes = {key: number(geometry.get(key)) for key in ("x", "y", "width", "height")}
        if all(value is not None for value in axes.values()):
            checked["geometry"] += 1
            for axis, expected in axes.items():
                actual = number(explicit.get(axis))
                if actual is None:
                    failures.append(f"{label}: missing {axis}, expected {expected}")
                elif abs(actual - float(expected)) > args.tolerance:
                    failures.append(
                        f"{label}: {axis} {actual} != Figma {expected}")
        else:
            skipped["noGeometry"] += 1

        properties = node.get("properties") or {}
        has_text = bool(node.get("text") or properties.get("characters"))
        kind = kinds.get(ref) or ("text" if has_text else "frame")
        if kind == "shape" and (ref in parent_refs or layout_sources.get(ref)):
            kind = "frame"
        is_text = kind == "text"
        no_text_layer = not has_text and str(node.get("name") or layer["name"]).strip().lower() == "text"
        expected_fills = properties.get("fills") or []
        if kind == "frame" and layout_sources.get(ref):
            expected_fills = []
        actual_fills = fills_of(explicit)
        checked["fills"] += 1
        if is_text:
            if not has_text:
                pass
            else:
                expected_color = (expected_fills[0].get("color") if expected_fills
                                  and isinstance(expected_fills[0], dict) else "#0A0A0A")
                actual_colors = fill_colors(actual_fills)
                if actual_colors and actual_colors[0] != str(expected_color).upper():
                    failures.append(
                        f"{label}: text color {actual_colors[0]} != Figma {expected_color}")
        elif no_text_layer:
            pass
        else:
            expected_colors = [str(fill.get("color")).upper()
                               for fill in expected_fills if isinstance(fill, dict)
                               and fill.get("color")]
            actual_colors = fill_colors(actual_fills)
            if expected_colors:
                if expected_colors[0] not in actual_colors:
                    failures.append(
                        f"{label}: fill {actual_colors or 'none'} != Figma {expected_colors[0]}")
            elif actual_fills and not (ref == root_ref and actual_colors == ["#FFFFFF"]):
                failures.append(
                    f"{label}: frame has fills {actual_colors}; Figma has none")

        if is_text:
            expected_weight = canonical_weight(
                properties.get("fontWeight") or properties.get("fontStyle"))
            if expected_weight is not None:
                actual_weight = canonical_weight(explicit.get("fontWeight")
                                                 or explicit.get("fontStyle"))
                checked["textWeight"] += 1
                if actual_weight != expected_weight:
                    failures.append(
                        f"{label}: fontWeight {actual_weight} != Figma {expected_weight}")


    asset_map = load_json(args.asset_map) if args.asset_map.is_file() else {}
    for name, asset in (asset_map.get("assets") or {}).items():
        if not isinstance(asset, dict):
            continue
        ref = asset.get("nodeRef")
        layer_id = ids.get(ref)
        if not isinstance(layer_id, int):
            continue
        checked["assets"] += 1
        key = name if "@" in name else f"{name}@{ref}"
        if key in placed_assets:
            continue
        if not has_image(layer_id, flat):
            failures.append(f"{ref} -> {layer_id}: missing asset {name}")

    report = {
        "version": VERSION,
        "status": "fail" if failures else "pass",
        "tolerance": args.tolerance,
        "checked": checked,
        "skipped": skipped,
        "failures": failures,
        "evidence": {
            "figmaMap": str(args.figma_map.resolve()),
            "figcraftContext": str(args.figcraft_context.resolve()),
            "buildResult": str(args.build_result.resolve()),
            "buildSpec": str(args.build_spec.resolve()),
            "plan": str(args.plan.resolve()),
            "assetMap": str(args.asset_map.resolve()),
            "assetPlacement": str(args.asset_placement.resolve()),
        },
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True, type=Path)
    parser.add_argument("--figma-map", type=Path)
    parser.add_argument("--figcraft-context", type=Path)
    parser.add_argument("--build-result", type=Path)
    parser.add_argument("--build-spec", type=Path)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--asset-map", type=Path)
    parser.add_argument("--asset-placement", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--tolerance", type=float, default=0.75)
    args = parser.parse_args()
    workdir = args.workdir.resolve()
    args.figma_map = (args.figma_map or workdir / "figma-map.json").resolve()
    args.figcraft_context = (args.figcraft_context or workdir / "figcraft-context.json").resolve()
    args.build_result = (args.build_result or workdir / "build-result.json").resolve()
    args.build_spec = (args.build_spec or workdir / "build-spec.json").resolve()
    args.plan = (args.plan or workdir / "figcraft-plan.json").resolve()
    args.asset_map = (args.asset_map or workdir / "asset-map.json").resolve()
    args.asset_placement = (args.asset_placement or workdir / "asset-placement.json").resolve()
    args.out = (args.out or workdir / "geometry-preflight.json").resolve()
    report = run(args)
    print(json.dumps({
        "status": report["status"],
        "checked": report["checked"],
        "failures": report["failures"][:5],
        "report": str(args.out),
    }, indent=2))
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
