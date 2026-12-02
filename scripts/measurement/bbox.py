"""Axis-aligned box primitives shared by the spatial measurement modules."""

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple


def number(value: Any) -> Optional[float]:
    """Coerce plain, string, or MCP-wrapped numbers into a float."""
    if isinstance(value, dict):
        value = value.get("value")
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class BBox:
    x: float
    y: float
    width: float
    height: float
    id: Any = None
    name: str = ""
    parent: Any = None
    rotation: float = 0.0
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def right(self) -> float:
        return self.x + self.width

    @property
    def bottom(self) -> float:
        return self.y + self.height

    @property
    def center_x(self) -> float:
        return self.x + self.width / 2.0

    @property
    def center_y(self) -> float:
        return self.y + self.height / 2.0

    @property
    def area(self) -> float:
        return max(0.0, self.width) * max(0.0, self.height)

    @classmethod
    def from_node(cls, node: Dict[str, Any], absolute: bool = False) -> Optional["BBox"]:
        raw = node.get("absoluteBounds") if absolute else None
        if not isinstance(raw, dict):
            raw = node
        x = number(raw.get("x"))
        y = number(raw.get("y"))
        width = number(raw.get("width"))
        height = number(raw.get("height"))
        if None in (x, y, width, height):
            return None
        rotation = number(node.get("rotation")) or 0.0
        extra = dict(node.get("extra") or {})
        for key in (
            "layout",
            "constraints",
            "layoutMode",
            "primaryAxisAlignItems",
            "primaryAxisSizingMode",
            "counterAxisSizingMode",
            "counterAxisAlignItems",
            "clipsContent",
            "overflow",
            "overflowDirection",
        ):
            if key in node:
                extra[key] = node[key]
        for key in ("minWidth", "minHeight", "maxWidth", "maxHeight"):
            if key in node and key not in extra:
                extra[key] = node[key]
        return cls(
            x=x,
            y=y,
            width=width,
            height=height,
            id=node.get("id"),
            name=str(node.get("name") or ""),
            parent=node.get("parent"),
            rotation=rotation,
            extra=extra,
        )

    def as_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "parent": self.parent,
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
            "rotation": self.rotation,
        }


def intersection(a: BBox, b: BBox) -> Optional[BBox]:
    x0 = max(a.x, b.x)
    y0 = max(a.y, b.y)
    x1 = min(a.right, b.right)
    y1 = min(a.bottom, b.bottom)
    if x1 <= x0 or y1 <= y0:
        return None
    return BBox(x0, y0, x1 - x0, y1 - y0)


def intersection_area(a: BBox, b: BBox) -> float:
    box = intersection(a, b)
    return box.area if box else 0.0


def union_area(a: BBox, b: BBox) -> float:
    return a.area + b.area - intersection_area(a, b)


def iou(a: BBox, b: BBox) -> float:
    union = union_area(a, b)
    return intersection_area(a, b) / union if union else 0.0


def edge_gap(a: BBox, b: BBox) -> Dict[str, Any]:
    """Signed edge gaps. Negative means overlap on that axis."""
    if b.center_x >= a.center_x:
        horizontal = b.x - a.right
        horizontal_relation = "b-right-of-a"
    else:
        horizontal = a.x - b.right
        horizontal_relation = "a-right-of-b"

    if b.center_y >= a.center_y:
        vertical = b.y - a.bottom
        vertical_relation = "b-below-a"
    else:
        vertical = a.y - b.bottom
        vertical_relation = "a-below-b"

    overlap_x = max(0.0, min(a.right, b.right) - max(a.x, b.x))
    overlap_y = max(0.0, min(a.bottom, b.bottom) - max(a.y, b.y))
    return {
        "horizontal": horizontal,
        "vertical": vertical,
        "overlap_x": overlap_x,
        "overlap_y": overlap_y,
        "horizontal_relation": horizontal_relation,
        "vertical_relation": vertical_relation,
        "center_dx": b.center_x - a.center_x,
        "center_dy": b.center_y - a.center_y,
    }


def alignments(a: BBox, b: BBox, tolerance: float = 1.0) -> Dict[str, Dict[str, Any]]:
    pairs = {
        "left": (a.x, b.x),
        "right": (a.right, b.right),
        "center-x": (a.center_x, b.center_x),
        "top": (a.y, b.y),
        "bottom": (a.bottom, b.bottom),
        "center-y": (a.center_y, b.center_y),
    }
    return {
        name: {"delta": other - own, "aligned": abs(other - own) <= tolerance}
        for name, (own, other) in pairs.items()
    }


def containment(parent: BBox, child: BBox, tolerance: float = 0.0) -> Dict[str, Any]:
    padding = {
        "left": child.x - parent.x,
        "right": parent.right - child.right,
        "top": child.y - parent.y,
        "bottom": parent.bottom - child.bottom,
    }
    inside = all(value >= -tolerance for value in padding.values())
    return {"inside": inside, "padding": padding}


def boxes_from_tree(
    data: Any,
    root_id: Any = None,
    absolute: bool = False,
) -> List[BBox]:
    """Walk a JSON tree and collect nodes that look like boxes.

    Accepts FigCraft `inspect_document` / `design_context` JSON, a plain node
    list, or any nested dict with `children`, `layers`, `pages`, or `nodes`.
    When `absolute` is false, x/y are the stored local values. When true,
    x/y are accumulated from ancestors that do not expose absoluteBounds.
    """
    found: List[BBox] = []
    wanted = str(root_id) if root_id is not None else None

    def walk(value: Any, parent: Optional[BBox], inside_root: bool) -> None:
        if isinstance(value, list):
            for item in value:
                walk(item, parent, inside_root)
            return
        if not isinstance(value, dict):
            return

        box = BBox.from_node(value, absolute=False)
        child = box
        if child is not None:
            if wanted is not None and str(child.id) == wanted:
                inside_root = True
            if wanted is not None and not inside_root:
                child = None
            else:
                if parent is not None:
                    child = BBox(
                        x=child.x,
                        y=child.y,
                        width=child.width,
                        height=child.height,
                        id=child.id,
                        name=child.name,
                        parent=parent.id,
                        rotation=child.rotation,
                        extra=child.extra,
                    )
                    if absolute and "absoluteBounds" not in value:
                        child = BBox(
                            x=parent.x + child.x,
                            y=parent.y + child.y,
                            width=child.width,
                            height=child.height,
                            id=child.id,
                            name=child.name,
                            parent=parent.id,
                            rotation=child.rotation,
                            extra=child.extra,
                        )
                if absolute and isinstance(value.get("absoluteBounds"), dict):
                    measured = BBox.from_node(value, absolute=True)
                    if measured is not None:
                        child = BBox(
                            x=measured.x,
                            y=measured.y,
                            width=measured.width,
                            height=measured.height,
                            id=child.id,
                            name=child.name,
                            parent=child.parent,
                            rotation=child.rotation,
                            extra=child.extra,
                        )
                found.append(child)

        next_parent = child if child is not None else parent
        for key in ("children", "layers", "nodes", "pages"):
            nested = value.get(key)
            if nested is not None:
                walk(nested, next_parent, inside_root)

    walk(data, None, wanted is None)
    return found


def index_boxes(boxes: Iterable[BBox]) -> Dict[str, BBox]:
    return {str(box.id): box for box in boxes if box.id is not None}
