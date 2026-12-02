#!/usr/bin/env python3
"""Summarize a figma-to-figcraft work directory without inline Python.

Use this instead of one-off json inspection snippets. It reports artifact
sizes, asset failures, scan and plan counts, build errors and placement
failures. Optional numeric ids are reverse mapped from FigCraft ids back to
Figma refs so comparison findings can be traced to their source layer.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

TRACKED = (
    "raw/fetch.json",
    "raw/metadata.txt",
    "raw/design-context.txt",
    "reference.png",
    "asset-map.json",
    "dfs-scan.json",
    "figcraft-plan.json",
    "build-spec.json",
    "layout-filter.json",
    "build-direct-result.json",
    "asset-placement.json",
    "verify.json",
)


def load(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def counts(values: list[Any]) -> dict[str, int]:
    return dict(sorted(Counter(str(value) for value in values).items()))


def asset_report(data: dict[str, Any] | None) -> dict[str, Any]:
    if data is None:
        return {"available": False}
    assets = data.get("assets", data)
    if not isinstance(assets, dict):
        return {"available": True, "count": 0}
    statuses = Counter(str(item.get("status", "unknown")) for item in assets.values())
    failed = []
    for name, item in assets.items():
        if str(item.get("status")) != "downloaded":
            failed.append({
                "name": name,
                "status": item.get("status"),
                "url": item.get("url"),
                "error": item.get("error"),
            })
    return {
        "available": True,
        "count": len(assets),
        "statuses": dict(sorted(statuses.items())),
        "failed": failed,
    }


def placement_report(data: dict[str, Any] | None) -> dict[str, Any]:
    if data is None:
        return {"available": False}
    placements = data.get("placements", [])
    skipped = data.get("skipped", [])
    bad = []
    for placement in placements:
        for step in placement.get("responses", []):
            response = step.get("response")
            if isinstance(response, dict) and response.get("ok") is False:
                bad.append({
                    "asset": placement.get("asset"),
                    "command": step.get("command"),
                    "response": response,
                })
    return {
        "available": True,
        "status": data.get("status"),
        "placements": len(placements),
        "skipped": skipped,
        "badSequences": bad,
    }


def find_nodes(data: dict[str, Any] | None, key: str) -> list[dict[str, Any]]:
    if data is None:
        return []
    nodes = data.get("nodes", [])
    return list(nodes.values()) if isinstance(nodes, dict) else nodes


def id_details(workdir: Path, wanted: list[int]) -> list[dict[str, Any]]:
    build = load(workdir / "build-direct-result.json")
    if build is None:
        build = load(workdir / "build-result.json")
    ids = build.get("ids", {}) if build else {}
    reverse = {int(value): key for key, value in ids.items()}
    spec = find_nodes(load(workdir / "build-spec.json"), "nodes")
    scan = find_nodes(load(workdir / "dfs-scan.json"), "nodes")
    placement = load(workdir / "asset-placement.json")
    placements = placement.get("placements", []) if placement else []

    rows = []
    for numeric in wanted:
        ref = reverse.get(numeric)
        spec_node = next((node for node in spec if node.get("figmaRef") == ref), None) if ref else None
        scan_node = next((node for node in scan if node.get("id") == ref), None) if ref else None
        asset_steps = []
        for item in placements:
            response_ids = [
                step.get("response", {}).get("id")
                for step in item.get("responses", [])
                if isinstance(step.get("response"), dict)
            ]
            if numeric in response_ids:
                asset_steps = item.get("responses", [])
                break
        rows.append({
            "figcraftId": numeric,
            "figmaRef": ref,
            "spec": {
                "name": spec_node.get("name") if spec_node else None,
                "type": spec_node.get("type") if spec_node else None,
                "geometry": spec_node.get("geometry") if spec_node else None,
                "properties": spec_node.get("properties") if spec_node else None,
            } if spec_node else None,
            "scan": {
                "gaps": scan_node.get("gaps") if scan_node else None,
                "fill": scan_node.get("fill") if scan_node else None,
                "text": scan_node.get("text") if scan_node else None,
            } if scan_node else None,
            "assetSteps": asset_steps,
        })
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--ids", help="comma separated FigCraft ids to reverse map")
    args = parser.parse_args(argv)

    workdir = Path(args.workdir).resolve()
    if not workdir.is_dir():
        raise SystemExit(f"work directory not found: {workdir}")

    report: dict[str, Any] = {"workdir": str(workdir)}
    report["files"] = {
        name: path.stat().st_size
        for name in TRACKED
        if (path := workdir / name).is_file()
    }

    fetch = load(workdir / "raw/fetch.json")
    report["source"] = {
        key: fetch.get(key)
        for key in ("fileKey", "nodeId", "sessionId", "density", "targetWidth")
        if fetch and key in fetch
    }
    report["assets"] = asset_report(load(workdir / "asset-map.json"))

    scan = load(workdir / "dfs-scan.json")
    if scan:
        gap_codes = Counter()
        for node in scan.get("nodes", []):
            for gap in node.get("gaps", []):
                gap_codes[gap.get("code") if isinstance(gap, dict) else gap] += 1
        report["scan"] = {
            "nodes": len(scan.get("nodes", [])),
            "summary": scan.get("summary"),
            "gapCodes": dict(sorted((str(key), value) for key, value in gap_codes.items())),
        }

    plan = load(workdir / "figcraft-plan.json")
    if plan:
        nodes = find_nodes(plan, "nodes")
        report["plan"] = {
            "nodes": len(nodes),
            "kinds": counts([node.get("kind", node.get("type")) for node in nodes]),
            "containers": len(plan.get("containers", [])),
            "unresolved": len(plan.get("unresolved", [])),
        }

    spec = load(workdir / "build-spec.json")
    if spec:
        nodes = spec.get("nodes", [])
        report["spec"] = {
            "nodes": len(nodes),
            "types": counts([node.get("type") for node in nodes]),
            "propertyKeys": counts([
                key for node in nodes for key in (node.get("properties") or {})
            ]),
        }

    build = load(workdir / "build-direct-result.json") or load(workdir / "build-result.json")
    if build:
        report["build"] = {
            "createdCount": build.get("createdCount"),
            "callCount": build.get("callCount"),
            "idCount": len(build.get("ids", {})),
            "errors": build.get("errors"),
        }

    report["placement"] = placement_report(load(workdir / "asset-placement.json"))

    if args.ids:
        wanted = [int(part.strip()) for part in args.ids.split(",") if part.strip()]
        report["ids"] = id_details(workdir, wanted)

    json.dump(report, sys.stdout, indent=2, ensure_ascii=False)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
