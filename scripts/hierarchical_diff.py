#!/usr/bin/env python3
"""Canvas -> Section -> Component -> Leaf visual and structural diff.

Runs component_scan, component_match and component_diff, then nests the
component rows into a tree so a correction targets the smallest failing node
instead of the whole canvas.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import component_diff  # noqa: E402
import component_match  # noqa: E402
import component_scan  # noqa: E402


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def nest(rows: List[Dict[str, Any]], inventory: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_id = {str(item["actualId"]): dict(item) for item in rows}
    for item in by_id.values():
        item["children"] = []
    for component in inventory:
        key = str(component.get("id"))
        if key not in by_id:
            continue
        by_id[key]["depth"] = int(component.get("depth") or 0)
        by_id[key]["type"] = component.get("type")
        by_id[key]["leaf"] = bool(component.get("leaf"))
    roots: List[Dict[str, Any]] = []
    for item in by_id.values():
        parent = str(item.get("parent") or "")
        if parent in by_id and parent != str(item["actualId"]):
            by_id[parent]["children"].append(item)
        else:
            roots.append(item)
    for item in by_id.values():
        item["children"].sort(key=lambda child: (child.get("depth", 0),
                                                 child.get("name", "")))

    def compact(value: Dict[str, Any]) -> Dict[str, Any]:
        children = [compact(child) for child in value.get("children", [])]
        return {
            "actualId": value.get("actualId"),
            "figmaRef": value.get("figmaRef"),
            "name": value.get("name"),
            "type": value.get("type"),
            "parent": value.get("parent"),
            "depth": value.get("depth"),
            "leaf": value.get("leaf"),
            "bbox": value.get("bbox"),
            "status": value.get("status"),
            "confidence": value.get("confidence"),
            "suspectedCauses": value.get("suspectedCauses", []),
            "geometry": value.get("geometry", {}),
            "structural": value.get("structural", {}),
            "changedPixelPercent": (
                value.get("independent", {}).get("metrics", {})
                .get("changedPixelPercent")
            ),
            "exclusiveChangedPixelPercent": (
                value.get("exclusive", {}).get("changedPixelPercent")
            ),
            "children": children,
        }

    return [compact(item) for item in roots]


def build(args: argparse.Namespace) -> Dict[str, Any]:
    spec = load_json(args.spec) if args.spec else {}

    def pick(name: str,flag: Any = None, default: Any = None) -> Any:
        if flag is not None:
            return flag
        return spec.get(name, default)

    reference_context = Path(str(pick("referenceContext",
                                      args.reference_context)))
    actual_context = Path(str(pick("actualContext", args.actual_context)))
    reference_image = Path(str(pick("referenceImage", args.reference_image)))
    actual_image = Path(str(pick("actualImage", args.actual_image)))
    reference_root = pick("referenceRootId", args.reference_root_id)
    actual_root = pick("actualRootId", args.actual_root_id)
    density = float(pick("density", args.density, 1.0))
    reference_coords = str(pick("referenceCoords", args.reference_coords, "raw"))
    actual_coords = str(pick("actualCoords", args.actual_coords, "raw"))
    min_coverage = float(pick("minCoverage", args.min_coverage, 0.8))
    id_map_value = pick("idMap", args.id_map)
    # prepare_golden_case.py embeds the id map in the spec; older specs use
    # a path to a separate JSON file.
    if isinstance(id_map_value, dict):
        id_map = id_map_value
    elif id_map_value:
        id_map = load_json(Path(str(id_map_value)))
    else:
        id_map = None
    heatmap_dir = pick("heatmapDir", args.heatmap_dir)
    heatmap_dir = Path(str(heatmap_dir)) if heatmap_dir else None
    if heatmap_dir:
        heatmap_dir.mkdir(parents=True, exist_ok=True)

    reference_components = component_scan.scan(
        load_json(reference_context), reference_root, density, reference_coords)
    actual_components = component_scan.scan(
        load_json(actual_context), actual_root, density, actual_coords)
    matches = component_match.match(
        reference_components, actual_components, id_map, min_coverage)
    diff = component_diff.compare(
        reference_components, actual_components, matches,
        reference_image, actual_image,
        threshold=float(pick("threshold", args.threshold, 8.0)),
        max_changed_percent=float(pick("maxChangedPercent",
                                       args.max_changed_percent, 8.0)),
        review_changed_percent=float(pick("reviewChangedPercent",
                                          args.review_changed_percent, 2.0)),
        position_tolerance=float(pick("positionTolerance",
                                      args.position_tolerance, 2.0)),
        size_tolerance=float(pick("sizeTolerance", args.size_tolerance, 2.0)),
        heatmap_dir=heatmap_dir,
    )
    coverage = matches.get("coverage", {})
    insufficient_data: List[str] = []
    if coverage.get("status") != "pass":
        insufficient_data.append("match coverage is not pass")
    if matches.get("invalidIdMap"):
        insufficient_data.append("invalid id map entries")
    if matches.get("ambiguousMatches"):
        insufficient_data.append("ambiguous component matches")
    if diff.get("insufficientData"):
        insufficient_data.extend(diff["insufficientData"])
    if diff["status"] == "fail" or insufficient_data:
        status = "fail"
    elif diff["status"] == "review":
        status = "review"
    else:
        status = "pass"
    tree = nest(diff["components"], actual_components)
    diagnostics: List[Dict[str, Any]] = []
    for item in diff["components"]:
        if item["status"] == "pass":
            continue
        diagnostics.append({
            "actualId": item["actualId"],
            "figmaRef": item["figmaRef"],
            "name": item["name"],
            "parent": item["parent"],
            "status": item["status"],
            "confidence": item.get("confidence"),
            "suspectedCauses": item["suspectedCauses"],
            "changedPixelPercent": item["independent"]["metrics"]["changedPixelPercent"],
            "geometry": item["geometry"],
        })
    levels: Dict[str, int] = {}
    for item in diff["components"]:
        key = str(item.get("depth", 0))
        levels[key] = levels.get(key, 0) + 1
    return {
        "status": status,
        "global": diff["global"],
        "aggregation": diff["aggregation"],
        "matchCoverage": coverage,
        "ambiguousMatches": matches.get("ambiguousMatches", []),
        "insufficientData": sorted(set(insufficient_data)),
        "levels": levels,
        "components": tree,
        "unmatchedReference": matches.get("unmatchedReference", []),
        "unmatchedActual": matches.get("unmatchedActual", []),
        "diagnostics": diagnostics,
        "thresholds": diff["thresholds"],
        "coordinateModes": {"reference": reference_coords, "actual": actual_coords},
        "interpretation": [
            "Independent component ROIs overlap and are for diagnosis only.",
            "Exclusive ROIs subtract analysed child areas and are the only aggregate.",
            "Suspected causes combine geometry, structure and pixels; pixel diff alone is not proof.",
        ],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", type=Path, help="JSON bundle of the options below")
    parser.add_argument("--reference-context", type=Path)
    parser.add_argument("--actual-context", type=Path)
    parser.add_argument("--reference-image", type=Path)
    parser.add_argument("--actual-image", type=Path)
    parser.add_argument("--reference-root-id")
    parser.add_argument("--actual-root-id")
    parser.add_argument("--density", type=float)
    parser.add_argument("--reference-coords", choices=("raw", "nested"))
    parser.add_argument("--actual-coords", choices=("raw", "nested"))
    parser.add_argument("--id-map", type=Path)
    parser.add_argument("--min-coverage", type=float)
    parser.add_argument("--threshold", type=float)
    parser.add_argument("--max-changed-percent", type=float)
    parser.add_argument("--review-changed-percent", type=float)
    parser.add_argument("--position-tolerance", type=float)
    parser.add_argument("--size-tolerance", type=float)
    parser.add_argument("--heatmap-dir", type=Path)
    parser.add_argument("--out", type=Path)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        report = build(args)
    except Exception as exc:
        print(json.dumps({"status": "error",
                          "error": f"{type(exc).__name__}: {exc}"}, indent=2))
        return 1
    body = json.dumps(report, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(body, encoding="utf-8")
    else:
        print(body, end="")
    print(json.dumps({
        "status": report["status"],
        "report": str(args.out) if args.out else None,
        "diagnostics": len(report["diagnostics"]),
    }, indent=2))
    return 1 if report["status"] == "fail" else 0


if __name__ == "__main__":
    sys.exit(main())
