#!/usr/bin/env python3
"""Turn dfs-scan.json into a direct-primitive plan and build spec.

The plan keeps the DFS payload model: every emitted node has a primitive with
a direct Figma-to-FigCraft counterpart, or "vector" for native vectors and
raster assets. Unsupported source types stay in the scan as hierarchy anchors.

The build spec uses the exact FigCraft node.create type for every allowed
primitive, so build_direct.py can create layers without collapsing frames
into generic shapes.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Optional

NUMERIC_FIELDS = ("x", "y", "width", "height")

try:
    from primitives import ALLOWED_PRIMITIVES, DIRECT_FIGCRAFT_TYPES
except ImportError:  # package import
    from .primitives import ALLOWED_PRIMITIVES, DIRECT_FIGCRAFT_TYPES


def first(group: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        entry = group.get(key)
        if isinstance(entry, dict) and "value" in entry:
            return entry["value"]
    return None


def numeric(value: Any) -> float | int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    try:
        text = str(value).strip()
        return float(text) if "." in text else int(text)
    except (TypeError, ValueError):
        return None


def accumulated_offset(node: dict[str, Any],
                       by_id: dict[str, dict[str, Any]]) -> tuple[float, float]:
    """How far a node sits from a measured ancestor, offsets of the chain summed.

    `relX` is measured from the node's own parent, and a parent that has no
    Figma geometry of its own still has neighbours. Reading `relX` alone puts
    a logo at (8,0) when its box starts at (16,12), and an avatar at (0,976)
    instead of (8,988): each context-only level loses exactly its own shift.
    """
    total_x = total_y = 0.0
    seen: set[str] = set()
    cursor: dict[str, Any] | None = node
    while cursor is not None and cursor["id"] not in seen:
        seen.add(cursor["id"])
        if "metadata-node-missing" not in (cursor.get("gaps") or []):
            return total_x, total_y
        position = cursor.get("position") or {}
        for key, axis in (("offsetX", "x"), ("offsetY", "y")):
            value = numeric(first(position, key))
            if value is None:
                value = numeric(first(position, "relX" if axis == "x" else "relY"))
            if axis == "x":
                total_x += value or 0.0
            else:
                total_y += value or 0.0
        cursor = by_id.get(cursor.get("parentId"))
    return total_x, total_y


def geometry_of(node: dict[str, Any],
                by_id: Optional[dict[str, dict[str, Any]]] = None,
                ) -> tuple[dict[str, float], list[str]]:
    pos = node.get("position", {})
    x_value, y_value = first(pos, "relX", "x"), first(pos, "relY", "y")
    if by_id is not None and "metadata-node-missing" in (node.get("gaps") or []):
        # A context-only node is positioned by its class chain, so the plan
        # needs the sum, not the last step of it.
        x_value, y_value = accumulated_offset(node, by_id)
    # A scan that walked the tree already knows the absolute device position.
    # It is the one value that cannot be wrong by omission: `relX` skipping a
    # level is the bug this replaces, and `accumulated_offset` starts at zero
    # when the node itself has no measured ancestor left to add up.
    abs_x, abs_y = numeric(first(pos, "absX")), numeric(first(pos, "absY"))
    if abs_x is not None and abs_y is not None:
        x_value, y_value = abs_x, abs_y
    raw = {
        "x": x_value,
        "y": y_value,
        "width": first(pos, "width", "size"),
        "height": first(pos, "height", "size"),
    }
    geometry: dict[str, float] = {}
    missing: list[str] = []
    for key in NUMERIC_FIELDS:
        value = numeric(raw[key])
        if value is None:
            missing.append(key)
        else:
            geometry[key] = value
    # Keep the device position beside the one the build will use. `x`/`y` have
    # to match the coordinate space the build spec declares; `absX`/`absY` are
    # the scan's own answer and let a reader normalise without re-walking.
    if abs_x is not None and abs_y is not None:
        geometry["absX"] = abs_x
        geometry["absY"] = abs_y
    return geometry, missing


def values(group: dict[str, Any], key: str) -> list[Any]:
    entry = group.get(key)
    if isinstance(entry, dict):
        return [entry.get("value")]
    if isinstance(entry, list):
        return [item.get("value") if isinstance(item, dict) else item for item in entry]
    return []


def first_value(group: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        found = values(group, key)
        if found:
            return found[0]
    return None


COLOR_ALIASES = {"white": "#FFFFFF", "black": "#000000", "transparent": "#00000000"}


def color_value(value: Any) -> Any:
    text = str(value).strip()
    return COLOR_ALIASES.get(text.lower(), value)


def radius_value(value: Any) -> Any:
    if isinstance(value, dict):
        if "all" in value:
            return value["all"]
        return [value.get(key, 0) for key in ("tl", "tr", "br", "bl")]
    return value


MAIN_ALIGN = {
    "start": "min",
    "flex-start": "min",
    "center": "center",
    "end": "max",
    "flex-end": "max",
    "space-between": "spaceBetween",
    "space-around": "spaceAround",
    "space-evenly": "spaceEvenly",
}

CROSS_ALIGN = {
    "start": "min",
    "flex-start": "min",
    "center": "center",
    "end": "max",
    "flex-end": "max",
    "baseline": "baseline",
}


def padding_list(padding: dict[str, Any]) -> list[float | int] | None:
    all_value = numeric(first_value(padding, "all"))
    sides = [numeric(first_value(padding, key)) for key in ("top", "right", "bottom", "left")]
    if all_value is None and all(value is None for value in sides):
        return None
    return [value if value is not None else (all_value or 0) for value in sides]


def layout_mode(node: dict[str, Any]) -> tuple[str | None, bool]:
    layout = node.get("layout", {})
    display = str(first_value(layout, "display") or "").lower()
    if display in ("flex", "inline-flex"):
        direction = str(first_value(layout, "direction") or "").lower()
        vertical = direction in ("col", "column", "vertical")
        return ("vertical" if vertical else "horizontal"), vertical
    if display == "grid":
        return "grid", False
    return None, False


SIZING_VALUES = {"fixed", "hug", "fill"}
SIZING_ALIASES = {"auto": "hug", "stretch": "fill", "none": "fixed"}
TEXT_AUTORESIZE_ALIASES = {
    "autowidthandheight": "widthAndHeight",
    "autoheight": "height",
    "auto": "widthAndHeight",
}


def sizing_value(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    text = str(value or "").strip().lower()
    text = SIZING_ALIASES.get(text, text)
    return text if text in SIZING_VALUES else None


def source_value_of(group: dict[str, Any], key: str) -> Any:
    item = group.get(key)
    return item.get("source") if isinstance(item, dict) else None


def resizing_properties(node: dict[str, Any], parent: dict[str, Any] | None) -> dict[str, Any]:
    """Carry Figma resizing into FigCraft sizingH/sizingV and text autoresize."""
    layout = node.get("layout", {})
    position = node.get("position", {})
    props: dict[str, Any] = {}
    is_text = node.get("primitive") == "text"
    parent_mode, parent_vertical = layout_mode(parent) if parent else (None, False)
    main = "sizingV" if parent_vertical else "sizingH"

    if parent_mode is not None:
        flex = str(first_value(layout, "flex") or "").lower()
        if flex.replace(".", "", 1).startswith("1"):
            props[main] = "fill"
        elif first_value(layout, "grow") is True:
            props[main] = "fill"
        elif first_value(layout, "grow-0") is True:
            props[main] = "hug"
    if first_value(layout, "shrink-0") is True:
        if is_text:
            props["sizingH"] = "hug"
            props["sizingV"] = "hug"
        else:
            props[main] = "hug"

    for key, position_key in (("sizingH", "width"), ("sizingV", "height")):
        if source_value_of(position, position_key) == "context":
            raw = first_value(position, position_key)
            if str(raw or "").lower() in ("full", "100%"):
                props[key] = "fill"
            elif sizing_value(raw):
                props[key] = sizing_value(raw)
            elif numeric(raw) is not None:
                props[key] = "fixed"
        explicit = sizing_value(first_value(layout, key))
        if explicit:
            props[key] = explicit

    if is_text:
        if first_value(layout, "truncate") is True:
            props["textAutoResize"] = "truncate"
        elif props.get("sizingH") == "hug":
            # Hugging is about the parent's auto layout, not about the text box:
            # Figma already measured this box at the run's own advance width, and
            # letting FigCraft shrink it re-wraps copy that fits on one line.
            props["textAutoResize"] = "none"
        elif props.get("sizingV") == "hug" and props.get("sizingH") == "fixed":
            props["textAutoResize"] = "height"
        elif str(first_value(layout, "whiteSpace") or "").lower() == "nowrap":
            props.setdefault("sizingH", "hug")
            if props.get("sizingH") == "hug":
                props.setdefault("textAutoResize", "widthAndHeight")
        if "textAutoResize" not in props and ("sizingH" in props or "sizingV" in props):
            props["textAutoResize"] = "none"
    return props


def auto_layout_properties(node: dict[str, Any], parent: dict[str, Any] | None) -> dict[str, Any]:
    """Translate Figma flex/grid data into FigCraft node.set properties."""
    props: dict[str, Any] = resizing_properties(node, parent)
    mode, vertical = layout_mode(node)
    if mode:
        layout = node.get("layout", {})
        alignment = node.get("alignment", {})
        props["layout"] = mode
        main_gap = numeric(first_value(layout, "gapY" if vertical else "gapX"))
        if main_gap is None:
            main_gap = numeric(first_value(layout, "gap"))
        cross_gap = numeric(first_value(layout, "gapX" if vertical else "gapY"))
        if main_gap is not None:
            props["gap"] = main_gap
        if cross_gap is not None:
            props["crossGap"] = cross_gap
        padding = padding_list(layout.get("padding", {}))
        if padding is not None:
            props["padding"] = padding
        wrap = first_value(layout, "wrap")
        if wrap is not None:
            props["wrap"] = str(wrap).lower() not in ("nowrap", "none", "false")
        main = str(first_value(alignment, "justifyContent") or "").lower()
        if main in MAIN_ALIGN:
            props["mainAlign"] = MAIN_ALIGN[main]
        cross = str(first_value(alignment, "alignItems") or "").lower()
        if cross in CROSS_ALIGN:
            props["crossAlign"] = CROSS_ALIGN[cross]

    if parent is None:
        return props
    position = node.get("position", {})
    if str(first_value(position, "positionType") or "").lower() == "absolute":
        props["absolute"] = True
    return props


def payload_for(node: dict[str, Any]) -> dict[str, Any]:
    fill = node.get("fill", {})
    appearance = node.get("appearance", {})
    return {
        "text": dict(node.get("text", {})),
        "vector": dict(node.get("vector", {})),
        "assets": node.get("assets", []),
        "fill": {
            "background": values(fill, "background"),
            "gradient": values(fill, "gradient"),
            "stroke": values(fill, "stroke"),
            "color": first_value(fill, "color"),
        },
        "appearance": {
            "opacity": first_value(appearance, "opacity"),
            "radius": first_value(appearance, "radius"),
            "borderWidth": first_value(appearance, "borderWidth"),
            "fontFamily": first_value(appearance, "fontFamily"),
            "fontStyle": first_value(appearance, "fontStyle"),
            "fontWeight": first_value(appearance, "fontWeight"),
        },
        "alignment": dict(node.get("alignment", {})),
        "rotation": dict(node.get("rotation", {})),
        "layout": dict(node.get("layout", {})),
        "effects": dict(node.get("effects", {})),
    }


def build_properties(node: dict[str, Any], parent: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = payload_for(node)
    fill = payload["fill"]
    appearance = payload["appearance"]
    properties: dict[str, Any] = {}
    rotation = first_value(payload["rotation"], "degrees")
    if rotation is not None:
        properties["rotation"] = rotation
    blend = first_value(appearance, "blendMode")
    if blend is not None:
        properties["blend"] = blend

    if node["primitive"] == "text":
        properties.update({
            "characters": payload["text"].get("value", ""),
            "fontFamily": appearance.get("fontFamily") or payload["text"].get("fontFamily") or "Inter",
            "fontStyle": appearance.get("fontStyle") or payload["text"].get("fontStyle") or "Regular",
            "fontSize": payload["text"].get("fontSize") or 14,
            "lineHeight": payload["text"].get("lineHeight"),
            "letterSpacing": payload["text"].get("letterSpacing") or 0,
            "fills": [{"type": "solid", "color": color_value(payload["text"].get("color") or fill["color"])}] if (payload["text"].get("color") or fill["color"]) else [],
            "textAlign": (payload["text"].get("align")
                           or first_value(payload["alignment"], "textAlign")
                           or "left"),
        })
        vertical_align = (payload["text"].get("alignV")
                          or first_value(payload["alignment"], "textAlignVertical"))
        if vertical_align:
            properties["textAlignVertical"] = vertical_align
        properties.update(auto_layout_properties(node, parent))
        return properties

    fills: list[dict[str, Any]] = []
    for item in fill["background"]:
        if str(item).startswith(("linear", "radial")):
            fills.append({"type": "gradient", "stops": str(item)})
        else:
            fills.append({"type": "solid", "color": color_value(item)})
    for item in fill["gradient"]:
        fills.append({"type": "gradient", "stops": item})
    strokes = [{"type": "solid", "color": color_value(item)} for item in fill["stroke"]]
    if fills:
        properties["fills"] = fills
    if strokes:
        properties["strokes"] = strokes
        properties["strokeWeight"] = appearance.get("borderWidth") or 1
    if appearance.get("radius") is not None:
        properties["cornerRadius"] = radius_value(appearance["radius"])
    if appearance.get("opacity") is not None:
        properties["opacity"] = appearance["opacity"]

    properties.update(auto_layout_properties(node, parent))
    return properties


def annotate_asset_map(scan: dict[str, Any], emitted: list[dict[str, Any]],
                       override: str | None) -> list[str]:
    """Attach Figma node refs so the sibling asset_placer can find placeholders."""
    source = scan.get("source", {})
    configured = override or source.get("assetMap")
    if not configured:
        return []
    path = Path(configured)
    if not path.is_absolute():
        path = Path(source.get("workdir", scan_path_parent(scan))) / path
    path = path.resolve()
    if not path.is_file():
        return []
    records = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(records, dict):
        return []
    nested = records.get("assets")
    targets = nested if isinstance(nested, dict) else records
    refs_by_var: dict[str, list[str]] = {}
    index_by_ref: dict[str, int] = {}
    counters: dict[str, int] = {}
    for item in emitted:
        node_id = item["dfsRef"]
        parent = str(item.get("parentRef") or "")
        index_by_ref[node_id] = counters.get(parent, 0)
        counters[parent] = counters.get(parent, 0) + 1
        for asset in item.get("payload", {}).get("assets", []):
            var = asset.get("var")
            if not isinstance(var, str) or not var:
                continue
            refs = refs_by_var.setdefault(var, [])
            if node_id not in refs:
                refs.append(node_id)
    changed: list[str] = []
    for var, refs in refs_by_var.items():
        record = targets.get(var)
        if not isinstance(record, dict):
            continue
        indices = [index_by_ref.get(ref) for ref in refs]
        if (record.get("nodeRefs") != refs or record.get("nodeRef") != refs[0]
                or record.get("nodeIndices") != indices):
            record["nodeRef"] = refs[0]
            record["nodeRefs"] = refs
            record["nodeIndices"] = indices
            changed.append(var)
    if changed:
        path.write_text(json.dumps(records, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return changed


def scan_path_parent(scan: dict[str, Any]) -> str:
    return str(Path(scan.get("source", {}).get("scan", ".")).parent or ".")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scan", required=True)
    parser.add_argument("--out", help="default <scan parent>/figcraft-plan.json")
    parser.add_argument("--build-spec", help="default <scan parent>/build-spec.json")
    parser.add_argument("--asset-map", help="default assetMap recorded in the scan")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any node is unresolved")
    args = parser.parse_args(argv)

    scan_path = Path(args.scan).resolve()
    scan = json.loads(scan_path.read_text(encoding="utf-8"))
    nodes = scan.get("nodes", [])
    by_id = {node["id"]: node for node in nodes}

    emitted: list[dict[str, Any]] = []
    emitted_refs: set[str] = set()
    containers: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []

    for node in nodes:
        geometry, missing = geometry_of(node, by_id)
        primitive = node["primitive"]
        is_text = primitive == "text"
        if primitive not in ALLOWED_PRIMITIVES or "merged-into-parent" in node.get("gaps", []):
            containers.append({
                "dfsRef": node["id"],
                "parentRef": node.get("parentId"),
                "depth": node["depth"],
                "name": node.get("name"),
                "figmaType": node.get("figmaType"),
                "primitive": node["primitive"],
                "hidden": node.get("hidden", False),
                "childIds": node.get("childIds", []),
            })
            continue
        if missing or (is_text and not node.get("text", {}).get("value", "").strip()):
            unresolved.append({
                "dfsRef": node["id"],
                "parentRef": node.get("parentId"),
                "kind": node["primitive"],
                "missing": missing,
                "gaps": node.get("gaps", []),
            })
            continue
        emitted.append({
            "id": f"{primitive}:{node['id']}",
            "dfsRef": node["id"],
            "parentRef": node.get("parentId"),
            "depth": node["depth"],
            "dfsIndex": node.get("dfsIndex", 0),
            "kind": primitive,
            "name": node.get("name") or node["id"],
            "geometry": geometry,
            "visible": not node.get("hidden", False),
            "payload": payload_for(node),
            "gaps": node.get("gaps", []),
        })
        emitted_refs.add(node["id"])

    def nearest_emitted(parent_id: str | None) -> str | None:
        seen: set[str] = set()
        cursor = parent_id
        while cursor and cursor not in seen:
            seen.add(cursor)
            if cursor in emitted_refs:
                return cursor
            parent = by_id.get(cursor)
            cursor = parent.get("parentId") if parent else None
        return None

    for item in emitted + containers:
        item["parentRef"] = nearest_emitted(item.get("parentRef"))
    for item in unresolved:
        item["parentRef"] = nearest_emitted(item.get("parentRef"))

    build_nodes: list[dict[str, Any]] = []
    children_by_parent: dict[str | None, list[dict[str, Any]]] = {}
    for item in emitted:
        children_by_parent.setdefault(item.get("parentRef"), []).append(item)
    for children in children_by_parent.values():
        children.sort(key=lambda child: (child.get("dfsIndex", 0), child["dfsRef"]))
    child_index = {child["dfsRef"]: index
                   for children in children_by_parent.values()
                   for index, child in enumerate(children)}
    for item in emitted:
        node = by_id[item["dfsRef"]]
        kind = item["kind"]
        build_node = {
            "figmaRef": item["dfsRef"],
            "parentRef": item["parentRef"],
            "depth": item["depth"],
            "dfsIndex": item.get("dfsIndex", 0),
            "index": child_index.get(item["dfsRef"], 0),
            "type": DIRECT_FIGCRAFT_TYPES[kind],
            "name": item["name"],
            "visible": item["visible"],
            "geometry": item["geometry"],
            "properties": build_properties(node, by_id.get(node.get("parentId"))),
            "assets": [asset.get("var") for asset in node.get("assets", []) if asset.get("var")],
        }
        if kind == "vector" and node.get("vector", {}).get("path"):
            build_node["path"] = node["vector"]["path"]
        if kind == "text":
            build_node["text"] = build_node["properties"].get("characters", "")
        build_nodes.append(build_node)

    asset_refs_updated = annotate_asset_map(scan, emitted, args.asset_map)

    root_ref = scan.get("traversal", {}).get("root")
    root = scan["traversal"]
    plan = {
        "version": 1,
        "source": {"scan": str(scan_path), "rootId": root_ref},
        "traversal": root,
        "payloadModel": list(ALLOWED_PRIMITIVES),
        "containers": containers,
        "nodes": emitted,
        "unresolved": unresolved,
        "summary": {
            "emitted": len(emitted),
            "byPrimitive": {name: sum(1 for item in emitted if item["kind"] == name)
                            for name in ALLOWED_PRIMITIVES},
            "containers": len(containers),
            "unresolved": len(unresolved),
        },
    }
    build_spec = {
        "version": 1,
        "target": {"rootId": root_ref, "nodeId": root_ref},
        "coordinateSpace": "root-relative",
        "nodes": build_nodes,
        "warnings": [f"{item['dfsRef']}: unresolved {','.join(item['missing']) or 'payload'}" for item in unresolved],
    }

    out = Path(args.out).resolve() if args.out else scan_path.parent / "figcraft-plan.json"
    build_out = Path(args.build_spec).resolve() if args.build_spec else scan_path.parent / "build-spec.json"
    for path, value in ((out, plan), (build_out, build_spec)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"plan": str(out), "buildSpec": str(build_out),
                      "assetRefsUpdated": asset_refs_updated, "summary": plan["summary"]}, indent=2))
    if args.strict and unresolved:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
