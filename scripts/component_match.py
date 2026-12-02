#!/usr/bin/env python3
"""Match FigCraft components to Figma components with auditable fallbacks.

Order: explicit id map, exact id, unique name, structural fingerprint. The
matcher delegates to `measurement.report.build_matches` so hierarchical diffs
and the existing fidelity report share the same matching semantics.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS / "measurement"))

from bbox import BBox, iou  # noqa: E402
from measurement.report import build_matches  # noqa: E402

METHOD_CONFIDENCE = {
    "id-map": "high",
    "exact-id": "high",
    "unique-name": "medium",
    "structural-fingerprint": "low",
}


def as_boxes(components: List[Dict[str, Any]]) -> List[BBox]:
    boxes: List[BBox] = []
    for item in components:
        x, y, width, height = item.get("bbox") or [0, 0, 0, 0]
        boxes.append(BBox(
            x=float(x), y=float(y), width=float(width), height=float(height),
            id=item.get("id"), name=str(item.get("name") or ""),
            parent=item.get("parent"),
        ))
    return boxes


def as_nodes(components: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {str(item["id"]): item for item in components if item.get("id") is not None}


def match(reference: List[Dict[str, Any]], actual: List[Dict[str, Any]],
          id_map: Optional[Dict[str, Any]] = None,
          min_coverage: float = 0.8) -> Dict[str, Any]:
    ref_boxes = as_boxes(reference)
    act_boxes = as_boxes(actual)
    ref_nodes = as_nodes(reference)
    act_nodes = as_nodes(actual)
    result = build_matches(
        [box.id for box in ref_boxes],
        {box.id: box.name for box in ref_boxes},
        [box.id for box in act_boxes],
        {box.id: box.name for box in act_boxes},
        ref_nodes,
        act_nodes,
        ref_boxes,
        act_boxes,
        id_map,
        min_coverage,
    )
    ref_by_id = {str(item.get("id")): item for item in reference}
    act_by_id = {str(item.get("id")): item for item in actual}
    ref_box_by_id = {str(box.id): box for box in ref_boxes}
    act_box_by_id = {str(box.id): box for box in act_boxes}
    rows: List[Dict[str, Any]] = []
    for actual_id, ref_id in result.map.items():
        a = act_by_id.get(str(actual_id), {})
        r = ref_by_id.get(str(ref_id), {})
        ab = act_box_by_id.get(str(actual_id))
        rb = ref_box_by_id.get(str(ref_id))
        geometry: Dict[str, Any] = {}
        if ab and rb:
            geometry = {
                "dx": round(ab.x - rb.x, 3),
                "dy": round(ab.y - rb.y, 3),
                "dw": round(ab.width - rb.width, 3),
                "dh": round(ab.height - rb.height, 3),
                "iou": round(iou(ab, rb), 4),
            }
        method = result.methods.get(str(actual_id))
        rows.append({
            "actualId": str(actual_id),
            "figmaRef": str(ref_id),
            "method": method,
            "confidence": METHOD_CONFIDENCE.get(str(method), "unknown"),
            "evidence": {
                "matchingMethod": method,
                "typeMatch": a.get("type") == r.get("type"),
                "geometry": geometry,
            },
            "name": a.get("name") or r.get("name"),
            "typeMatch": a.get("type") == r.get("type"),
            "geometry": geometry,
        })
    rows.sort(key=lambda item: item["actualId"])
    return {
        "coverage": result.as_dict(),
        "matches": rows,
        "unmatchedReference": result.unmatched_reference,
        "unmatchedActual": result.unmatched_actual,
        "invalidIdMap": result.invalid_id_map,
        "ambiguousMatches": result.ambiguous_matches,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", required=True, type=Path,
                        help="Figma component inventory JSON")
    parser.add_argument("--actual", required=True, type=Path,
                        help="FigCraft component inventory JSON")
    parser.add_argument("--id-map", type=Path)
    parser.add_argument("--min-coverage", type=float, default=0.8)
    parser.add_argument("--out", type=Path)
    return parser


def load_inventory(path: Path) -> List[Dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return data
    return data.get("components", [])


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    id_map = json.loads(args.id_map.read_text(encoding="utf-8")) if args.id_map else None
    report = match(load_inventory(args.reference), load_inventory(args.actual),
                   id_map, args.min_coverage)
    body = json.dumps(report, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(body, encoding="utf-8")
    print(body, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
