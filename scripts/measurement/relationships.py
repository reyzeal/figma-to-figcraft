"""Derived relationship graph for spatial fidelity checks."""

from collections import defaultdict
from typing import Any, Dict, Iterable, List, Sequence

if __package__ in (None, ""):
    from bbox import BBox, edge_gap
    from spatial import alignment, containment_metrics, relative_position
else:
    from .bbox import BBox, edge_gap
    from .spatial import alignment, containment_metrics, relative_position


def relation_type(position: Dict[str, Any], reverse: bool = False) -> str:
    relation = position["relation"]
    forward = {
        "b-right-of-a": "left-of",
        "a-right-of-b": "right-of",
        "b-below-a": "above",
        "a-below-b": "below",
        "overlaps": "overlaps",
    }
    if relation not in forward:
        return relation
    if not reverse:
        return forward[relation]
    return {
        "left-of": "right-of",
        "right-of": "left-of",
        "above": "below",
        "below": "above",
        "overlaps": "overlaps",
    }[forward[relation]]


def source_for(box: BBox, default: str) -> str:
    layout_keys = ("layout", "constraints", "layoutMode", "primaryAxisAlignItems")
    if any(key in box.extra for key in layout_keys):
        return "figma-auto-layout"
    return default


def build_relationships(
    boxes: Iterable[BBox],
    tolerance: float = 1.0,
    source: str = "derived-from-bbox",
    max_pairs_per_parent: int = 64,
) -> Dict[str, Any]:
    boxes = list(boxes)
    graph: Dict[str, List[Dict[str, Any]]] = {
        str(box.id): [] for box in boxes if box.id is not None
    }
    by_id = {str(box.id): box for box in boxes if box.id is not None}
    by_parent = defaultdict(list)

    for box in boxes:
        if box.id is None:
            continue
        if box.parent is not None and str(box.parent) in by_id:
            parent = by_id[str(box.parent)]
            data = containment_metrics(parent, box)
            graph[str(box.id)].append({
                "target": parent.id,
                "type": "inside",
                "source": source_for(box, source),
                **data["padding"],
            })
        by_parent[str(box.parent)].append(box)

    for siblings in by_parent.values():
        pairs = 0
        for i, first in enumerate(siblings):
            for second in siblings[i + 1:]:
                if first.id is None or second.id is None:
                    continue
                if pairs >= max_pairs_per_parent:
                    break
                pairs += 1
                position = relative_position(first, second, tolerance)
                aligned = alignment(first, second, tolerance)
                gap = edge_gap(first, second)
                primary = position["relation"]
                horizontal = primary in ("b-right-of-a", "a-right-of-b", "overlaps")
                distance = abs(gap["horizontal"] if horizontal else gap["vertical"])
                item_source = source_for(first, source)
                graph[str(first.id)].append({
                    "target": second.id,
                    "type": relation_type(position),
                    "gap": distance,
                    "alignment": aligned["primary"],
                    "alignment_delta": (
                        aligned["details"][aligned["primary"]]["delta"]
                        if aligned["primary"] else None
                    ),
                    "source": item_source,
                })
                graph[str(second.id)].append({
                    "target": first.id,
                    "type": relation_type(position, reverse=True),
                    "gap": distance,
                    "alignment": aligned["primary"],
                    "alignment_delta": (
                        aligned["details"][aligned["primary"]]["delta"]
                        if aligned["primary"] else None
                    ),
                    "source": source_for(second, source),
                })

    return {
        "nodes": [
            {
                "node": box.id,
                "name": box.name,
                "relationships": graph.get(str(box.id), []),
            }
            for box in boxes
            if box.id is not None
        ]
    }


def relationship_key(item: Dict[str, Any]) -> str:
    return "%s|%s|%s" % (item.get("node"), item.get("target"), item.get("type"))
