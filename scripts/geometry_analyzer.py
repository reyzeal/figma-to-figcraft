#!/usr/bin/env python3
"""Emit normalized geometry metadata (IR) for every node of a Figma frame.

For each node the IR keeps the measured box, the exact numeric aspect ratio,
the owning parent, the layout mode and sizing behaviour, the raw Figma
constraints, visibility, asset ownership and - where it exists - the bounds
that differ from the frame box:

- vectors: frame box versus painted path bounds (`svg_geometry.analyze_svg`)
- images: frame box versus intrinsic pixel ratio (`image_metrics`-style load)

Contract rules:

- Width and height stay numbers. `aspectRatio` is `width / height`, never a
  rounded string and never 0/None: a zero or unknown side sets it to null so a
  validator can tell "square" from "unmeasurable".
- `frameBox` is what Figma lays out. `intrinsicBox` is what the asset paints.
  The two are not interchangeable and never overwritten.
- Absent values stay absent. A missing constraint is not `NONE`, a missing
  size is not 0.

Example:

    python3 geometry_analyzer.py \\
      --scan /work/dfs-scan.json \\
      --figma-map /work/figma-map.json \\
      --assets /work/assets \\
      --out /work/geometry-metadata.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

VERSION = 1
SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

ASSET_NODE_TYPES = {"VECTOR", "BOOLEAN_OPERATION", "IMAGE"}
KNOWN_CONSTRAINTS = {"LEFT", "RIGHT", "TOP", "BOTTOM", "CENTER", "SCALE",
                     "LEFT_RIGHT", "TOP_BOTTOM", "STRETCH"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


def number(value: Any) -> Optional[float]:
    """Read a value from the scan's `{value, source, raw}` wrapper or a plain number."""
    if isinstance(value, dict):
        return number(value.get("value"))
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text.rstrip("px")) if text.endswith("px") else float(text)
        except ValueError:
            return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def ratio(width: Optional[float], height: Optional[float]) -> Optional[float]:
    if width is None or height is None or width <= 0 or height <= 0:
        return None
    return width / height


def size_of(node: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    position = node.get("position") or {}
    return number(position.get("width")), number(position.get("height"))


def box(x: Optional[float], y: Optional[float], width: Optional[float],
        height: Optional[float]) -> Dict[str, Any]:
    return {"x": x, "y": y, "width": width, "height": height,
            "aspectRatio": ratio(width, height)}


def layout_mode(node: Dict[str, Any]) -> Optional[str]:
    """Figma auto-layout direction: HORIZONTAL, VERTICAL or NONE.

    The metadata XML does not carry the mode, so it comes from the design
    context classes. When the context says nothing, return None instead of
    inventing `NONE`.
    """
    layout = node.get("layout") or {}
    direction = (layout.get("direction") or {}).get("value")
    display = (layout.get("display") or {}).get("value")
    if display is None and direction is None:
        return None
    if str(display or "").startswith(("flex", "inline-flex", "grid", "inline-grid")):
        return "VERTICAL" if direction in ("col", "column", "column-reverse") else "HORIZONTAL"
    return "NONE"


def constraints(node: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """Figma resizing constraints, when the metadata XML states them.

    `get_metadata` does not always emit `constraints`, and when it does it is
    usually the Figma plugin default `left`/`top`. Missing means unknown: it is
    reported as null rather than fabricated as a default.
    """
    attrs = node.get("metaAttrs") or {}
    raw_h = attrs.get("constraintHorizontal") or attrs.get("horizontalConstraint")
    raw_v = attrs.get("constraintVertical") or attrs.get("verticalConstraint")
    if raw_h is None and raw_v is None:
        return None
    return {
        "horizontal": normalize_constraint(raw_h),
        "vertical": normalize_constraint(raw_v),
        "source": "metadata",
    }


def normalize_constraint(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    token = str(value).strip().upper().replace("-", "_").replace(" ", "_")
    return token if token in KNOWN_CONSTRAINTS else str(value).strip() or None


def sizing(node: Dict[str, Any]) -> Dict[str, Optional[str]]:
    """Sizing behaviour from the class-derived layout evidence, when present."""
    look = node.get("_sizing") or {}
    return {"horizontal": look.get("sizingH"), "vertical": look.get("sizingV"),
            "source": look.get("source")}


def asset_entry(node: Dict[str, Any], assets_dir: Optional[Path]) -> Optional[Dict[str, Any]]:
    refs = [asset.get("var") for asset in node.get("assets") or [] if asset.get("var")]
    if not refs:
        return None
    entries = []
    for asset in node.get("assets") or []:
        if not asset.get("var"):
            continue
        path = asset.get("path")
        entry = {"ref": asset.get("var"), "path": path, "local": None,
                 "kind": "unknown", "intrinsicBox": None, "warnings": []}
        if path:
            local = Path(path)
            if not local.is_absolute():
                local = (assets_dir or Path(".")) / local.name
            if local.is_file():
                entry["local"] = str(local)
                measure_asset(entry, local)
        entries.append(entry)
    return {"refs": refs, "entries": entries}


def measure_asset(entry: Dict[str, Any], path: Path) -> None:
    suffix = path.suffix.lower()
    if suffix == ".svg":
        entry["kind"] = "svg"
        try:
            import svg_geometry  # local import: svg test doubles can patch it
            data = svg_geometry.analyze_svg(path)
        except Exception as error:  # noqa: BLE001 - degrade to a warning
            entry["warnings"].append(f"svg-measure-failed: {error}")
            return
        painted = data.get("paintedBox")
        if painted:
            x0, y0, x1, y1 = painted
            entry["intrinsicBox"] = box(x0, y0, x1 - x0, y1 - y0)
            entry["intrinsicBox"]["source"] = "svg-painted-bounds"
        entry["viewBox"] = data.get("viewBox")
        entry["viewBoxAspectRatio"] = ratio(*data.get("viewBox", [0, 0, 0, 0])[2:4])
        if data.get("warnings"):
            entry["warnings"].extend(data["warnings"])
    elif suffix in IMAGE_SUFFIXES:
        entry["kind"] = "raster"
        try:
            from PIL import Image
            with Image.open(path) as image:
                width, height = image.size
        except Exception as error:  # noqa: BLE001 - degrade to a warning
            entry["warnings"].append(f"image-measure-failed: {error}")
            return
        entry["intrinsicBox"] = box(0.0, 0.0, float(width), float(height))
        entry["intrinsicBox"]["source"] = "intrinsic-pixels"


def figma_map_nodes(path: Optional[Path]) -> Dict[str, Dict[str, Any]]:
    """Names, fill types and geometry from figma-map.json, when it exists."""
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    nodes = data.get("nodes") or {}
    return nodes if isinstance(nodes, dict) else {}


def fill_media(mapping: Dict[str, Any]) -> Dict[str, Any]:
    """Classify fill media so a validator knows if the ratio is intrinsic."""
    fills = (mapping.get("properties") or {}).get("fills") or []
    media = []
    for fill in fills:
        if not isinstance(fill, dict):
            continue
        kind = fill.get("type")
        if kind == "image" or fill.get("image"):
            media.append({"type": "image", "fit": fill.get("scaleMode") or fill.get("fit")})
        elif kind == "gradient":
            media.append({"type": "gradient"})
        elif kind == "solid":
            media.append({"type": "solid"})
    return {"fills": media,
            "imageFit": next((item["fit"] for item in media if item["type"] == "image"), None)}


def node_ir(node: Dict[str, Any], by_id: Dict[str, Dict[str, Any]],
            mapping: Dict[str, Dict[str, Any]], assets_dir: Optional[Path]) -> Dict[str, Any]:
    width, height = size_of(node)
    figma_type = str(node.get("figmaType") or "").upper()
    primitive = node.get("primitive")
    gaps = list(node.get("gaps") or [])
    hidden = bool(node.get("hidden"))
    asset = asset_entry(node, assets_dir)
    media = fill_media(mapping)
    is_frame = primitive in ("frame", "section", "component")
    visible = not hidden and not any(
        (by_id.get(ancestor) or {}).get("hidden") for ancestor in ancestor_ids(node, by_id)
    )

    intrinsic: List[Dict[str, Any]] = []
    if asset:
        intrinsic.extend(entry for entry in asset["entries"] if entry.get("intrinsicBox"))
    intrinsic_box = intrinsic[0]["intrinsicBox"] if len(intrinsic) == 1 else None
    geometry_state = "measured"
    if width is None or height is None:
        geometry_state = "missing"
    elif width <= 0 or height <= 0:
        geometry_state = "degenerate"

    entry: Dict[str, Any] = {
        "nodeId": node["id"],
        "rawId": node.get("rawId"),
        "nodeType": figma_type,
        "primitive": primitive,
        "name": node.get("name") or "",
        "parentId": node.get("parentId"),
        "depth": node.get("depth"),
        "dfsIndex": node.get("dfsIndex"),
        "layoutMode": layout_mode(node),
        "sizing": sizing(node),
        "constraints": constraints(node),
        "frameBox": box(number((node.get("position") or {}).get("x")),
                        number((node.get("position") or {}).get("y")),
                        width, height),
        "geometryState": geometry_state,
        # `frameBox` is parent-relative, so a position comparison against a
        # root-space measurement needs the accumulated offset too. Recorded
        # here because this is the only place that still knows the ancestry.
        "absBox": box(number((node.get("position") or {}).get("absX")),
                      number((node.get("position") or {}).get("absY")),
                      width, height),
        "layoutBox": not is_frame or node.get("childIds") == [],
        "isAsset": bool(asset),
        "assets": asset["entries"] if asset else [],
        "fillMedia": media,
        "isVisible": visible,
        "hidden": hidden,
        "childIds": list(node.get("childIds") or []),
        "container": bool(node.get("childIds")),
        "mergedIntoParent": "merged-into-parent" in gaps,
        "gaps": gaps,
    }
    if primitive == "text":
        # Line count is what decides whether a built text box *rewrapped* or
        # merely reports its content height. The scan already holds the string.
        content = node.get("text") or {}
        raw = content.get("rawValue") or content.get("value")
        if isinstance(raw, str):
            entry["text"] = {
                "lines": len(raw.strip().splitlines() or [""]),
                "value": content.get("value"),
            }
    if intrinsic_box:
        entry["intrinsicBox"] = intrinsic_box
    if not is_frame:
        entry["contentBox"] = box(None, None, width, height)
    return entry


def ancestor_ids(node: Dict[str, Any], by_id: Dict[str, Dict[str, Any]]) -> Iterable[str]:
    cursor = node.get("parentId")
    seen = set()
    while cursor and cursor not in seen:
        seen.add(cursor)
        yield cursor
        parent = by_id.get(cursor)
        cursor = parent.get("parentId") if parent else None


def analyze(scan: Dict[str, Any], mapping_nodes: Dict[str, Dict[str, Any]],
            assets_dir: Optional[Path] = None) -> Dict[str, Any]:
    nodes = scan.get("nodes") or []
    by_id = {node["id"]: node for node in nodes}
    entries = [node_ir(node, by_id, mapping_nodes.get(node["id"]) or {}, assets_dir)
               for node in nodes]
    order = sorted(entries, key=lambda item: item.get("dfsIndex") or 0)
    kinds: Dict[str, int] = {}
    for entry in order:
        kinds[entry["nodeType"]] = kinds.get(entry["nodeType"], 0) + 1
    return {
        "version": VERSION,
        "source": {
            "nodeId": (scan.get("traversal") or {}).get("root"),
            "nodes": len(order),
            "assetsDir": str(assets_dir) if assets_dir else None,
        },
        "units": "px",
        "aspectRatio": "width / height, numeric, null when a side is unknown or zero",
        "summary": {
            "byType": kinds,
            "withIntrinsicBox": sum(1 for entry in order if entry.get("intrinsicBox")),
            "assets": sum(1 for entry in order if entry["isAsset"]),
            "visible": sum(1 for entry in order if entry["isVisible"]),
            "missingGeometry": sum(1 for entry in order
                                    if entry["geometryState"] != "measured"),
            "withConstraints": sum(1 for entry in order if entry["constraints"]),
        },
        "nodes": order,
        "order": [entry["nodeId"] for entry in order],
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--scan", required=True, type=Path)
    parser.add_argument("--figma-map", type=Path)
    parser.add_argument("--assets", type=Path, help="downloaded asset directory")
    parser.add_argument("--out", type=Path,
                        help="default <scan dir>/geometry-metadata.json")
    args = parser.parse_args(argv)
    scan_path = args.scan.resolve()
    scan = json.loads(scan_path.read_text(encoding="utf-8"))
    mapping_nodes = figma_map_nodes(args.figma_map.resolve() if args.figma_map else None)
    assets_dir = args.assets.resolve() if args.assets else scan_path.parent / "assets"
    report = analyze(scan, mapping_nodes, assets_dir)
    out = (args.out or scan_path.parent / "geometry-metadata.json").resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"status": "pass", "nodes": len(report["nodes"]),
                      "summary": report["summary"], "out": str(out)}, indent=2,
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
