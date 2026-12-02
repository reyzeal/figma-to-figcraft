#!/usr/bin/env python3
"""Compare matched components with independent and exclusive pixel ROIs.

Independent ROIs overlap and are for diagnosis. Exclusive ROIs subtract the
areas of already-analysed children and are the only values aggregated into an
error estimate; component percentages are never summed directly.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

Rect = Tuple[int, int, int, int]

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import pixel_diff  # noqa: E402

ASSET_TYPES = ("image", "vector", "icon", "svg", "shape")


def clamp(rect: Rect, size: Tuple[int, int]) -> Optional[Rect]:
    x0, y0, x1, y1 = rect
    x0 = max(0, min(size[0], x0))
    y0 = max(0, min(size[1], y0))
    x1 = max(0, min(size[0], x1))
    y1 = max(0, min(size[1], y1))
    if x1 <= x0 or y1 <= y0:
        return None
    return (x0, y0, x1, y1)


def union_rect(a: Sequence[int], b: Sequence[int]) -> Rect:
    return (
        min(int(a[0]), int(b[0])), min(int(a[1]), int(b[1])),
        max(int(a[2]), int(b[2])), max(int(a[3]), int(b[3])),
    )


def subtract_rect(rect: Rect, cut: Rect) -> List[Rect]:
    x0, y0, x1, y1 = rect
    cx0, cy0, cx1, cy1 = cut
    ix0, iy0 = max(x0, cx0), max(y0, cy0)
    ix1, iy1 = min(x1, cx1), min(y1, cy1)
    if ix1 <= ix0 or iy1 <= iy0:
        return [rect]
    pieces: List[Rect] = []
    if y0 < iy0:
        pieces.append((x0, y0, x1, iy0))
    if iy1 < y1:
        pieces.append((x0, iy1, x1, y1))
    if x0 < ix0:
        pieces.append((x0, iy0, ix0, iy1))
    if ix1 < x1:
        pieces.append((ix1, iy0, x1, iy1))
    return [piece for piece in pieces
            if piece[2] > piece[0] and piece[3] > piece[1]]


def exclusive_rects(rect: Rect, children: Iterable[Rect]) -> List[Rect]:
    pieces: List[Rect] = [rect]
    for child in children:
        next_pieces: List[Rect] = []
        for piece in pieces:
            next_pieces.extend(subtract_rect(piece, child))
        pieces = next_pieces
    return pieces


def _style_signature(node: Dict[str, Any]) -> Optional[str]:
    for key in ("fill", "fills", "backgroundColor", "stroke", "strokes"):
        if key in node and node[key] is not None:
            return json.dumps(node[key], sort_keys=True, default=str)
    return None


def classify(node: Dict[str, Any], reference: Dict[str, Any],
             geometry: Dict[str, Any], metrics: Dict[str, float],
             structural: Dict[str, Any], position_tolerance: float,
             size_tolerance: float, pixel_threshold: float) -> List[str]:
    causes: List[str] = []
    if abs(float(geometry.get("dx", 0))) > position_tolerance or \
            abs(float(geometry.get("dy", 0))) > position_tolerance:
        causes.append("position-mismatch")
    if abs(float(geometry.get("dw", 0))) > size_tolerance or \
            abs(float(geometry.get("dh", 0))) > size_tolerance:
        causes.append("size-mismatch")
    if structural["typeChanged"] or structural["parentChanged"] or \
            structural["childCountChanged"]:
        causes.append("structural-mismatch")
    actual_style, reference_style = _style_signature(node), _style_signature(reference)
    if actual_style is not None and reference_style is not None and \
            actual_style != reference_style:
        causes.append("color-mismatch")
    changed = float(metrics.get("changedPixelPercent", 0.0))
    if changed > pixel_threshold:
        kind = str(node.get("type") or "").lower()
        if "text" in kind:
            causes.append("typography-mismatch")
        if any(token in kind for token in ASSET_TYPES):
            causes.append("asset-mismatch")
        if not causes or causes == ["structural-mismatch", "color-mismatch"] or \
                causes == ["color-mismatch"]:
            causes.append("rendering-mismatch")
        if "position-mismatch" in causes or "size-mismatch" in causes:
            causes.append("rendering-mismatch")
    if not causes and changed > 0:
        causes.append("unknown")
    unique: List[str] = []
    for cause in causes:
        if cause not in unique:
            unique.append(cause)
    return unique


def summarize(report: Dict[str, Any], image_size: Tuple[int, int],
              roi: Optional[Rect] = None) -> Dict[str, Any]:
    del image_size  # retained for call-site readability
    return {
        "status": report["status"],
        "failures": report["failures"],
        "roi": list(roi) if roi is not None else None,
        "metrics": report["metrics"],
        "topRegions": report["topRegions"][:3],
    }


def compare(reference_inventory: List[Dict[str, Any]],
            actual_inventory: List[Dict[str, Any]],
            matches: Dict[str, Any], reference_image: Path, actual_image: Path,
            threshold: float = 8.0, max_changed_percent: float = 8.0,
            review_changed_percent: float = 2.0,
            position_tolerance: float = 2.0, size_tolerance: float = 2.0,
            heatmap_dir: Optional[Path] = None) -> Dict[str, Any]:
    global_report = pixel_diff.run(
        reference_image, actual_image, threshold=threshold, normalize="error",
        heatmap=(heatmap_dir / "global.png").resolve() if heatmap_dir else None,
        max_changed_percent=max_changed_percent,
    )
    size = tuple(global_report["normalization"]["size"])
    ref_by_id = {str(item.get("id")): item for item in reference_inventory}
    act_by_id = {str(item.get("id")): item for item in actual_inventory}
    child_boxes: Dict[str, List[Tuple[str, Rect]]] = {}
    for item in actual_inventory:
        parent = item.get("parent")
        box = clamp(tuple(item["pixelBox"]), size) if item.get("pixelBox") else None
        if parent is None or box is None:
            continue
        child_boxes.setdefault(str(parent), []).append((str(item.get("id")), box))
    reference_child_boxes: Dict[str, List[Tuple[str, Rect]]] = {}
    for item in reference_inventory:
        parent = item.get("parent")
        box = clamp(tuple(item["pixelBox"]), size) if item.get("pixelBox") else None
        if parent is None or box is None:
            continue
        reference_child_boxes.setdefault(str(parent), []).append((str(item.get("id")), box))
    ref_to_actual = {str(row["figmaRef"]): str(row["actualId"])
                     for row in matches.get("matches", [])}
    rows: List[Dict[str, Any]] = []
    for row in matches.get("matches", []):
        actual_id = str(row["actualId"])
        ref_id = str(row["figmaRef"])
        actual = act_by_id.get(actual_id, {})
        reference = ref_by_id.get(ref_id, {})
        geometry = row.get("geometry") or {}
        independent_box = union_rect(
            actual.get("pixelBox") or [0, 0, 0, 0],
            reference.get("pixelBox") or [0, 0, 0, 0],
        )
        independent_roi = clamp(independent_box, size)
        if independent_roi is None:
            continue
        heatmap = (heatmap_dir / f"{actual_id.replace(':', '_')}.png").resolve() \
            if heatmap_dir else None
        independent = pixel_diff.run(
            reference_image, actual_image, roi=independent_roi,
            threshold=threshold, normalize="error", heatmap=heatmap,
        )
        ref_parent_for_roi = ref_id
        actual_children = child_boxes.get(actual_id, [])
        actual_child_ids = {item_id for item_id, _ in actual_children}
        child_rois = [box for _, box in actual_children]
        for ref_child_id, box in reference_child_boxes.get(ref_parent_for_roi, []):
            if ref_to_actual.get(ref_child_id) in actual_child_ids:
                child_rois.append(box)
        exclusive_rois: List[Rect] = []
        for piece in exclusive_rects(independent_roi, child_rois):
            bounded = clamp(piece, size)
            if bounded is not None:
                exclusive_rois.append(bounded)
        exclusive_runs = [
            pixel_diff.run(reference_image, actual_image, roi=roi,
                           threshold=threshold, normalize="error")
            for roi in exclusive_rois
        ]
        exclusive_area = sum(
            (roi[2] - roi[0]) * (roi[3] - roi[1]) for roi in exclusive_rois
        )
        exclusive_changed = sum(
            item["metrics"]["changedPixelCount"] for item in exclusive_runs
        )
        exclusive_percent = (
            100.0 * exclusive_changed / exclusive_area if exclusive_area else None
        )
        parent_of_actual = str(actual.get("parent") or "")
        parent_of_ref = str(reference.get("parent") or "")
        actual_parent = act_by_id.get(parent_of_actual, {})
        ref_parent = ref_by_id.get(parent_of_ref, {})
        structural = {
            "typeChanged": actual.get("type") != reference.get("type"),
            # Names differ across Figma and FigCraft by design. When the
            # explicit id map proves both parents are the same paired node,
            # the relationship is unchanged even if labels differ.
            "parentChanged": (
                ref_to_actual.get(parent_of_ref) != parent_of_actual
                and (
                    actual_parent.get("name") or parent_of_actual
                ) != (ref_parent.get("name") or parent_of_ref)
            ),
            "childCountChanged": len(actual.get("children") or []) != len(
                reference.get("children") or []
            ),
            "matchMethod": row.get("method"),
        }
        suspected = classify(
            actual, reference, geometry, independent["metrics"], structural,
            position_tolerance, size_tolerance, max_changed_percent,
        )
        independent_percent = independent["metrics"]["changedPixelPercent"]
        geometry_fail = (
            abs(float(geometry.get("dx", 0))) > position_tolerance or
            abs(float(geometry.get("dy", 0))) > position_tolerance or
            abs(float(geometry.get("dw", 0))) > size_tolerance or
            abs(float(geometry.get("dh", 0))) > size_tolerance
        )
        structural_fail = (
            structural["typeChanged"] or structural["parentChanged"] or
            structural["childCountChanged"]
        )
        failed = (independent_percent > max_changed_percent or geometry_fail or
                  structural_fail or
                  (exclusive_percent is not None and
                   exclusive_percent > max_changed_percent))
        review = (independent_percent > review_changed_percent or
                  (exclusive_percent is not None and
                   exclusive_percent > review_changed_percent))
        rows.append({
            "actualId": actual_id,
            "figmaRef": ref_id,
            "name": actual.get("name") or reference.get("name"),
            "type": actual.get("type"),
            "parent": actual.get("parent"),
            "depth": int(actual.get("depth") or 0),
            "confidence": row.get("confidence"),
            "matchEvidence": row.get("evidence"),
            "bbox": list(actual.get("pixelBox") or []),
            "figmaBbox": list(reference.get("pixelBox") or []),
            "status": "fail" if failed else ("review" if review else "pass"),
            "suspectedCauses": suspected,
            "geometry": geometry,
            "structural": structural,
            "independent": summarize(independent, size, independent_roi),
            "exclusive": {
                "rois": [list(roi) for roi in exclusive_rois],
                "area": exclusive_area,
                "changedPixelCount": exclusive_changed,
                "changedPixelPercent": (round(exclusive_percent, 4)
                                        if exclusive_percent is not None else None),
                "metrics": [
                    {"roi": list(roi), "metrics": item["metrics"]}
                    for roi, item in zip(exclusive_rois, exclusive_runs)
                ],
            },
        })
    coverage = matches.get("coverage") or {}
    insufficient_data: List[str] = []
    if coverage.get("status") != "pass":
        insufficient_data.append("match coverage is not pass")
    if not reference_inventory or not actual_inventory:
        insufficient_data.append("empty component inventory")
    if not rows:
        insufficient_data.append("no matched components")
    total_area = sum(item["exclusive"]["area"] for item in rows)
    total_changed = sum(item["exclusive"]["changedPixelCount"] for item in rows)
    aggregate = {
        "method": "exclusive-roi",
        "note": "Child areas are subtracted; component percentages are not summed.",
        "area": total_area,
        "changedPixelCount": total_changed,
        "changedPixelPercent": round(100.0 * total_changed / total_area, 4)
        if total_area else None,
        "globalChangedPixelPercent": global_report["metrics"]["changedPixelPercent"],
    }
    return {
        "status": "fail" if (insufficient_data or
                             global_report["status"] == "fail" or
                             any(item["status"] == "fail" for item in rows))
                  else ("review" if any(item["status"] == "review" for item in rows)
                        else "pass"),
        "insufficientData": insufficient_data,
        "thresholds": {
            "pixelThreshold": threshold,
            "maxChangedPercent": max_changed_percent,
            "reviewChangedPercent": review_changed_percent,
            "positionTolerance": position_tolerance,
            "sizeTolerance": size_tolerance,
        },
        "global": summarize(global_report, size),
        "aggregation": aggregate,
        "components": rows,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference-components", required=True, type=Path)
    parser.add_argument("--actual-components", required=True, type=Path)
    parser.add_argument("--matches", required=True, type=Path)
    parser.add_argument("--reference-image", required=True, type=Path)
    parser.add_argument("--actual-image", required=True, type=Path)
    parser.add_argument("--threshold", type=float, default=8.0)
    parser.add_argument("--max-changed-percent", type=float, default=8.0)
    parser.add_argument("--review-changed-percent", type=float, default=2.0)
    parser.add_argument("--position-tolerance", type=float, default=2.0)
    parser.add_argument("--size-tolerance", type=float, default=2.0)
    parser.add_argument("--heatmap-dir", type=Path)
    parser.add_argument("--out", type=Path)
    return parser


def load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def load_components(path: Path) -> List[Dict[str, Any]]:
    data = load(path)
    return data if isinstance(data, list) else data.get("components", [])


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.heatmap_dir:
        args.heatmap_dir.mkdir(parents=True, exist_ok=True)
    report = compare(
        load_components(args.reference_components),
        load_components(args.actual_components),
        load(args.matches),
        args.reference_image, args.actual_image,
        threshold=args.threshold,
        max_changed_percent=args.max_changed_percent,
        review_changed_percent=args.review_changed_percent,
        position_tolerance=args.position_tolerance,
        size_tolerance=args.size_tolerance,
        heatmap_dir=args.heatmap_dir,
    )
    body = json.dumps(report, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(body, encoding="utf-8")
    print(json.dumps({
        "status": report["status"],
        "global": report["global"]["metrics"],
        "aggregation": report["aggregation"],
        "failures": [item["name"] for item in report["components"]
                     if item["status"] == "fail"],
        "report": str(args.out) if args.out else None,
    }, indent=2))
    return 1 if report["status"] == "fail" else 0


if __name__ == "__main__":
    sys.exit(main())
