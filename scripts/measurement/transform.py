"""Parent-relative and viewport-relative transforms."""

import math
from typing import Any, Dict, Iterable, List, Optional, Tuple

if __package__ in (None, ""):
    from bbox import BBox, index_boxes, number
else:
    from .bbox import BBox, index_boxes, number


def corners(box: BBox) -> List[Tuple[float, float]]:
    angle = math.radians(box.rotation or 0.0)
    cos = math.cos(angle)
    sin = math.sin(angle)
    cx, cy = box.center_x, box.center_y
    points = (
        (box.x, box.y),
        (box.right, box.y),
        (box.right, box.bottom),
        (box.x, box.bottom),
    )
    return [
        (cx + (x - cx) * cos - (y - cy) * sin,
         cy + (x - cx) * sin + (y - cy) * cos)
        for x, y in points
    ]


def axis_aligned_bounds(box: BBox) -> BBox:
    points = corners(box)
    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    return BBox(min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys),
                id=box.id, name=box.name, parent=box.parent, rotation=box.rotation)


def parent_path(box: BBox, boxes: Dict[str, BBox]) -> List[BBox]:
    path: List[BBox] = []
    seen = set()
    parent_id = box.parent
    while parent_id is not None and str(parent_id) not in seen:
        seen.add(str(parent_id))
        parent = boxes.get(str(parent_id))
        if parent is None:
            break
        path.append(parent)
        parent_id = parent.parent
    return path


def absolute_box(box: BBox, boxes: Dict[str, BBox]) -> BBox:
    path = parent_path(box, boxes)
    if not path:
        return box
    rotated = [item for item in path if item.rotation]
    if rotated:
        return axis_aligned_bounds(box)
    x = box.x + sum(item.x for item in path)
    y = box.y + sum(item.y for item in path)
    return BBox(x, y, box.width, box.height, box.id, box.name, box.parent, box.rotation)


def to_local(box: BBox, parent: BBox) -> BBox:
    if parent.rotation:
        return axis_aligned_bounds(box)
    return BBox(
        box.x - parent.x,
        box.y - parent.y,
        box.width,
        box.height,
        box.id,
        box.name,
        parent.id,
        box.rotation,
    )


def rotation_warning(box: BBox, boxes: Dict[str, BBox]) -> Optional[str]:
    chain = [box] + parent_path(box, boxes)
    rotated = [item.id for item in chain if item.rotation]
    if not rotated:
        return None
    return "rotated ancestors: %s; compare absoluteBounds, not raw x/y" % ", ".join(
        str(item) for item in rotated
    )


def viewport_anchors(box: BBox, viewport: BBox) -> Dict[str, Any]:
    xs = {
        "left": abs(box.x - viewport.x),
        "center-x": abs(box.center_x - viewport.center_x),
        "right": abs(box.right - viewport.right),
    }
    ys = {
        "top": abs(box.y - viewport.y),
        "center-y": abs(box.center_y - viewport.center_y),
        "bottom": abs(box.bottom - viewport.bottom),
    }
    candidates = [
        {
            "anchor": "%s-%s" % (y_name, x_name),
            "dx": xs[x_name],
            "dy": ys[y_name],
            "distance": math.hypot(xs[x_name], ys[y_name]),
        }
        for y_name in ys
        for x_name in xs
    ]
    candidates.sort(key=lambda item: item["distance"])
    return {"nearest": candidates[0], "ranking": candidates}


def normalize_nodes(data: Dict[str, Any], root_id: Any = None) -> Dict[str, BBox]:
    boxes: List[BBox] = []
    root = str(root_id) if root_id is not None else None

    def walk(value: Any, parent: Optional[BBox], inside_root: bool) -> None:
        if isinstance(value, list):
            for item in value:
                walk(item, parent, inside_root)
            return
        if not isinstance(value, dict):
            return
        box = BBox.from_node(value)
        if box is not None:
            if root is not None and str(box.id) == root:
                inside_root = True
            if root is None or inside_root:
                box = BBox(
                    box.x, box.y, box.width, box.height, box.id, box.name,
                    parent.id if parent else None, box.rotation, box.extra,
                )
                boxes.append(box)
                parent = box
        for key in ("children", "layers", "nodes", "pages"):
            if key in value:
                walk(value[key], parent, inside_root)

    walk(data, None, root is None)
    return index_boxes(boxes)


def parse_viewport(data: Dict[str, Any], key: str = "viewport") -> Optional[BBox]:
    raw = data.get(key)
    if not isinstance(raw, dict):
        return None
    width = number(raw.get("width"))
    height = number(raw.get("height"))
    if width is None or height is None:
        return None
    return BBox(number(raw.get("x")) or 0.0, number(raw.get("y")) or 0.0, width, height)
