#!/usr/bin/env python3
"""Find ancestors and siblings of a node in a saved Figma or FigCraft context."""

import argparse
import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from measurement.bbox import BBox


def load(path: str) -> Any:
    with Path(path).open(encoding="utf-8") as handle:
        return json.load(handle)


def identity(value: Any) -> Optional[str]:
    if value is None or isinstance(value, bool):
        return None
    return str(value)


def children_of(node: Dict[str, Any]) -> Iterable[Any]:
    for key in ("children", "layers", "nodes", "pages"):
        value = node.get(key)
        if isinstance(value, dict):
            yield from value.values()
        elif isinstance(value, list):
            yield from value


def flatten(data: Any) -> Dict[str, Dict[str, Any]]:
    entries: Dict[str, Dict[str, Any]] = {}

    def walk(value: Any, parent: Optional[str]) -> None:
        if isinstance(value, list):
            for item in value:
                walk(item, parent)
            return
        if not isinstance(value, dict):
            return
        ident = identity(value.get("id"))
        explicit_parent = value.get("parent")
        parent_id = identity(
            explicit_parent.get("id") if isinstance(explicit_parent, dict)
            else explicit_parent
        ) or parent
        box = value.get("absoluteBounds")
        geometry = box if isinstance(box, dict) else value
        entry = {
            "id": ident,
            "name": value.get("name"),
            "type": value.get("type"),
            "parent": parent_id,
            "x": geometry.get("x"),
            "y": geometry.get("y"),
            "width": geometry.get("width"),
            "height": geometry.get("height"),
            "original": value,
        }
        if ident is not None:
            entries[ident] = entry
        for child in children_of(value):
            walk(child, ident)

    walk(data, None)
    return entries


def box_of(entry: Dict[str, Any]) -> Optional[BBox]:
    if entry["id"] is None:
        return None
    return BBox.from_node({
        "id": entry["id"],
        "name": entry["name"] or "",
        "parent": entry["parent"],
        "x": entry["x"],
        "y": entry["y"],
        "width": entry["width"],
        "height": entry["height"],
        "rotation": (entry["original"].get("rotation") or 0),
    })


def subtree_entries(entries: Dict[str, Dict[str, Any]], root_id: str
                    ) -> Dict[str, Dict[str, Any]]:
    ids = {root_id}
    while True:
        added = {
            key for key, entry in entries.items()
            if entry["parent"] in ids and key not in ids
        }
        if not added:
            break
        ids |= added
    return {key: entry for key, entry in entries.items() if key in ids}


def graph_for(entries: Dict[str, Dict[str, Any]], root_id: Optional[str],
              tolerance: float, max_pairs_per_parent: int) -> Dict[str, Any]:
    from measurement.relationships import build_relationships

    selected = entries
    if root_id is not None:
        selected = subtree_entries(entries, str(root_id))
    boxes = [box for entry in selected.values() if (box := box_of(entry)) is not None]
    return build_relationships(
        boxes,
        tolerance=tolerance,
        source="derived-from-bbox",
        max_pairs_per_parent=max_pairs_per_parent,
    )


def report(entries: Dict[str, Dict[str, Any]], target_id: str, with_graph: bool,
           tolerance: float, max_pairs_per_parent: int) -> Dict[str, Any]:
    target = entries.get(str(target_id))
    if target is None:
        raise SystemExit(f"id not found in context: {target_id}")

    ancestors = []
    seen = set()
    parent_id = target["parent"]
    while parent_id is not None and parent_id not in seen:
        seen.add(parent_id)
        parent = entries.get(parent_id)
        if parent is None:
            ancestors.append({"id": parent_id, "missing": True})
            break
        ancestors.append({key: parent[key] for key in
                          ("id", "name", "type", "parent", "x", "y", "width", "height")})
        parent_id = parent["parent"]

    siblings = [
        {key: entry[key] for key in ("id", "name", "type", "x", "y", "width", "height")}
        for entry in entries.values()
        if entry["parent"] == target["parent"] and entry["id"] != target["id"]
    ]

    result: Dict[str, Any] = {
        "target": {key: target[key] for key in
                   ("id", "name", "type", "parent", "x", "y", "width", "height")},
        "ancestors": ancestors,
        "siblings": siblings,
    }
    if with_graph:
        result["graph"] = graph_for(
            entries, target["parent"], tolerance, max_pairs_per_parent
        )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True,
                        help="saved Figma metadata or FigCraft context JSON")
    parser.add_argument("--id", required=True, help="node id to inspect")
    parser.add_argument("--graph", action="store_true",
                        help="include the sibling graph for the parent")
    parser.add_argument("--tolerance", type=float, default=1.0)
    parser.add_argument("--max-pairs-per-parent", type=int, default=64)
    parser.add_argument("--out", help="write the report to a JSON file")
    args = parser.parse_args()

    result = report(
        flatten(load(args.context)), args.id, args.graph,
        args.tolerance, args.max_pairs_per_parent,
    )
    if args.out:
        Path(args.out).write_text(
            json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
