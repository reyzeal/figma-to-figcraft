"""Spatial relationships between axis-aligned boxes."""

import math
from statistics import pstdev
from typing import Any, Dict, List, Sequence

if __package__ in (None, ""):
    from bbox import BBox, alignments, containment, edge_gap, intersection, iou
else:
    from .bbox import BBox, alignments, containment, edge_gap, intersection, iou


def relative_distance(a: BBox, b: BBox) -> Dict[str, Any]:
    gap = edge_gap(a, b)
    return {
        "from": a.id,
        "to": b.id,
        "gap_x": gap["horizontal"],
        "gap_y": gap["vertical"],
        "overlap_x": gap["overlap_x"],
        "overlap_y": gap["overlap_y"],
        "center_dx": gap["center_dx"],
        "center_dy": gap["center_dy"],
        "center_distance": math.hypot(gap["center_dx"], gap["center_dy"]),
        "horizontal_relation": gap["horizontal_relation"],
        "vertical_relation": gap["vertical_relation"],
    }


def horizontal_gap(a: BBox, b: BBox) -> float:
    return edge_gap(a, b)["horizontal"]


def vertical_gap(a: BBox, b: BBox) -> float:
    return edge_gap(a, b)["vertical"]


ALIGNMENT_PRIORITY = ("center-y", "center-x", "left", "right", "top", "bottom")


def alignment(a: BBox, b: BBox, tolerance: float = 1.0) -> Dict[str, Any]:
    found = alignments(a, b, tolerance)
    axes = [name for name in ALIGNMENT_PRIORITY if found[name]["aligned"]]
    return {
        "from": a.id,
        "to": b.id,
        "tolerance": tolerance,
        "axes": axes,
        "primary": axes[0] if axes else None,
        "details": found,
    }


def relative_position(a: BBox, b: BBox, tolerance: float = 1.0) -> Dict[str, Any]:
    gap = edge_gap(a, b)
    aligned = alignment(a, b, tolerance)["axes"]
    overlap = intersection(a, b)
    if overlap is not None:
        relation = "overlaps"
    elif abs(gap["center_dx"]) >= abs(gap["center_dy"]):
        relation = gap["horizontal_relation"]
    else:
        relation = gap["vertical_relation"]
    return {
        "from": a.id,
        "to": b.id,
        "relation": relation,
        "overlap": overlap.as_dict() if overlap else None,
        "gap_x": gap["horizontal"],
        "gap_y": gap["vertical"],
        "aligned_axes": aligned,
    }


def anchoring(box: BBox, parent: BBox) -> Dict[str, Any]:
    return {
        "node": box.id,
        "parent": parent.id,
        **containment(parent, box),
    }


def distribution(boxes: Sequence[BBox], axis: str) -> Dict[str, Any]:
    if axis not in ("x", "y"):
        raise ValueError("axis must be 'x' or 'y'")

    def centre(box: BBox) -> float:
        return box.center_x if axis == "x" else box.center_y

    def size(box: BBox) -> float:
        return box.width if axis == "x" else box.height

    ordered = sorted(boxes, key=centre)
    gaps: List[float] = []
    pairs: List[Dict[str, Any]] = []
    for first, second in zip(ordered, ordered[1:]):
        gap = centre(second) - size(second) / 2.0 - (centre(first) + size(first) / 2.0)
        gaps.append(gap)
        pairs.append({"from": first.id, "to": second.id, "gap": gap})
    if not gaps:
        return {"axis": axis, "count": 0, "gaps": [], "pairs": []}
    mean = sum(gaps) / len(gaps)
    return {
        "axis": axis,
        "count": len(gaps),
        "gaps": gaps,
        "pairs": pairs,
        "mean": mean,
        "min": min(gaps),
        "max": max(gaps),
        "stdev": pstdev(gaps),
        "equal": pstdev(gaps) <= 1e-9,
    }


def overlap(a: BBox, b: BBox) -> Dict[str, Any]:
    box = intersection(a, b)
    return {
        "from": a.id,
        "to": b.id,
        "intersects": box is not None,
        "area": box.area if box else 0.0,
        "iou": iou(a, b),
        "box": box.as_dict() if box else None,
    }


def containment_metrics(parent: BBox, child: BBox) -> Dict[str, Any]:
    return anchoring(child, parent)


def proximity(boxes: Sequence[BBox], limit: int = 10) -> List[Dict[str, Any]]:
    pairs: List[Dict[str, Any]] = []
    for i, first in enumerate(boxes):
        for second in boxes[i + 1:]:
            data = relative_distance(first, second)
            distance = math.hypot(
                max(0.0, data["gap_x"]),
                max(0.0, data["gap_y"]),
            )
            pairs.append({
                "from": first.id,
                "to": second.id,
                "distance": distance,
                "gap_x": data["gap_x"],
                "gap_y": data["gap_y"],
                "relation": relative_position(first, second)["relation"],
            })
    pairs.sort(key=lambda item: item["distance"])
    return pairs[:limit]
