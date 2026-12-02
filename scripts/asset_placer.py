#!/usr/bin/env python3
"""Place downloaded Figma assets into FigCraft without inline scripting.

Usage:
    python3 scripts/asset_placer.py --workdir DIR [options]

PNG assets are placed as image paints on the placeholder frames created by
build_from_spec.py (``run_command image.place`` with ``target``). SVG assets are
imported with ``file.import`` at page coordinates, reparented into the intended
parent with ``node.reparent``, and their placeholder frame is deleted. There is
no ``svg-place`` tool, and ``file.import`` rejects a ``parent`` parameter. In
dry-run mode no MCP call is made: the exact commands are written to the report
so they can be reviewed or replayed.
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

from mcp_client import Client

PLACE_TOOL = "run_command"


def load_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def collect_ids(result):
    """Map figmaRef -> FigCraft layer id from a build_from_spec result."""
    ids = {}
    if not isinstance(result, dict):
        return ids

    def visit(node):
        if not isinstance(node, dict):
            return
        ref = node.get("figmaRef")
        layer_id = node.get("id")
        if ref and isinstance(layer_id, int):
            ids[str(ref)] = layer_id
        for child in node.get("children", []) or []:
            visit(child)

    visit(result.get("node"))
    for child in result.get("children", []) or []:
        visit(child)
    for ref, value in result.get("ids", {}).items() if isinstance(result.get("ids"), dict) else []:
        if isinstance(value, int):
            ids.setdefault(str(ref), value)
    return ids


def asset_records(asset_map):
    assets = asset_map.get("assets", {}) if isinstance(asset_map, dict) else {}
    return assets if isinstance(assets, dict) else {}


def canonical_ref(ref):
    return str(ref)[1:] if str(ref).startswith("I") else str(ref)


def svg_metrics(path):
    """Return SVG viewport and an estimated ink bounds from path coordinates."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    root = re.search(r"<svg\b[^>]*>", text)
    if not root:
        return None
    attrs = root.group(0)
    width = re.search(r'\bwidth="([^"]+)"', attrs)
    height = re.search(r'\bheight="([^"]+)"', attrs)
    viewbox = re.search(r'\bviewBox="([^"]+)"', attrs)
    numbers = [float(value) for value in re.findall(r"-?\d+(?:\.\d+)?", " ".join(re.findall(r'\bd="([^"]+)"', text)))]
    bounds = None
    if len(numbers) >= 4:
        xs, ys = numbers[0::2], numbers[1::2]
        bounds = {"x": min(xs), "y": min(ys),
                  "width": max(xs) - min(xs), "height": max(ys) - min(ys)}
    return {
        "width": float(width.group(1)) if width else None,
        "height": float(height.group(1)) if height else None,
        "viewBox": viewbox.group(1) if viewbox else None,
        "inkBoundsEstimate": bounds,
    }


def plan_geometry(plan, ref, layout=None):
    ref = canonical_ref(ref)
    node = plan.get("nodes", {}).get(ref, {}) if isinstance(plan, dict) else {}
    geometry = node.get("geometry", {}) if isinstance(node, dict) else {}
    geometry = dict(geometry) if isinstance(geometry, dict) else {}
    if layout:
        inferred = layout.get("inferred", {}).get(ref, {}) if isinstance(layout, dict) else {}
        geometry.update(inferred)
    return geometry


def parent_id(plan, ids, ref):
    node = plan.get("nodes", {}).get(canonical_ref(ref), {}) if isinstance(plan, dict) else {}
    parent_ref = node.get("parentRef") if isinstance(node, dict) else None
    return ids.get(parent_ref) if parent_ref else None


def page_position(plan, ref, layout=None):
    nodes = plan.get("nodes", {}) if isinstance(plan, dict) else {}
    x = y = 0.0
    seen = set()
    while ref and ref not in seen:
        seen.add(ref)
        node = nodes.get(canonical_ref(ref), {})
        geometry = dict(node.get("geometry", {}) or {})
        if layout:
            geometry.update(layout.get("inferred", {}).get(canonical_ref(ref), {}) or {})
        x += float(geometry.get("x", 0) or 0)
        y += float(geometry.get("y", 0) or 0)
        ref = node.get("parentRef")
    return x, y


def substitute(value, imported, imported_child=None):
    if isinstance(value, str):
        if value == "$imported":
            return imported
        if value == "$importedChild":
            return imported_child
        return value
    if isinstance(value, list):
        return [substitute(item, imported, imported_child) for item in value]
    if isinstance(value, dict):
        return {key: substitute(item, imported, imported_child) for key, item in value.items()}
    return value


def run_sequence(client, steps):
    responses = []
    imported = None
    imported_child = None
    for step in steps:
        params = substitute(step.get("params", {}), imported, imported_child)
        if "$importedChild" in step.get("params", {}).values() and imported_child is None:
            responses.append({"command": step["command"], "params": params,
                              "response": {"ok": False, "reason": "no imported child"}})
            continue
        response = client.tool("run_command", {"command": step["command"],
                                               "params": params})
        if step["command"] == "file.import":
            imported = response.get("id") if isinstance(response, dict) else response
            if not isinstance(imported, int):
                raise RuntimeError(f"file.import did not return a layer id: {response}")
            node = client.tool("get_node", {"id": imported, "depth": 1})
            children = node.get("children") if isinstance(node, dict) else None
            imported_child = children[0].get("id") if children else None
        responses.append({"command": step["command"], "params": params, "response": response})
    return responses


def asset_refs(asset):
    """Every Figma ref that uses this asset var, not just the first one."""
    refs = asset.get("nodeRefs")
    if isinstance(refs, list) and refs:
        return [ref for ref in refs if isinstance(ref, str) and ref]
    ref = asset.get("nodeRef")
    return [ref] if isinstance(ref, str) and ref else []


def build_commands(workdir, plan, ids, assets, mode, layout=None,
                   layout_prefixes=None):
    """Return placement commands and every asset that cannot be placed."""
    commands = []
    skipped = []
    for name, asset in sorted(assets.items()):
        status = asset.get("status")
        if status not in ("downloaded", "cached"):
            skipped.append({"asset": name, "reason": f"status {status}"})
            continue
        path = os.path.join(workdir, asset["path"])
        if not os.path.isfile(path):
            skipped.append({"asset": name, "reason": f"missing file {path}"})
            continue
        media = (asset.get("mediaType") or "").split(";")[0]
        if not media:
            suffix = Path(asset.get("filename") or asset.get("path") or path).suffix.lower()
            media = {".png": "image/png", ".svg": "image/svg+xml"}.get(suffix, "")
        refs = asset_refs(asset)
        if not refs:
            skipped.append({"asset": name, "reason": "no nodeRef"})
            continue
        for ref in refs:
            target = ids.get(ref) or ids.get(canonical_ref(ref))
            if not target:
                skipped.append({"asset": name, "reason": f"no FigCraft id for {ref}"})
                continue
            geometry = plan_geometry(plan, ref, layout)
            parent = parent_id(plan, ids, ref)
            if not parent:
                skipped.append({"asset": name, "reason": f"no parent id for {ref}"})
                continue
            if media == "image/svg+xml" or path.lower().endswith(".svg"):
                page_x, page_y = page_position(plan, ref, layout)
                in_layout = bool(layout_prefixes and any(
                    ref == prefix or ref.startswith(prefix + ";")
                    or ref.startswith(prefix + "/")
                    for prefix in layout_prefixes
                ))
                relative = {"id": "$imported", "clip": False,
                            "absolute": not in_layout}
                for key in ("x", "y", "width", "height"):
                    if key in geometry:
                        relative[key] = geometry[key]
                metrics = svg_metrics(path)
                reparent_params = {"ids": ["$imported"], "parent": parent}
                node_index = asset.get("nodeIndex")
                if node_index is None:
                    indices = asset.get("nodeIndices") or []
                    node_index = indices[0] if indices else None
                if isinstance(node_index, int):
                    reparent_params["index"] = node_index
                args = {
                    "placeholder": target,
                    "svgMetrics": metrics,
                    "steps": [
                        {"command": "file.import",
                         "params": {"path": os.path.abspath(path),
                                     "x": page_x, "y": page_y}},
                        {"command": "node.set",
                         "params": {"id": "$imported", "clip": False}},
                        {"command": "node.reparent",
                         "params": reparent_params},
                        {"command": "node.set", "params": {
                            "id": "$importedChild", "x": 0.0, "y": 0.0,
                            "clip": False,
                            "width": relative.get("width"),
                            "height": relative.get("height"),
                        }},
                        {"command": "node.set", "params": relative},
                        {"command": "edit.delete",
                         "params": {"ids": [target]}},
                    ],
                }
                commands.append((f"{name}:{ref}", "sequence", args))
            elif media.startswith("image/"):
                params = {"command": "image.place", "params": {"path": path, "target": target,
                                                                "mode": mode}}
                commands.append((f"{name}:{ref}", PLACE_TOOL, params))
            else:
                skipped.append({"asset": name, "reason": f"unsupported media {media or 'unknown'}"})
    return commands, skipped


def build(workdir, mode="fit", document=None, id_map=None, layout=None,
          apply=False, client=None, allow_unplaced=False,
          layout_prefixes=None):
    """Build and optionally run the asset placement commands."""
    result_path = os.path.join(workdir, "build-result.json")
    plan_path = os.path.join(workdir, "figcraft-plan.json")
    assets_path = os.path.join(workdir, "asset-map.json")
    for path in (result_path, plan_path, assets_path):
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
    result = load_json(id_map or result_path)
    plan = load_json(plan_path)
    assets = asset_records(load_json(assets_path))
    if layout is None:
        layout_path = os.path.join(workdir, "layout-inferred.json")
        layout = load_json(layout_path) if os.path.isfile(layout_path) else None
    ids = collect_ids(result)
    commands, skipped = build_commands(workdir, plan, ids, assets, mode, layout,
                                       layout_prefixes)
    report = {
        "status": "pass",
        "mode": "apply" if apply else "dry-run",
        "document": document,
        "assetCount": len(assets),
        "mappedCount": len(ids),
        "placements": [{"asset": name, "tool": tool, "args": args}
                       for name, tool, args in commands],
        "skipped": skipped,
    }
    if skipped and not allow_unplaced:
        report["status"] = "fail"
        report["failures"] = [f"skipped asset {item['asset']}: {item['reason']}"
                              for item in skipped]
    if apply and not allow_unplaced and skipped:
        raise ValueError("; ".join(report["failures"]))
    if apply:
        if not document:
            raise ValueError("--document is required with --apply")
        if not commands:
            raise ValueError("no assets could be mapped to FigCraft ids; run build_from_spec --apply first")
        with client or Client() as active:
            active.tool("open_file", {"path": document})
            for placement in report["placements"]:
                if placement["tool"] == "sequence":
                    placement["responses"] = run_sequence(active, placement["args"]["steps"])
                else:
                    placement["response"] = active.tool(placement["tool"], placement["args"])
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--mode", choices=("fill", "fit", "crop", "tile"), default="fit")
    parser.add_argument("--document")
    parser.add_argument("--id-map", help="JSON file with figmaRef -> FigCraft id, e.g. an applied build result")
    parser.add_argument("--layout", help="layout-inferred.json to supply x/y before placement")
    parser.add_argument("--layout-filter", help="JSON list of figmaRef prefixes whose assets should flow in auto layout")
    parser.add_argument("--out", help="report path (default <workdir>/asset-placement.json)")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--allow-unplaced", action="store_true",
                        help="permit unresolved assets instead of failing closed")
    args = parser.parse_args(argv)
    try:
        layout = load_json(args.layout) if args.layout else None
        layout_prefixes = load_json(args.layout_filter) if args.layout_filter else None
        report = build(args.workdir, mode=args.mode, document=args.document,
                       id_map=args.id_map, layout=layout, apply=args.apply,
                       allow_unplaced=args.allow_unplaced,
                       layout_prefixes=layout_prefixes)
    except (FileNotFoundError, ValueError, OSError, RuntimeError) as error:
        print(json.dumps({"status": "fail", "error": str(error)}))
        return 1
    out = args.out or os.path.join(args.workdir, "asset-placement.json")
    with open(out, "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2, sort_keys=True)
        handle.write("\n")
    print(json.dumps({"status": report["status"], "mode": report["mode"],
                      "placements": len(report["placements"]),
                      "skipped": len(report["skipped"]), "out": out}))
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
