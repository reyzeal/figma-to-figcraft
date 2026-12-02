#!/usr/bin/env python3
"""Hand applied FigCraft ids back to the port state without inline scripting.

Usage:
    python3 scripts/state_handoff.py --workdir DIR [--state PATH --apply-state]

Writes three artifacts:
  state-handoff.json  summary plus the exact CLI commands to import state
  state-nodes.json    figmaRef -> node entry for `port_state.py node import`
  state-icons.json    asset entries for `port_state.py icons import`

With --apply-state the entries are merged into port-state.json directly using
port_state.load_state/write_state; no shell command or inline Python is needed.
"""

import argparse
import json
import os
import sys
from pathlib import Path

import port_state
from asset_placer import canonical_ref, collect_ids


def load_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def geometry_for(plan, layout, ref):
    ref = canonical_ref(ref)
    node = plan.get("nodes", {}).get(ref, {}) if isinstance(plan, dict) else {}
    geometry = dict(node.get("geometry") or {}) if isinstance(node, dict) else {}
    if layout:
        geometry.update(layout.get("inferred", {}).get(ref, {}) or {})
    return geometry


def build(workdir, id_map=None):
    result_path = id_map or os.path.join(workdir, "build-result.json")
    plan_path = os.path.join(workdir, "figcraft-plan.json")
    assets_path = os.path.join(workdir, "asset-map.json")
    for path in (result_path, plan_path, assets_path):
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
    ids = collect_ids(load_json(result_path))
    plan = load_json(plan_path)
    assets = (load_json(assets_path).get("assets") or {})
    layout_path = os.path.join(workdir, "layout-inferred.json")
    layout = load_json(layout_path) if os.path.isfile(layout_path) else None

    nodes = {}
    for ref, node in plan.get("nodes", {}).items():
        ref = canonical_ref(ref)
        layer_id = ids.get(ref)
        if layer_id is None:
            continue
        parent_ref = node.get("parentRef")
        parent_id = ids.get(canonical_ref(parent_ref)) if parent_ref else None
        entry = {
            "id": layer_id,
            "kind": node.get("kind") or node.get("type") or "frame",
            "source": "figma",
            "note": f"figmaRef={ref}",
        }
        if parent_id is not None:
            entry["parent"] = parent_id
        nodes[ref] = entry

    icons = []
    for name, asset in sorted(assets.items()):
        ref = canonical_ref(asset.get("nodeRef", ""))
        layer_id = ids.get(ref)
        if layer_id is None or asset.get("status") != "downloaded":
            continue
        geometry = geometry_for(plan, layout, ref)
        width = geometry.get("width")
        height = geometry.get("height")
        if width is None or height is None:
            continue
        parent_ref = (plan.get("nodes", {}).get(ref) or {}).get("parentRef")
        icons.append({
            "key": name,
            "frame": layer_id,
            "group": None,
            "asset": asset.get("path"),
            "bbox": [geometry.get("x", 0), geometry.get("y", 0), width, height],
            "parent": ids.get(canonical_ref(parent_ref)) if parent_ref else None,
        })

    paths = {
        "nodes": os.path.join(workdir, "state-nodes.json"),
        "icons": os.path.join(workdir, "state-icons.json"),
        "handoff": os.path.join(workdir, "state-handoff.json"),
    }
    for key, path in (("nodes", paths["nodes"]), ("icons", paths["icons"])):
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(nodes if key == "nodes" else icons, handle, indent=2, sort_keys=True)
            handle.write("\n")
    handoff = {
        "status": "pass",
        "mappedNodes": len(nodes),
        "mappedIcons": len(icons),
        "unmappedNodes": len(plan.get("nodes", {})) - len(nodes),
        "files": paths,
        "commands": [
            f"python3 scripts/port_state.py node import --file {paths['nodes']}",
            f"python3 scripts/port_state.py icons import --file {paths['icons']}",
        ],
    }
    with open(paths["handoff"], "w", encoding="utf-8") as handle:
        json.dump(handoff, handle, indent=2, sort_keys=True)
        handle.write("\n")
    return handoff, nodes, icons


def apply_state(state_path, nodes, icons):
    state = port_state.load_state(Path(state_path))
    state.setdefault("nodes", {}).update(nodes)
    state.setdefault("icons", {}).update({entry["key"]: entry for entry in icons})
    state.setdefault("events", []).append({
        "at": port_state.now(),
        "event": "state.handoff",
        "nodes": len(nodes),
        "icons": len(icons),
    })
    port_state.write_state(Path(state_path), state)
    return {"nodes": len(state["nodes"]), "icons": len(state["icons"])}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--id-map", help="JSON file with figmaRef -> FigCraft id")
    parser.add_argument("--state", help="port-state.json to update with --apply-state")
    parser.add_argument("--apply-state", action="store_true")
    args = parser.parse_args(argv)
    try:
        handoff, nodes, icons = build(args.workdir, args.id_map)
        applied = None
        if args.apply_state:
            if not args.state:
                raise ValueError("--state is required with --apply-state")
            applied = apply_state(args.state, nodes, icons)
    except (FileNotFoundError, ValueError, OSError, SystemExit) as error:
        print(json.dumps({"status": "fail", "error": str(error)}))
        return 1
    print(json.dumps({**handoff, "applied": applied}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
