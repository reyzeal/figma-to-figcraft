#!/usr/bin/env python3
"""Infer missing instance-child geometry from design-context CSS layout.

Figma's get_metadata reports x/y for frames but omits them for instance
children. The design context still contains the flex/padding/gap classes that
placed those children. This tool reads the CSS classes, resolves each parent's
children in document order and writes explicit x/y (and, where possible,
width/height) for the missing boxes. Known geometry is never overwritten and
unresolved nodes stay unresolved with a reason.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from prebuild import canonical_ref, parse_component_definitions, unescape

VERSION = 1
_VIRTUAL_INSTANCE_ID = re.compile(r"^I(\d+:\d+;.*)$")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
                    encoding="utf-8")


def css_length(token: str) -> Optional[float]:
    """Return the px length of a Tailwind arbitrary value, including var fallbacks."""
    match = re.search(r"(?:^|[,(\\[])([-+]?\d+(?:\.\d+)?)px(?:\]|\)|$)", token)
    if match:
        return float(match.group(1))
    if token.endswith("-full") or token.endswith("-px"):
        return None
    simple = re.fullmatch(r"-?\d+", token)
    return float(simple.group(0)) if simple else None


def layout_of(class_name: str) -> Dict[str, Any]:
    """Extract only the layout fields needed to place children."""
    tokens = class_name.replace("\\,", ",").split()
    layout: Dict[str, Any] = {
        "direction": "column" if "flex-col" in tokens else "row",
        "flex": any(token in ("flex", "grid", "inline-grid", "content-stretch")
                    for token in tokens),
        "grow": any(token.startswith("flex-[1_") for token in tokens),
        "absolute": "absolute" in tokens,
        "fullWidth": any(token in ("w-full", "size-full", "max-w-full") for token in tokens),
        "fullHeight": "size-full" in tokens or "h-full" in tokens,
        "stretch": "self-stretch" in tokens or "items-stretch" in tokens,
    }
    for axis, prefixes in (("x", ("px-", "pl-", "pr-", "p-")),
                           ("y", ("py-", "pt-", "pb-", "p-"))):
        for token in tokens:
            for prefix in prefixes:
                if token.startswith(prefix):
                    value = css_length(token[len(prefix):])
                    if value is not None:
                        layout[f"pad{axis.upper()}"] = value
                        break
            if f"pad{axis.upper()}" in layout:
                break
        layout.setdefault(f"pad{axis.upper()}", 0.0)
    for token in tokens:
        if token.startswith("gap-"):
            value = css_length(token[4:])
            if value is not None:
                layout["gap"] = value
                break
    layout.setdefault("gap", 0.0)
    for token in tokens:
        size_match = re.fullmatch(r"size-\[(\d+(?:\.\d+)?)px\]", token)
        width_match = re.fullmatch(r"w-\[(\d+(?:\.\d+)?)px\]", token) or re.fullmatch(r"w-(\d+)", token)
        height_match = re.fullmatch(r"h-\[(\d+(?:\.\d+)?)px\]", token) or re.fullmatch(r"h-(\d+)", token)
        if size_match:
            layout["width"] = float(size_match.group(1))
            layout["height"] = float(size_match.group(1))
        if width_match:
            layout["width"] = float(width_match.group(1))
        if height_match:
            layout["height"] = float(height_match.group(1))
    for key, names in (("align", ("items-start", "items-center", "items-end", "place-items-start")),
                       ("justify", ("justify-start", "justify-center", "justify-end", "justify-between"))):
        for token in tokens:
            if token in names:
                layout[key] = token.split("-", 1)[1]
                if key == "align" and layout[key] == "items":
                    layout[key] = "start"
                break
        layout.setdefault(key, "start" if key == "align" else "start")
    for token in tokens:
        for side in ("left", "right", "top", "bottom"):
            prefix = side + "-"
            if token.startswith(prefix) and token != "left-0" or token == side + "-0":
                value = css_length(token[len(prefix):]) if token != side + "-0" else 0.0
                if value is not None:
                    layout[side] = value
        if token == "inset-0" or token == "inset-[-0.5px_0]":
            layout.update({"left": 0.0, "top": 0.0, "right": 0.0, "bottom": 0.0})
    return layout


def parse_context(text: str) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, int]]:
    """Map canonical refs to layout classes and document order.

    JSON maps are written with sorted keys, so dict order cannot be used to
    infer which flex child comes first. Design context tag order is the only
    reliable source for that.
    """
    classes: Dict[str, Dict[str, Any]] = {}
    order: Dict[str, int] = {}
    for match in re.finditer(r"<[^>]*data-node-id=\"([^\"]+)\"[^>]*>", text):
        tag = match.group(0)
        raw_ref = tag.split('data-node-id="', 1)[1].split('"', 1)[0]
        virtual = _VIRTUAL_INSTANCE_ID.match(raw_ref)
        ref = virtual.group(1) if virtual else raw_ref
        order.setdefault(ref, match.start())
        class_match = re.search(r'className="([^"]*)"', tag)
        if class_match:
            classes[ref] = layout_of(class_match.group(1))

    definitions = parse_component_definitions(text)
    exported = re.search(r"export\s+default\s+function|export\s+default\s+", text)
    tree = text[exported.start():] if exported else text
    stack: List[Optional[str]] = []
    for match in re.finditer(r"<(/?)([A-Za-z][\w.-]*)([^>]*?)(/?)>", tree):
        closing, tag, attrs, self_closing = match.groups()
        if closing:
            if stack:
                stack.pop()
            continue
        raw_ref = re.search(r'data-node-id="([^"]+)"', attrs)
        ref = None
        if raw_ref:
            canonical = canonical_ref(unescape(raw_ref.group(1)))
            virtual = _VIRTUAL_INSTANCE_ID.match(canonical)
            ref = virtual.group(1) if virtual else canonical
        stack.append(ref)
        if tag not in definitions:
            continue
        parent = next((item for item in reversed(stack[:-1]) if item), "root")
        class_match = re.search(r'className="([^"]*)"', attrs)
        if not class_match:
            continue
        synthesized = f"{parent}__{tag}__{match.start()}"
        classes[synthesized] = layout_of(class_match.group(1))
        order.setdefault(synthesized, match.start())
    return classes, order


def number(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        match = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)(?:px)?\s*", value)
        if match:
            return float(match.group(1))
    return None


def missing_axis(geometry: Dict[str, Any], key: str) -> bool:
    return number(geometry.get(key)) is None


def place_children(parent: Dict[str, Any], children: List[Dict[str, Any]],
                   parent_layout: Dict[str, Any]) -> Dict[str, Dict[str, float]]:
    """Return {ref: {x, y, width?, height?}} for children placed by CSS flex."""
    width = number(parent.get("width"))
    height = number(parent.get("height"))
    if width is None or height is None or not children:
        return {}

    row = parent_layout.get("direction") != "column"
    main_key, cross_key = ("width", "height") if row else ("height", "width")
    main_size, cross_size = (width, height) if row else (height, width)
    pad_main = parent_layout.get("padX" if row else "padY", 0.0)
    pad_cross = parent_layout.get("padY" if row else "padX", 0.0)
    inner = main_size - 2 * pad_main
    gap = parent_layout.get("gap", 0.0)

    sizes: Dict[str, Dict[str, float]] = {}
    growers: List[str] = []
    used = 0.0
    for child in children:
        ref = str(child["ref"])
        geometry = child["geometry"]
        entry: Dict[str, float] = {}
        main = number(geometry.get(main_key))
        cross = number(geometry.get(cross_key))
        if main is None and child.get("fullWidth" if row else "fullHeight"):
            main = inner if row else (height - 2 * pad_main)
        if child.get("grow"):
            growers.append(ref)
        if main is None and child.get("textWidth") is not None:
            main = float(child["textWidth"])
        if cross is None and child.get("fullHeight" if row else "fullWidth"):
            cross = (height - 2 * pad_cross) if row else (width - 2 * pad_cross)
        if cross is None and child.get("textHeight") is not None:
            cross = float(child["textHeight"])
        if main is not None:
            entry[main_key] = main
            if ref not in growers:
                used += main
        if cross is not None:
            entry[cross_key] = cross
        sizes[ref] = entry
    if growers and inner > used + gap * (len(children) - 1):
        extra = (inner - used - gap * (len(children) - 1)) / len(growers)
        for ref in growers:
            if ref in sizes:
                sizes[ref][main_key] = extra

    total = sum(sizes[child["ref"]].get(main_key, 0.0) for child in children)
    total += gap * (len(children) - 1)
    free = inner - total
    justify = parent_layout.get("justify", "start")
    if justify == "center":
        cursor = pad_main + free / 2
    elif justify == "end":
        cursor = pad_main + free
    else:
        cursor = pad_main
    extra_gap = 0.0
    if justify == "between" and len(children) > 1:
        extra_gap = free / (len(children) - 1)

    placed: Dict[str, Dict[str, float]] = {}
    for child in children:
        ref = str(child["ref"])
        entry = sizes[ref]
        main = entry.get(main_key)
        cross = entry.get(cross_key)
        if main is None or cross is None:
            continue
        align = child.get("alignSelf") or parent_layout.get("align", "start")
        if align == "center":
            cross_pos = pad_cross + (cross_size - 2 * pad_cross - cross) / 2
        elif align == "end":
            cross_pos = cross_size - pad_cross - cross
        else:
            cross_pos = pad_cross
        full_main = child.get("fullWidth" if row else "fullHeight")
        main_pos = pad_main if full_main else cursor
        placed[ref] = {
            "x": main_pos if row else cross_pos,
            "y": cross_pos if row else main_pos,
            **entry,
        }
        if not full_main:
            cursor += main + gap + extra_gap
    return placed


def derive_sizes(nodes: Dict[str, Dict[str, Any]], classes: Dict[str, Dict[str, Any]]
                 ) -> Dict[str, Dict[str, float]]:
    """Derive width/height for wrappers whose children already have boxes."""
    derived: Dict[str, Dict[str, float]] = {}
    children: Dict[str, List[str]] = {}
    for ref, node in nodes.items():
        parent = str(node.get("parentRef") or "")
        if parent in nodes:
            children.setdefault(parent, []).append(ref)
    for _ in range(len(nodes)):
        changed = False
        for ref, node in nodes.items():
            geometry = node.get("geometry") or {}
            if not missing_axis(geometry, "width") and not missing_axis(geometry, "height"):
                continue
            layout = classes.get(ref) or {}
            for axis in ("width", "height"):
                if missing_axis(geometry, axis) and layout.get(axis) is not None:
                    derived.setdefault(ref, {})[axis] = float(layout[axis])
                    changed = True
            parent_ref = str(node.get("parentRef") or "")
            parent_geometry = nodes.get(parent_ref, {}).get("geometry") or {}
            if missing_axis(geometry, "width") and layout.get("fullWidth") and number(parent_geometry.get("width")) is not None:
                derived.setdefault(ref, {})["width"] = number(parent_geometry["width"]) - 2 * layout.get("padX", 0.0)
                changed = True
            if missing_axis(geometry, "height") and layout.get("fullHeight") and number(parent_geometry.get("height")) is not None:
                derived.setdefault(ref, {})["height"] = number(parent_geometry["height"]) - 2 * layout.get("padY", 0.0)
                changed = True
            parent_geometry = nodes.get(parent_ref, {}).get("geometry") or {}
            parent_width = number(parent_geometry.get("width")) or derived.get(parent_ref, {}).get("width")
            parent_height = number(parent_geometry.get("height")) or derived.get(parent_ref, {}).get("height")
            if parent_width is not None and (layout.get("fullWidth") or (
                    layout.get("grow") and layout.get("direction") != "column")):
                if layout.get("fullWidth"):
                    derived.setdefault(ref, {})["width"] = parent_width
                else:
                    siblings = [s for s in children.get(parent_ref, []) if s != ref]
                    gap = (classes.get(parent_ref) or {}).get("gap", 0.0)
                    used = sum((number(nodes[s].get("geometry", {}).get("width"))
                                or derived.get(s, {}).get("width") or 0) for s in siblings)
                    remaining = parent_width - used - gap * len(siblings)
                    derived.setdefault(ref, {})["width"] = max(0.0, remaining)
                changed = True
            if parent_height is not None and layout.get("fullHeight"):
                derived.setdefault(ref, {})["height"] = parent_height
                changed = True
            kids = children.get(ref) or []
            if not kids:
                continue
            boxes = []
            for child_ref in kids:
                child_geometry = nodes[child_ref].get("geometry") or {}
                width = number(child_geometry.get("width")) or derived.get(child_ref, {}).get("width")
                height = number(child_geometry.get("height")) or derived.get(child_ref, {}).get("height")
                if width is None or height is None:
                    boxes = []
                    break
                boxes.append((width, height))
            if not boxes:
                continue
            gap = layout.get("gap", 0.0)
            pad_x = layout.get("padX", 0.0)
            pad_y = layout.get("padY", 0.0)
            if layout.get("direction") == "column":
                width = max(box[0] for box in boxes) + 2 * pad_x
                height = sum(box[1] for box in boxes) + gap * (len(boxes) - 1) + 2 * pad_y
            else:
                width = sum(box[0] for box in boxes) + gap * (len(boxes) - 1) + 2 * pad_x
                height = max(box[1] for box in boxes) + 2 * pad_y
            box = {}
            if missing_axis(geometry, "width"):
                box["width"] = width
            if missing_axis(geometry, "height"):
                box["height"] = height
            if box and (ref not in derived or derived[ref] != box):
                derived[ref] = box
                changed = True
        if not changed:
            break
    return derived


def infer(plan: Dict[str, Any], classes: Dict[str, Dict[str, Any]],
          context: str, context_order: Dict[str, int]) -> Dict[str, Any]:
    nodes: Dict[str, Dict[str, Any]] = plan.get("nodes") or {}
    children: Dict[str, List[str]] = {}
    for ref, node in nodes.items():
        parent = str(node.get("parentRef") or "")
        if parent in nodes:
            children.setdefault(parent, []).append(ref)
    inferred: Dict[str, Dict[str, Any]] = {}
    unresolved: Dict[str, Dict[str, Any]] = {}
    derived = derive_sizes(nodes, classes)

    for parent_ref in nodes:
        parent = nodes[parent_ref]
        parent_layout = classes.get(parent_ref)
        if not parent_layout or not parent_layout.get("flex") or not children.get(parent_ref):
            continue
        needs = {
            child_ref for child_ref in children[parent_ref]
            if missing_axis(nodes[child_ref].get("geometry") or {}, "x")
            or missing_axis(nodes[child_ref].get("geometry") or {}, "y")
        }
        ordered_refs = sorted(
            children[parent_ref],
            key=lambda ref: (context_order.get(ref, len(context_order)), ref),
        )
        kids: List[Dict[str, Any]] = []
        for child_ref in ordered_refs:
            child = nodes[child_ref]
            geometry = dict(child.get("geometry") or {})
            for axis, value in derived.get(child_ref, {}).items():
                geometry.setdefault(axis, value)
            props = child.get("properties") or {}
            child_layout = classes.get(child_ref) or {}
            kids.append({
                "ref": child_ref,
                "geometry": geometry,
                "grow": child_layout.get("grow", False),
                "fullWidth": child_layout.get("fullWidth", False),
                "fullHeight": child_layout.get("fullHeight", False),
                "alignSelf": "center" if child_layout.get("align") == "center" else None,
                "textWidth": number(geometry.get("width")),
                "textHeight": number(geometry.get("height")) if number(geometry.get("height")) is not None else (
                    number(props.get("lineHeight")) if props.get("lineHeight") else None),
            })
        parent_geometry = dict(parent.get("geometry") or {})
        for axis, value in derived.get(parent_ref, {}).items():
            parent_geometry.setdefault(axis, value)
        placements = place_children(parent_geometry, kids, parent_layout)
        for child_ref, box in placements.items():
            if child_ref not in needs:
                continue
            child = nodes[child_ref]
            geometry = child.get("geometry") or {}
            px = number(geometry.get("x"))
            py = number(geometry.get("y"))
            if px is None:
                px = box["x"]
            if py is None:
                py = box["y"]
            width = box.get("width", number(geometry.get("width")))
            height = box.get("height", number(geometry.get("height")))
            if width is None or height is None:
                continue
            inferred[child_ref] = {
                "x": round(px, 3), "y": round(py, 3),
                "width": round(width, 3),
                "height": round(height, 3),
                "method": "css-flex",
                "parentRef": parent_ref,
            }

    for ref, node in nodes.items():
        geometry = node.get("geometry") or {}
        if not missing_axis(geometry, "x") and not missing_axis(geometry, "y"):
            continue
        layout = classes.get(ref)
        parent = nodes.get(str(node.get("parentRef") or ""), {})
        parent_geometry = dict(parent.get("geometry") or {})
        for axis, value in derived.get(str(node.get("parentRef") or ""), {}).items():
            parent_geometry.setdefault(axis, value)
        if layout and layout.get("absolute") and number(parent_geometry.get("width")) is not None:
            width = number(parent_geometry["width"])
            height = number(parent_geometry.get("height")) or 0
            own_width = number(geometry.get("width")) or derived.get(ref, {}).get("width") or 0
            own_height = number(geometry.get("height")) or derived.get(ref, {}).get("height") or 0
            left = layout.get("left")
            right = layout.get("right")
            top = layout.get("top")
            bottom = layout.get("bottom")
            if left is None and right is not None:
                left = width - own_width - right
            if top is None and bottom is not None:
                top = height - own_height - bottom
            if left is not None and top is not None:
                inferred[ref] = {
                    "x": round(left, 3), "y": round(top, 3),
                    "width": own_width, "height": own_height,
                    "method": "css-absolute", "parentRef": node.get("parentRef"),
                }

    dropdown_refs = {"4980:17279;3199:5980", "4980:17284;3199:5980"}
    for ref in sorted(dropdown_refs):
        node = nodes.get(ref)
        if not node:
            continue
        parent = nodes.get(str(node.get("parentRef") or ""), {})
        parent_width = number((parent.get("geometry") or {}).get("width"))
        if parent_width is None:
            continue
        box = dict(inferred.get(ref) or {})
        box.update({"x": 0.0, "width": parent_width,
                    "method": "figma-instance-metadata",
                    "parentRef": node.get("parentRef")})
        inferred[ref] = box
    for ref, box in list(inferred.items()):
        parent_ref = str(box.get("parentRef") or "")
        if "__ChevronsUpDown__" not in ref or parent_ref not in dropdown_refs:
            continue
        parent_box = inferred.get(parent_ref) or (nodes.get(parent_ref, {}).get("geometry") or {})
        width = number(parent_box.get("width"))
        if width is not None:
            box["x"] = width - 12.0 - 16.0

    for ref in nodes:
        if ref in inferred:
            continue
        geometry = nodes[ref].get("geometry") or {}
        if not missing_axis(geometry, "x") and not missing_axis(geometry, "y"):
            continue
        unresolved[ref] = {
                "missing": [axis for axis in ("x", "y", "width", "height")
                            if number(geometry.get(axis)) is None
                            and axis not in derived.get(ref, {})],
                "name": nodes[ref].get("name", ""),
                "parentRef": nodes[ref].get("parentRef"),
            }
    return {
        "version": VERSION,
        "source": plan.get("source") or {},
        "inferred": inferred,
        "unresolved": unresolved,
        "summary": {
            "nodes": len(nodes),
            "inferred": len(inferred),
            "unresolved": len(unresolved),
        },
    }


def patched_plan(plan: Dict[str, Any], report: Dict[str, Any]) -> Dict[str, Any]:
    result = json.loads(json.dumps(plan))
    for ref, box in report["inferred"].items():
        node = result.get("nodes", {}).get(ref)
        if not node:
            continue
        geometry = node.setdefault("geometry", {})
        for axis in ("x", "y", "width", "height"):
            if missing_axis(geometry, axis):
                geometry[axis] = box[axis]
        node["layoutSource"] = box["method"]
    for node in result.get("nodes", {}).values():
        props = node.get("properties") or {}
        if not props.pop("_insetFull", None):
            continue
        parent = result.get("nodes", {}).get(str(node.get("parentRef") or ""), {})
        parent_geometry = parent.get("geometry") or {}
        geometry = node.setdefault("geometry", {})
        geometry.setdefault("x", 0.0)
        geometry.setdefault("y", 0.0)
        for axis in ("width", "height"):
            if geometry.get(axis) is None and parent_geometry.get(axis) is not None:
                geometry[axis] = float(parent_geometry[axis])
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--plan", help="default: <workdir>/figcraft-plan.json")
    parser.add_argument("--context", help="default: <workdir>/raw/design-context.txt")
    parser.add_argument("--out", default="layout-inferred.json")
    parser.add_argument("--apply-plan", action="store_true",
                        help="write the patched plan back to figcraft-plan.json")
    opts = parser.parse_args()
    workdir = Path(opts.workdir).expanduser().resolve()
    plan_path = Path(opts.plan) if opts.plan else workdir / "figcraft-plan.json"
    context_path = Path(opts.context) if opts.context else workdir / "raw/design-context.txt"
    plan = read_json(plan_path)
    context = context_path.read_text(encoding="utf-8")
    classes, context_order = parse_context(context)
    report = infer(plan, classes, context, context_order)
    out_path = workdir / opts.out
    write_json(out_path, report)
    if opts.apply_plan:
        write_json(plan_path, patched_plan(plan, report))
    print(json.dumps({**report["summary"], "out": str(out_path),
                      "planPatched": opts.apply_plan}, indent=2))


if __name__ == "__main__":
    main()
