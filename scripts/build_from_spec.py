#!/usr/bin/env python3
"""Create FigCraft layers from build-spec.json without inline node dictionaries.

Dry-run emits the exact `create_node` calls grouped into parent-first trees.
`--apply` sends them through `figcraft-cli mcp`, writes the figmaRef → figcraftId
map to `build-result.json` and stores assets that could not be built as plain
vectors in `warnings`. Coordinates remain relative to the chosen parent.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from figcraft_spec import frame, text
    from mcp_client import Client
except ImportError:  # package import
    from .figcraft_spec import frame, text
    from .mcp_client import Client

VERSION = 1
CREATE_TOOL = "create_node"


def color_of(properties: Dict[str, Any], fallback: str = "#0A0A0A") -> str:
    fills = properties.get("fills") or []
    if fills and isinstance(fills[0], dict):
        return fills[0].get("color", fallback)
    return fallback


def spec_for(node: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[str]]:
    geometry = node["geometry"]
    properties = node.get("properties") or {}
    common = dict(name=node.get("name") or node["figmaRef"],
                  x=geometry["x"], y=geometry["y"],
                  width=geometry["width"], height=geometry["height"])
    kind = node.get("kind")
    if kind == "text":
        line_height = properties.get("lineHeight")
        try:
            line_height = float(str(line_height).replace("px", ""))
        except (TypeError, ValueError):
            line_height = geometry["height"]
        return text(
            common["name"], common["x"], common["y"], common["width"],
            common["height"], str(properties.get("characters", "")),
            size=float(properties.get("fontSize", 14)),
            weight=str(properties.get("fontStyle", "Regular")),
            color=color_of(properties),
            line_height=line_height,
            font_family=str(properties.get("fontFamily", "Inter")),
            letter_spacing=float(str(properties.get("letterSpacing", "0"))
                                 .replace("px", "") or 0),
        ), None
    if kind == "frame":
        props = {"fills": properties.get("fills", [])}
        if "cornerRadius" in properties:
            props["cornerRadius"] = properties["cornerRadius"]
        if "strokes" in properties:
            props["strokes"] = properties["strokes"]
            props["strokeWeight"] = properties.get("strokeWeight", 1)
        if "opacity" in properties:
            props["opacity"] = properties["opacity"]
        return frame(common["name"], common["x"], common["y"],
                     common["width"], common["height"], **props), None
    if kind == "shape":
        props = {"fills": properties.get("fills", [])}
        if "cornerRadius" in properties:
            props["cornerRadius"] = properties["cornerRadius"]
        if "strokes" in properties:
            props["strokes"] = properties["strokes"]
            props["strokeWeight"] = properties.get("strokeWeight", 1)
        if "opacity" in properties:
            props["opacity"] = properties["opacity"]
        return frame(common["name"], common["x"], common["y"],
                     common["width"], common["height"], **props), None
    if kind == "asset":
        asset_name = next(iter(node.get("assets") or []), None)
        if asset_name:
            return frame(asset_name, common["x"], common["y"],
                         common["width"], common["height"], fills=[]), None
        return frame(common["name"], common["x"], common["y"],
                     common["width"], common["height"], fills=[]), (
            f"{node['figmaRef']}: asset has no local vector path; "
            "place the raster with run_command image.place")
    return frame(common["name"], common["x"], common["y"],
                 common["width"], common["height"], fills=[]), None


def call_trees(build_spec: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[str]]:
    nodes = {item["figmaRef"]: item for item in build_spec.get("nodes", [])}
    root_ref = build_spec.get("target", {}).get("rootId")
    children: Dict[str, List[str]] = {}
    roots: List[str] = []
    for ref, node in nodes.items():
        parent = node.get("parentRef")
        if parent in nodes:
            children.setdefault(parent, []).append(ref)
        else:
            roots.append(ref)

    warnings: List[str] = []

    def build(ref: str) -> Dict[str, Any]:
        spec, warning = spec_for(nodes[ref])
        spec["_figmaRef"] = ref
        if warning:
            warnings.append(warning)
        nested = [build(child) for child in children.get(ref, [])]
        if nested:
            spec["children"] = nested
        return spec

    calls = [build(ref) for ref in roots]
    return calls, warnings


def strip_internal(spec: Dict[str, Any]) -> Dict[str, Any]:
    clean = {key: value for key, value in spec.items() if not key.startswith("_")}
    if "children" in clean:
        clean["children"] = [strip_internal(child) for child in clean["children"]]
    return clean


def created_ids(result: Dict[str, Any], tree: Dict[str, Any]) -> Dict[str, Any]:
    """Map figmaRef to created id by walking the returned child tree in order."""
    mapping: Dict[str, Any] = {}
    node = result.get("node") if isinstance(result, dict) else None
    created_id = None
    if isinstance(node, dict):
        created_id = node.get("id")
    if created_id is None and isinstance(result, dict):
        created_id = result.get("id")
    ref = tree.get("_figmaRef")
    if ref is not None and created_id is not None:
        mapping[ref] = created_id
    returned_children = node.get("children") if isinstance(node, dict) else None
    if returned_children is None and isinstance(result, dict):
        returned_children = result.get("children")
    if returned_children is None:
        return mapping
    for spec, child in zip(tree.get("children", []), returned_children):
        mapping.update(created_ids(child, spec))
    return mapping


def apply_calls(calls: List[Dict[str, Any]], opts: argparse.Namespace) -> Dict[str, Any]:
    ids: Dict[str, Any] = {}
    with Client() as client:
        for call in calls:
            args = {"parent": opts.root_id, "select": False, **strip_internal(call)}
            if opts.document:
                args["document"] = opts.document
            result = client.tool(CREATE_TOOL, args)
            ids.update(created_ids(result, call))
    return {"ids": ids, "createdCount": len(ids)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--spec", default="build-spec.json")
    parser.add_argument("--root-id", help="FigCraft parent for top-level nodes")
    parser.add_argument("--document", help="open FigCraft document id or path")
    parser.add_argument("--apply", action="store_true", help="create layers in FigCraft")
    parser.add_argument("--out", default="build-result.json")
    opts = parser.parse_args()

    workdir = Path(opts.workdir).expanduser().resolve()
    build_spec = json.loads((workdir / opts.spec).read_text(encoding="utf-8"))
    calls, warnings = call_trees(build_spec)
    result: Dict[str, Any] = {
        "version": VERSION,
        "mode": "apply" if opts.apply else "dry-run",
        "sourceSpec": str(workdir / opts.spec),
        "parent": opts.root_id,
        "callCount": len(calls),
        "calls": [strip_internal(call) for call in calls],
        "warnings": warnings,
    }
    if opts.apply:
        if opts.root_id is None:
            raise SystemExit("build_from_spec: --root-id is required with --apply")
        result.update(apply_calls(calls, opts))
    (workdir / opts.out).write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"status": "pass", "mode": result["mode"],
                      "callCount": result["callCount"], "warnings": len(warnings),
                      "result": str(workdir / opts.out)}, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
