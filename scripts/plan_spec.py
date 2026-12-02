#!/usr/bin/env python3
"""Turn figcraft-plan.json into a reviewable build spec and a gap report.

`figcraft_create_node` needs x/y/w/h. Figma metadata provides them for top-level
layers, but component instances in design context often only carry width and
height. This tool emits nodes that are ready to create and lists the rest with
the exact missing fields, so a port can be built without hand-written Python
dictionaries and unresolved layout stays visible instead of silently becoming
(0, 0).
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List

VERSION = 1
GEOMETRY_KEYS = ("x", "y", "width", "height")
TEXT_KEYS = ("characters", "fontFamily", "fontSize", "fontStyle", "fontWeight",
             "letterSpacing", "lineHeight", "textAlign", "textAutoResize",
             "textAlignVertical")
SHAPE_KEYS = ("fills", "strokes", "strokeWeight", "cornerRadius", "opacity")


def kind_of(node: Dict[str, Any], has_children: bool = False) -> str:
    properties = node.get("properties") or {}
    if properties.get("characters") is not None:
        return "text"
    if node.get("assets"):
        return "asset"
    if has_children:
        return "frame"
    if properties.get("fills") or properties.get("strokes"):
        return "shape"
    return "frame"


def build(plan: Dict[str, Any]) -> Dict[str, Any]:
    nodes: Dict[str, Dict[str, Any]] = plan.get("nodes") or {}
    parents = {node.get("parentRef") for node in nodes.values()}
    specs: List[Dict[str, Any]] = []
    unresolved: List[Dict[str, Any]] = []
    for ref, node in nodes.items():
        geometry = node.get("geometry") or {}
        missing = [key for key in GEOMETRY_KEYS if key not in geometry]
        parent_ref = node.get("parentRef")
        if parent_ref is not None and parent_ref != plan.get("target", {}).get("rootId") \
                and parent_ref not in nodes:
            missing.append(f"parentRef:{parent_ref}")
        properties = dict(node.get("properties") or {})
        inherited_text_color = properties.pop("_inheritedTextColor", False)
        kind = kind_of(node, ref in parents)
        if missing:
            unresolved.append({
                "figmaRef": ref,
                "name": node.get("name", ""),
                "kind": kind,
                "parentRef": parent_ref,
                "missing": missing,
                "geometry": geometry,
                "text": properties.get("characters"),
            })
            continue
        item: Dict[str, Any] = {
            "figmaRef": ref,
            "name": node.get("name", ""),
            "kind": kind,
            "parentRef": parent_ref,
            "geometry": {key: float(geometry[key]) for key in GEOMETRY_KEYS},
            "assets": list(node.get("assets") or []),
        }
        keys = TEXT_KEYS + SHAPE_KEYS
        if inherited_text_color and kind != "text":
            keys = tuple(key for key in keys if key != "fills")
        if kind == "frame" and node.get("layoutSource"):
            keys = tuple(key for key in keys
                         if key not in ("strokes", "strokeWeight"))
        selected = {key: properties[key] for key in keys if key in properties}
        if selected:
            item["properties"] = selected
        specs.append(item)

    by_ref = {item["figmaRef"]: item for item in specs}
    root_ref = plan.get("target", {}).get("rootId")
    ordered: List[Dict[str, Any]] = []
    pending = list(specs)
    while pending:
        progressed = False
        remaining: List[Dict[str, Any]] = []
        for item in pending:
            parent = item["parentRef"]
            if parent is None or parent == root_ref or parent not in by_ref:
                ordered.append(item)
                progressed = True
            else:
                remaining.append(item)
        if not progressed:
            ordered.extend(remaining)
            break
        pending = remaining

    counter = Counter(field for item in unresolved for field in item["missing"])
    return {
        "version": VERSION,
        "target": plan.get("target", {}),
        "sourcePlan": "figcraft-plan.json",
        "order": "parents before children",
        "coordinateSpace": "parent-relative",
        "nodes": ordered,
        "summary": {"ready": len(ordered), "unresolved": len(unresolved),
                    "unresolvedByField": dict(sorted(counter.items())),
                    "total": len(nodes)},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True, help="port work directory")
    parser.add_argument("--plan", default="figcraft-plan.json")
    parser.add_argument("--out", default="build-spec.json")
    parser.add_argument("--unresolved-out", default="build-unresolved.json")
    opts = parser.parse_args()

    workdir = Path(opts.workdir).expanduser().resolve()
    plan = json.loads((workdir / opts.plan).read_text(encoding="utf-8"))
    result = build(plan)
    (workdir / opts.out).write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    # Recompute the gap list from the plan so it keeps the original properties
    # alongside the reason for deferral.
    gaps = {"version": VERSION, "summary": result["summary"], "nodes": []}
    for ref, node in (plan.get("nodes") or {}).items():
        geometry = node.get("geometry") or {}
        missing = [key for key in GEOMETRY_KEYS if key not in geometry]
        parent_ref = node.get("parentRef")
        if parent_ref is not None and parent_ref != result["target"].get("rootId") \
                and parent_ref not in (plan.get("nodes") or {}):
            missing.append(f"parentRef:{parent_ref}")
        if missing:
            gaps["nodes"].append({
                "figmaRef": ref,
                "name": node.get("name", ""),
                "kind": kind_of(node),
                "parentRef": parent_ref,
                "missing": missing,
                "geometry": geometry,
                "properties": node.get("properties") or {},
                "text": (node.get("properties") or {}).get("characters"),
            })
    (workdir / opts.unresolved_out).write_text(
        json.dumps(gaps, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"status": "pass", "spec": str(workdir / opts.out),
                      "unresolved": str(workdir / opts.unresolved_out),
                      "summary": result["summary"]}, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
