#!/usr/bin/env python3
"""Measure painted SVG geometry without an SVG renderer or external packages.

The old icon-box helper used control-point bounds, which overestimates curves.
This module walks path commands (including arcs), finds exact quadratic and
cubic extrema, applies nested transforms, and accounts for stroke width. It is
the geometry source used by `fix_icon_boxes.py`.

Limits: text, filters, clipping paths, masks, markers and CSS files are not
evaluated; they are reported as warnings instead of being guessed. Arc bounds
use the SVG endpoint-to-centre conversion split into cubic segments, accurate
to well below 0.01 user units for UI icons.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

Point = Tuple[float, float]
Matrix = Tuple[float, float, float, float, float, float]
BBox = Tuple[float, float, float, float]

IDENTITY: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
NUM_RE = re.compile(r"-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
CMD_RE = re.compile(r"([MmLlHhVvCcSsQqTtAaZz])([^MmLlHhVvCcSsQqTtAaZz]*)")
FUNC_RE = re.compile(
    r"(matrix|translate|scale|rotate|skewX|skewY)\s*\(([^)]*)\)", re.I)


def mul(first: Matrix, second: Matrix) -> Matrix:
    a1, b1, c1, d1, e1, f1 = first
    a2, b2, c2, d2, e2, f2 = second
    return (
        a1 * a2 + c1 * b2,
        b1 * a2 + d1 * b2,
        a1 * c2 + c1 * d2,
        b1 * c2 + d1 * d2,
        a1 * e2 + c1 * f2 + e1,
        b1 * e2 + d1 * f2 + f1,
    )


def apply(matrix: Matrix, point: Point) -> Point:
    a, b, c, d, e, f = matrix
    x, y = point
    return (a * x + c * y + e, b * x + d * y + f)


def linear_scale(matrix: Matrix) -> float:
    a, b, c, d, _, _ = matrix
    return max(math.hypot(a, b), math.hypot(c, d))


def parse_transform(value: Optional[str]) -> Matrix:
    result = IDENTITY
    if not value:
        return result
    for match in FUNC_RE.finditer(value):
        name = match.group(1).lower()
        nums = [float(v) for v in NUM_RE.findall(match.group(2))]
        if name == "matrix" and len(nums) == 6:
            part = tuple(nums)
        elif name == "translate":
            part = (1.0, 0.0, 0.0, 1.0, nums[0], nums[1] if len(nums) > 1 else 0.0)
        elif name == "scale":
            sx = nums[0]
            sy = nums[1] if len(nums) > 1 else sx
            part = (sx, 0.0, 0.0, sy, 0.0, 0.0)
        elif name == "rotate":
            angle = math.radians(nums[0])
            cos, sin = math.cos(angle), math.sin(angle)
            part = (cos, sin, -sin, cos, 0.0, 0.0)
            if len(nums) >= 3:
                cx, cy = nums[1], nums[2]
                part = mul((1, 0, 0, 1, cx, cy),
                           mul(part, (1, 0, 0, 1, -cx, -cy)))
        elif name == "skewx" and nums:
            part = (1.0, 0.0, math.tan(math.radians(nums[0])), 1.0, 0.0, 0.0)
        elif name == "skewy" and nums:
            part = (1.0, math.tan(math.radians(nums[0])), 0.0, 1.0, 0.0, 0.0)
        else:
            raise ValueError(f"unsupported transform: {match.group(0)}")
        result = mul(result, part)
    return result


@dataclass
class Cubic:
    points: Tuple[Point, Point, Point, Point]


@dataclass
class Subpath:
    segments: List[Cubic]
    closed: bool = False


def cubic_bbox(curve: Cubic) -> BBox:
    """Tight axis-aligned bbox of one cubic, including derivative extrema."""
    # A Bézier stays inside the convex hull of its control points, but the
    # control points are not painted. Only endpoints and derivative extrema
    # belong in a tight axis-aligned bbox.
    xs = [curve.points[0][0], curve.points[-1][0]]
    ys = [curve.points[0][1], curve.points[-1][1]]
    p0, p1, p2, p3 = curve.points
    for axis in (0, 1):
        # Derivative, divided by 3: a*t^2 + b*t + c.
        a = -p0[axis] + 3 * p1[axis] - 3 * p2[axis] + p3[axis]
        b = 2 * (p0[axis] - 2 * p1[axis] + p2[axis])
        c = p1[axis] - p0[axis]
        roots = []
        if abs(a) < 1e-12:
            if abs(b) > 1e-12:
                roots.append(-c / b)
        else:
            disc = b * b - 4 * a * c
            if disc >= 0:
                sqrt = math.sqrt(disc)
                roots.extend(((-b + sqrt) / (2 * a), (-b - sqrt) / (2 * a)))
        for t in roots:
            if 0.0 < t < 1.0:
                u = 1 - t
                value = (u**3 * p0[axis] + 3 * u*u*t * p1[axis]
                         + 3 * u*t*t * p2[axis] + t**3 * p3[axis])
                if axis == 0:
                    xs.append(value)
                else:
                    ys.append(value)
    return min(xs), min(ys), max(xs), max(ys)


def union_bbox(boxes: Iterable[BBox]) -> Optional[BBox]:
    boxes = list(boxes)
    if not boxes:
        return None
    return (min(box[0] for box in boxes), min(box[1] for box in boxes),
            max(box[2] for box in boxes), max(box[3] for box in boxes))


def expand_bbox(box: BBox, radius: float) -> BBox:
    return box[0] - radius, box[1] - radius, box[2] + radius, box[3] + radius


def shifted_quadratic(p0: Point, control: Point, p1: Point) -> Cubic:
    c1 = (p0[0] + 2 * (control[0] - p0[0]) / 3,
          p0[1] + 2 * (control[1] - p0[1]) / 3)
    c2 = (p1[0] + 2 * (control[0] - p1[0]) / 3,
          p1[1] + 2 * (control[1] - p1[1]) / 3)
    return Cubic((p0, c1, c2, p1))


def arc_cubics(p0: Point, rx: float, ry: float, phi: float,
               large: bool, sweep: bool, p1: Point) -> List[Cubic]:
    """Endpoint-parameterised elliptical arc, split into <=90 degree cubics."""
    if p0 == p1:
        return []
    if rx == 0 or ry == 0:
        return [Cubic((p0, p0, p1, p1))]
    rx, ry = abs(rx), abs(ry)
    angle = math.radians(phi)
    cos, sin = math.cos(angle), math.sin(angle)
    dx, dy = (p0[0] - p1[0]) / 2, (p0[1] - p1[1]) / 2
    x1 = cos * dx + sin * dy
    y1 = -sin * dx + cos * dy
    lam = x1*x1 / (rx*rx) + y1*y1 / (ry*ry)
    if lam > 1:
        scale = math.sqrt(lam)
        rx, ry = rx * scale, ry * scale
    sign = 1 if large != sweep else -1
    numerator = rx*rx*ry*ry - rx*rx*y1*y1 - ry*ry*x1*x1
    denominator = rx*rx*y1*y1 + ry*ry*x1*x1
    coef = sign * math.sqrt(max(0.0, numerator / denominator)) if denominator else 0.0
    cx = coef * rx * y1 / ry
    cy = -coef * ry * x1 / rx
    theta1 = math.atan2((y1 - cy) / ry, (x1 - cx) / rx)
    ux, uy = (x1 - cx) / rx, (y1 - cy) / ry
    vx, vy = (-x1 - cx) / rx, (-y1 - cy) / ry
    delta = math.atan2(ux * vy - uy * vx, ux * vx + uy * vy)
    if not sweep and delta > 0:
        delta -= 2 * math.pi
    elif sweep and delta < 0:
        delta += 2 * math.pi
    centre = ((cos * cx - sin * cy + (p0[0] + p1[0]) / 2),
              (sin * cx + cos * cy + (p0[1] + p1[1]) / 2))
    count = max(1, math.ceil(abs(delta) / (math.pi / 2)))
    step = delta / count
    alpha = 4 / 3 * math.tan(step / 4)
    result = []
    for index in range(count):
        t1 = theta1 + index * step
        t2 = t1 + step

        def point(theta: float) -> Point:
            return (centre[0] + rx * math.cos(theta) * cos
                    - ry * math.sin(theta) * sin,
                    centre[1] + rx * math.cos(theta) * sin
                    + ry * math.sin(theta) * cos)

        def deriv(theta: float) -> Point:
            return (-rx * math.sin(theta) * cos - ry * math.cos(theta) * sin,
                    -rx * math.sin(theta) * sin + ry * math.cos(theta) * cos)

        start, end = point(t1), point(t2)
        d1, d2 = deriv(t1), deriv(t2)
        result.append(Cubic((
            start,
            (start[0] + alpha * d1[0], start[1] + alpha * d1[1]),
            (end[0] - alpha * d2[0], end[1] - alpha * d2[1]),
            end,
        )))
    return result


def parse_path(d: str) -> List[Subpath]:
    subpaths: List[Subpath] = []
    current: Optional[Subpath] = None
    cur = (0.0, 0.0)
    start = (0.0, 0.0)
    previous_cubic_control: Optional[Point] = None
    previous_quad_control: Optional[Point] = None
    previous_command = ""

    def add_line(target: Point) -> None:
        nonlocal current, cur
        if current is None:
            current = Subpath([])
            subpaths.append(current)
        if target != cur:
            current.segments.append(Cubic((cur, cur, target, target)))
        cur = target

    for command, body in CMD_RE.findall(d):
        nums = [float(value) for value in NUM_RE.findall(body)]
        upper = command.upper()
        relative = command.islower()
        offset = cur if relative else (0.0, 0.0)

        def absolute(index: int) -> Point:
            return (nums[index] + offset[0], nums[index + 1] + offset[1])

        if upper == "Z":
            if current:
                current.closed = True
                if cur != start:
                    add_line(start)
            cur = start
            previous_cubic_control = previous_quad_control = None
            previous_command = upper
            continue
        if not nums:
            continue

        if upper == "M":
            for index in range(0, len(nums) - 1, 2):
                target = absolute(index)
                if index == 0:
                    current = Subpath([])
                    subpaths.append(current)
                    cur = target
                    start = target
                else:
                    add_line(target)
            previous_cubic_control = previous_quad_control = None
        elif upper == "L":
            for index in range(0, len(nums) - 1, 2):
                add_line(absolute(index))
            previous_cubic_control = previous_quad_control = None
        elif upper == "H":
            for value in nums:
                add_line((value + offset[0], cur[1]))
            previous_cubic_control = previous_quad_control = None
        elif upper == "V":
            for value in nums:
                add_line((cur[0], value + offset[1]))
            previous_cubic_control = previous_quad_control = None
        elif upper in ("C", "S"):
            step = 6 if upper == "C" else 4
            for index in range(0, len(nums) - step + 1, step):
                if upper == "C":
                    c1, c2, end = (absolute(index), absolute(index + 2),
                                   absolute(index + 4))
                else:
                    c1 = (2 * cur[0] - previous_cubic_control[0],
                          2 * cur[1] - previous_cubic_control[1]) \
                        if previous_cubic_control and previous_command in ("C", "S") else cur
                    c2, end = absolute(index), absolute(index + 2)
                if current is None:
                    current = Subpath([])
                    subpaths.append(current)
                current.segments.append(Cubic((cur, c1, c2, end)))
                cur = end
                previous_cubic_control = c2
            previous_quad_control = None
        elif upper in ("Q", "T"):
            step = 4 if upper == "Q" else 2
            for index in range(0, len(nums) - step + 1, step):
                if upper == "Q":
                    control, end = absolute(index), absolute(index + 2)
                else:
                    control = (2 * cur[0] - previous_quad_control[0],
                               2 * cur[1] - previous_quad_control[1]) \
                        if previous_quad_control and previous_command in ("Q", "T") else cur
                    end = absolute(index)
                if current is None:
                    current = Subpath([])
                    subpaths.append(current)
                current.segments.append(shifted_quadratic(cur, control, end))
                cur = end
                previous_quad_control = control
            previous_cubic_control = None
        elif upper == "A":
            for index in range(0, len(nums) - 6, 7):
                rx, ry, phi = nums[index], nums[index + 1], nums[index + 2]
                large, sweep = bool(nums[index + 3]), bool(nums[index + 4])
                end = absolute(index + 5)
                if current is None:
                    current = Subpath([])
                    subpaths.append(current)
                current.segments.extend(
                    arc_cubics(cur, rx, ry, phi, large, sweep, end))
                cur = end
            previous_cubic_control = previous_quad_control = None
        previous_command = upper
    return [path for path in subpaths if path.segments]


def transform_subpaths(paths: Sequence[Subpath], matrix: Matrix) -> List[Subpath]:
    return [Subpath([Cubic(tuple(apply(matrix, point) for point in curve.points))
                     for curve in path.segments], path.closed)
            for path in paths]


def path_bbox(paths: Sequence[Subpath]) -> Optional[BBox]:
    return union_bbox(cubic_bbox(segment) for path in paths
                      for segment in path.segments)


def unit_normal(start: Point, end: Point) -> Point:
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = math.hypot(dx, dy)
    if length == 0:
        return (0.0, 0.0)
    return (-dy / length, dx / length)


def point_box(point: Point) -> BBox:
    return point[0], point[1], point[0], point[1]


def stroke_bbox(paths: Sequence[Subpath], width: float, matrix: Matrix,
                linecap: str, linejoin: str, miterlimit: float) -> Optional[BBox]:
    """Painted stroke bounds, including caps and miter joins.

    Curved segments use their tight fill bbox expanded by half the stroke.
    Straight end caps and joins use explicit normals so butt caps do not
    over-report and miter joins are not under-reported.
    """
    half = width / 2 * linear_scale(matrix)
    fill = path_bbox(paths)
    if fill is None or half <= 0:
        return fill
    boxes = []
    for path in paths:
        segments = path.segments
        for index, curve in enumerate(segments):
            p0, p1 = curve.points[0], curve.points[-1]
            box = cubic_bbox(curve)
            if p0 == p1:
                boxes.append(expand_bbox(box, half if linecap != "butt" else 0))
                continue
            normal = unit_normal(p0, p1)
            if linecap == "butt" and index == 0 and not path.closed:
                boxes.extend([
                    point_box((p0[0] + normal[0] * half,
                               p0[1] + normal[1] * half)),
                    point_box((p0[0] - normal[0] * half,
                               p0[1] - normal[1] * half)),
                ])
            else:
                boxes.append(expand_bbox(box, half))
            if linecap == "butt" and index == len(segments) - 1 and not path.closed:
                boxes.extend([
                    point_box((p1[0] + normal[0] * half,
                               p1[1] + normal[1] * half)),
                    point_box((p1[0] - normal[0] * half,
                               p1[1] - normal[1] * half)),
                ])
            if index + 1 < len(segments):
                next_end = segments[index + 1].points[-1]
                next_normal = unit_normal(p1, next_end)
                if next_normal != (0.0, 0.0):
                    if linejoin == "miter":
                        sx, sy = normal[0] + next_normal[0], normal[1] + next_normal[1]
                        length = math.hypot(sx, sy)
                        if length:
                            sx, sy = sx / length, sy / length
                            dot = sx * normal[0] + sy * normal[1]
                            if dot > 0:
                                reach = min(half / dot, half * miterlimit)
                                boxes.append(point_box((p1[0] + sx * reach,
                                                        p1[1] + sy * reach)))
                                boxes.append(point_box((p1[0] - sx * reach,
                                                        p1[1] - sy * reach)))
                    boxes.append(expand_bbox(point_box(p1), half))
    return union_bbox(boxes)


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def style_of(element: ET.Element, inherited: Dict[str, str]) -> Dict[str, str]:
    style = dict(inherited)
    for key, value in element.attrib.items():
        name = local_name(key)
        if name in {"fill", "stroke", "stroke-width", "stroke-linecap",
                    "stroke-linejoin", "stroke-miterlimit", "vector-effect",
                    "opacity"}:
            style[name] = value
    for chunk in (element.get("style") or "").split(";"):
        if ":" in chunk:
            key, value = chunk.split(":", 1)
            style[key.strip().lower()] = value.strip()
    return style


def is_painted(style: Dict[str, str]) -> bool:
    return (style.get("fill", "black").strip().lower() != "none"
            or style.get("stroke", "none").strip().lower() != "none")


def shape_paths(element: ET.Element) -> List[Subpath]:
    tag = local_name(element.tag)
    number = lambda key, default=0.0: float(element.get(key, default))
    if tag == "path":
        return parse_path(element.get("d", ""))
    if tag == "rect":
        x, y = number("x"), number("y")
        w, h = number("width"), number("height")
        if w <= 0 or h <= 0:
            return []
        points = [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]
        return [Subpath([Cubic((a, a, b, b)) for a, b in
                         zip(points, points[1:] + points[:1])], True)]
    if tag == "circle":
        cx, cy, r = number("cx"), number("cy"), number("r")
        return parse_path(
            f"M {cx-r} {cy} A {r} {r} 0 1 0 {cx+r} {cy} "
            f"A {r} {r} 0 1 0 {cx-r} {cy} Z") if r > 0 else []
    if tag == "ellipse":
        cx, cy, rx, ry = number("cx"), number("cy"), number("rx"), number("ry")
        return parse_path(
            f"M {cx-rx} {cy} A {rx} {ry} 0 1 0 {cx+rx} {cy} "
            f"A {rx} {ry} 0 1 0 {cx-rx} {cy} Z") if rx > 0 and ry > 0 else []
    if tag == "line":
        return parse_path(f"M {number('x1')} {number('y1')} "
                          f"L {number('x2')} {number('y2')}")
    if tag in ("polyline", "polygon"):
        nums = [float(v) for v in NUM_RE.findall(element.get("points", ""))]
        if len(nums) < 4:
            return []
        body = f"M {nums[0]} {nums[1]} " + " ".join(
            f"L {nums[i]} {nums[i+1]}" for i in range(2, len(nums) - 1, 2))
        if tag == "polygon":
            body += f" Z"
        return parse_path(body)
    return []


SKIP_TAGS = {"defs", "clippath", "mask", "lineargradient", "radialgradient",
             "pattern", "filter", "marker", "style", "script", "title", "desc"}


def analyze_svg(path: Path, display_width: Optional[float] = None,
                display_height: Optional[float] = None) -> Dict:
    root = ET.parse(path).getroot()
    if local_name(root.tag) != "svg":
        raise ValueError(f"{path}: root is not <svg>")
    if any(local_name(child.tag) == "use" for child in root.iter()):
        raise ValueError(f"{path}: <use> elements need renderer evaluation")
    viewbox = [float(value) for value in
               NUM_RE.findall(root.get("viewBox", ""))]
    if len(viewbox) != 4:
        size = [float(value) for value in
                NUM_RE.findall(root.get("width", "") + " " + root.get("height", ""))]
        viewbox = [0.0, 0.0] + (size[:2] if len(size) >= 2 else [0.0, 0.0])
    vx, vy, vw, vh = viewbox
    if vw <= 0 or vh <= 0:
        raise ValueError(f"{path}: cannot determine viewBox size")
    dw = display_width if display_width is not None else vw
    dh = display_height if display_height is not None else vh
    sx, sy = dw / vw, dh / vh
    warnings: List[str] = []
    fill_boxes: List[BBox] = []
    stroke_boxes: List[BBox] = []
    painted_paths = 0
    unsupported: List[str] = []

    def walk(element: ET.Element, parent_matrix: Matrix,
             inherited: Dict[str, str]) -> None:
        nonlocal painted_paths
        tag = local_name(element.tag)
        if tag in SKIP_TAGS:
            return
        style = style_of(element, inherited)
        matrix = mul(parent_matrix, parse_transform(element.get("transform")))
        paths = shape_paths(element)
        if paths:
            if is_painted(style):
                painted_paths += 1
                box = path_bbox(transform_subpaths(paths, matrix))
                if box:
                    fill_boxes.append(box)
                if style.get("stroke", "none").lower() != "none":
                    width = float(style.get("stroke-width", "1"))
                    sbox = stroke_bbox(
                        transform_subpaths(paths, matrix), width, matrix,
                        style.get("stroke-linecap", "butt"),
                        style.get("stroke-linejoin", "miter"),
                        float(style.get("stroke-miterlimit", "4")))
                    if sbox:
                        stroke_boxes.append(sbox)
        elif tag not in ("g", "svg"):
            unsupported.append(tag)
        for child in element:
            walk(child, matrix, style)

    walk(root, IDENTITY, {})
    if unsupported:
        warnings.append("unsupported elements: " + ", ".join(
            sorted(set(unsupported))))
    fill = union_bbox(fill_boxes)
    stroke = union_bbox(stroke_boxes)
    painted = union_bbox([box for box in (fill, stroke) if box])
    if painted is None:
        raise ValueError(f"{path}: no painted geometry")

    def relative(box: Optional[BBox]) -> Optional[BBox]:
        if box is None:
            return None
        return (box[0] - vx, box[1] - vy, box[2] - vx, box[3] - vy)

    return {
        "source": str(path),
        "viewBox": [vx, vy, vw, vh],
        "display": [dw, dh],
        "scale": [sx, sy],
        "paintedPaths": painted_paths,
        "fillBox": list(fill) if fill else None,
        "strokeBox": list(stroke) if stroke else None,
        "paintedBox": list(painted),
        "viewBoxPaintedBox": list(relative(painted)),
        "size": [painted[2] - painted[0], painted[3] - painted[1]],
        "displaySize": [(painted[2] - painted[0]) * sx,
                        (painted[3] - painted[1]) * sy],
        "originOffset": [painted[0] - vx, painted[1] - vy],
        "warnings": warnings,
    }


def analyze_for_box(path: Path, display_width: Optional[float] = None,
                    display_height: Optional[float] = None) -> Tuple[float, float, float, float]:
    """Compatibility helper returning (minX, minY, width, height) in viewBox units."""
    data = analyze_svg(path, display_width, display_height)
    x0, y0, x1, y1 = data["viewBoxPaintedBox"]
    return x0, y0, x1 - x0, y1 - y0


def compare_box(data: Dict, box: Sequence[float], tolerance: float) -> Dict:
    expected = [float(value) for value in box]
    x0, y0, x1, y1 = data["viewBoxPaintedBox"]
    actual = [x0, y0, x1 - x0, y1 - y0]
    if len(expected) != 4:
        raise ValueError("box must be x,y,width,height")
    diffs = [actual[index] - expected[index] for index in range(4)]
    failed = [name for index, name in enumerate(("x", "y", "width", "height"))
              if abs(diffs[index]) > tolerance]
    return {
        "status": "fail" if failed else "pass",
        "expected": expected,
        "actual": actual,
        "diffs": diffs,
        "failedFields": failed,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("measure", "compare"))
    parser.add_argument("--asset", required=True, type=Path)
    parser.add_argument("--size", type=float, default=None,
                        help="displayed size; defaults to viewBox size")
    parser.add_argument("--width", type=float, default=None)
    parser.add_argument("--height", type=float, default=None)
    parser.add_argument("--box", default=None,
                        help="expected x,y,width,height for compare")
    parser.add_argument("--tolerance", type=float, default=0.1)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    width = args.width if args.width is not None else args.size
    height = args.height if args.height is not None else args.size
    try:
        data = analyze_svg(args.asset, width, height)
        if args.action == "compare":
            if not args.box:
                raise ValueError("compare needs --box X,Y,W,H")
            result = compare_box(data,
                                 [float(v) for v in args.box.split(",")],
                                 args.tolerance)
            print(json.dumps(result, indent=2))
            return 0 if result["status"] == "pass" else 1
        print(json.dumps(data, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(main())
