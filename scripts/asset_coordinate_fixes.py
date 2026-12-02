#!/usr/bin/env python3
"""Generate parent-relative corrections for imported SVG roots.

asset_placer imports an SVG with absolute root coordinates, then reparents it
into a static frame. FigCraft treats the later node.set x/y as parent-relative,
so the root lands at doubled coordinates. This helper reads the placement
report and build spec, subtracts the parent's root-relative geometry, and
writes the node.set commands needed to put each import back on its measured
position. It never applies changes.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


def load(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise SystemExit(f"missing artifact: {path}")
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def id_map(workdir: Path) -> dict[int, str]:
    build = load(workdir / "build-direct-result.json") if (workdir / "build-direct-result.json").is_file() else load(workdir / "build-result.json")
    return {int(value): key for key, value in build.get("ids", {}).items()}


def placement_steps(placement: dict[str, Any]) -> list[dict[str, Any]]:
    return placement.get("responses") or placement.get("args", {}).get("steps") or []


def imported_root(placement: dict[str, Any]) -> int | None:
    for step in placement_steps(placement):
        if step.get("command") != "file.import":
            continue
        response = step.get("response")
        if isinstance(response, dict) and isinstance(response.get("id"), int):
            return response["id"]
    return None


def parent_and_target(placement: dict[str, Any], root_id: int) -> tuple[int | None, tuple[float, float] | None]:
    parent = None
    target = None
    for step in placement_steps(placement):
        command = step.get("command")
        params = step.get("params", {})
        response = step.get("response")
        if command == "node.reparent" and isinstance(params.get("parent"), int):
            parent = params["parent"]
        if command == "node.set" and params.get("absolute") and isinstance(params.get("x"), (int, float)) and isinstance(params.get("y"), (int, float)):
            response_id = response.get("id") if isinstance(response, dict) else None
            if response_id == root_id or params.get("id") in ("$imported", root_id):
                target = (float(params["x"]), float(params["y"]))
    return parent, target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--out", help="report path, defaults to <workdir>/asset-coordinate-fixes.json")
    parser.add_argument("--commands-only", action="store_true", help="print only the node.set command array")
    args = parser.parse_args(argv)

    workdir = Path(args.workdir).resolve()
    reverse = id_map(workdir)
    spec = load(workdir / "build-spec.json")
    geometry = {node.get("figmaRef"): node.get("geometry", {}) for node in spec.get("nodes", [])}
    placement = load(workdir / "asset-placement.json")

    rows: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for item in placement.get("placements", []):
        root_id = imported_root(item)
        if root_id is None:
            skipped.append({"asset": item.get("asset"), "reason": "no imported root id"})
            continue
        parent, target = parent_and_target(item, root_id)
        if parent is None or target is None:
            skipped.append({"asset": item.get("asset"), "reason": "missing reparent or absolute target"})
            continue
        parent_ref = reverse.get(parent)
        parent_geometry = geometry.get(parent_ref)
        if not parent_geometry or "x" not in parent_geometry or "y" not in parent_geometry:
            skipped.append({"asset": item.get("asset"), "reason": f"missing geometry for parent {parent}"})
            continue
        relative = {
            "x": target[0] - float(parent_geometry["x"]),
            "y": target[1] - float(parent_geometry["y"]),
        }
        rows.append({
            "asset": item.get("asset"),
            "importedId": root_id,
            "parentId": parent,
            "parentRef": parent_ref,
            "parentGeometry": parent_geometry,
            "targetAbsolute": {"x": target[0], "y": target[1]},
            "relative": relative,
        })

    commands = [
        {"command": "node.set", "params": {"id": row["importedId"], "x": row["relative"]["x"], "y": row["relative"]["y"]}}
        for row in rows
    ]
    out_path = Path(args.out).resolve() if args.out else workdir / "asset-coordinate-fixes.json"
    report = {
        "workdir": str(workdir),
        "count": len(commands),
        "rows": rows,
        "skipped": skipped,
        "commands": commands,
    }

    if args.commands_only:
        json.dump(commands, sys.stdout, ensure_ascii=False)
        print()
        return 0

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"out": str(out_path), "count": len(commands), "skipped": skipped}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
