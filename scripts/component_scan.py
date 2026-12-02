#!/usr/bin/env python3
"""Scan a Figma or FigCraft JSON tree into a flat component inventory.

Each component keeps hierarchy, type, geometry and a pixel-space bounding box
relative to the chosen root. Raw coordinates are made absolute through the
ancestor chain unless `absoluteBounds` is present; subtracting the root origin
then makes the two trees comparable even when their page offsets differ.

Usage:
    python3 scripts/component_scan.py --input figma-context.json \
      --root-id "11:802" --density 0.8 --out figma-components.json
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS / "measurement"))

from bbox import boxes_from_tree, number  # noqa: E402
from nodes import first_value, node_kind  # noqa: E402

CHILD_KEYS = ("children", "layers", "nodes", "pages")
STYLE_KEYS = (
    "fills", "fill", "strokes", "stroke", "strokeWidth", "opacity",
    "fontFamily", "fontSize", "fontWeight", "lineHeight", "letterSpacing",
    "textAlign", "textAlignVertical", "cornerRadius", "layoutMode",
    "primaryAxisAlignItems", "counterAxisAlignItems", "clipsContent",
)


def visible(node: Dict[str, Any]) -> bool:
    if node.get("visible") is False or node.get("isVisible") is False:
        return False
    opacity = number(node.get("opacity"))
    return opacity is None or opacity > 0.0


def pixel_box(box: Any, origin: Any, density: float) -> List[int]:
    x = (box.x - origin.x) * density
    y = (box.y - origin.y) * density
    right = (box.right - origin.x) * density
    bottom = (box.bottom - origin.y) * density
    return [
        int(math.floor(x)), int(math.floor(y)),
        int(math.ceil(right)), int(math.ceil(bottom)),
    ]


def scan(data: Any, root_id: Any = None, density: float = 1.0,
         coords: str = "raw") -> List[Dict[str, Any]]:
    """Return one record per visible component under `root_id`.

    `coords="raw"` keeps each node's stored x/y (Figma metadata style).
    `coords="nested"` accumulates ancestor offsets (FigCraft local style).
    """
    if coords not in ("raw", "nested"):
        raise ValueError("coords must be raw or nested")
    boxes = boxes_from_tree(data, root_id, absolute=(coords == "nested"))
    if not boxes:
        return []
    root = next((box for box in boxes if str(box.id) == str(root_id)), None)
    if root is None:
        root = boxes[0]
    by_id = {str(box.id): box for box in boxes if box.id is not None}
    nodes_by_id: Dict[str, Dict[str, Any]] = {}

    def index_nodes(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                index_nodes(item)
        elif isinstance(value, dict):
            node_id = value.get("id")
            if node_id is not None:
                nodes_by_id.setdefault(str(node_id), value)
            for key in CHILD_KEYS:
                if key in value:
                    index_nodes(value[key])

    index_nodes(data)
    children: Dict[str, List[str]] = {}
    for box in boxes:
        if box.id is not None and box.parent is not None:
            children.setdefault(str(box.parent), []).append(str(box.id))

    def depth(node_id: str) -> int:
        value = 0
        seen = {node_id}
        parent = by_id.get(node_id).parent if node_id in by_id else None
        while parent is not None and str(parent) not in seen:
            seen.add(str(parent))
            value += 1
            box = by_id.get(str(parent))
            parent = box.parent if box else None
        return value

    result: List[Dict[str, Any]] = []
    for box in boxes:
        if box.id is None or box.width <= 0 or box.height <= 0:
            continue
        key = str(box.id)
        node = nodes_by_id.get(key, {})
        if not visible(node):
            continue
        child_ids = [child for child in children.get(key, []) if child in by_id]
        style = {
            key_name: first_value(node, (key_name,))
            for key_name in STYLE_KEYS
            if first_value(node, (key_name,)) is not None
        }
        result.append({
            "id": key,
            "name": box.name,
            "type": node_kind(node) or "unknown",
            "parent": str(box.parent) if box.parent is not None else None,
            "depth": depth(key),
            "children": child_ids,
            "leaf": not child_ids,
            "bbox": [
                round(box.x - root.x, 3), round(box.y - root.y, 3),
                round(box.width, 3), round(box.height, 3),
            ],
            "pixelBox": pixel_box(box, root, density),
            "style": style,
        })
    result.sort(key=lambda item: (item["depth"], item["bbox"][1], item["bbox"][0]))
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--root-id", help="defaults to the first node with geometry")
    parser.add_argument("--density", type=float, default=1.0)
    parser.add_argument("--coords", choices=("raw", "nested"), default="raw")
    parser.add_argument("--out", type=Path)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    data = json.loads(args.input.read_text(encoding="utf-8"))
    components = scan(data, args.root_id, args.density, args.coords)
    report = {
        "rootId": str(args.root_id) if args.root_id is not None else None,
        "density": args.density,
        "coords": args.coords,
        "components": components,
    }
    body = json.dumps(report, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(body, encoding="utf-8")
    print(body, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
