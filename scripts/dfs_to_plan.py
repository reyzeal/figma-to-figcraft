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

    The sum stops at the first measured ancestor, whose box is absolute
    already. Walking past it adds a leg that the absolute box has counted,
    which is how a 32px Circle at offset (8,8) inside a header arrived at
    relY 931.5 and left the frame entirely.
    """
    total_x = total_y = 0.0
    seen: set[str] = set()
    cursor: dict[str, Any] | None = node
    while cursor is not None and cursor["id"] not in seen:
        seen.add(cursor["id"])
        position = cursor.get("position") or {}
        for key, axis in (("offsetX", "x"), ("offsetY", "y")):
            value = numeric(first(position, key))
            if value is None:
                value = numeric(first(position, "relX" if axis == "x" else "relY"))
            if axis == "x":
                total_x += value or 0.0
            else:
                total_y += value or 0.0
        # Stop at the first ancestor that has a measurement of its own: its
        # box is already absolute, so adding its offset on top of it counts
        # that leg twice. Checking the current node before stepping keeps a
        # measured node's own offset, which is the step this sum exists for.
        if "metadata-node-missing" not in (cursor.get("gaps") or []):
            return total_x, total_y
        cursor = by_id.get(cursor.get("parentId"))
    return total_x, total_y


def geometry_of(node: dict[str, Any],
                by_id: Optional[dict[str, dict[str, Any]]] = None,
                ) -> tuple[dict[str, float], list[str]]:
    """A node's box in the root frame's space, which is what the spec promises.

    Every node carries the same coordinate space, absolute to the root frame,
    so the build's subtraction of a parent box is a real conversion of one
    space into the other. Mixing spaces is what made a sidebar header land at
    x=-3671: the header's `relY` was its parent's absolute origin. `absX`/
    `absY` is the scan's measured answer and is preferred whenever it exists.
    """
    pos = node.get("position", {})
    x_value, y_value = first(pos, "relX", "x"), first(pos, "relY", "y")
    # A scan that walked the tree already knows the absolute device position.
    # It is the one value that cannot be wrong by omission: `relX` is summed
    # from whatever levels the scan managed to measure, so a context-only chain
    # (a Circle at offset (8,8) under a header at offset (0,923.5)) adds up legs
    # its absolute box already contains and leaves the frame entirely.
    abs_x, abs_y = numeric(first(pos, "absX")), numeric(first(pos, "absY"))
    if abs_x is not None and abs_y is not None:
        x_value, y_value = abs_x, abs_y
    elif by_id is not None and "metadata-node-missing" in (node.get("gaps") or []):
        # Only without an absolute box is the offset chain the best guess left.
        offset_x, offset_y = accumulated_offset(node, by_id)
        x_value, y_value = offset_x, offset_y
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
        # `absX` as scanned is the scan's own answer, kept for a reader that
        # wants to normalise without re-walking. It equals `x`/`y` here for
        # every node, which keeps the spec in one coordinate space.
        geometry["absX"], geometry["absY"] = geometry["x"], geometry["y"]
    return geometry, missing


def resolve_layout(nodes: list[dict[str, Any]],
                   layout_prefixes: list[str] | None = None) -> dict[str, list[str]]:
    """Decide, parent first, which boxes are laid out by FigCraft and which are placed.

    Figma and FigCraft have the same parent for every node, so a child that sits
    in an auto layout parent belongs to that flow and must be emitted without
    x/y. A node under a static parent has no flow to belong to and has to be
    placed, so it carries the offset from its own parent box.

    The walk is breadth first from the root and hands each child the decision
    already made for its parent. Reading a node on its own cannot answer this:
    a `flex` class on a node whose parent was built static describes a parent
    that does not exist, and that is how a child ends up at its root coordinate.
    """
    by_id = {node["id"]: node for node in nodes}
    parents = {node["id"]: node.get("parentId") for node in nodes}
    children: dict[str, list[str]] = {ref: [] for ref in by_id}
    roots: list[str] = []
    for ref in sorted(by_id, key=lambda item: (by_id[item].get("dfsIndex", 0), item)):
        parent = parents.get(ref)
        if parent in children:
            children[parent].append(ref)
        else:
            # A node whose parent is missing is a root: it still has to be
            # placed, and nothing above it can decide where.
            roots.append(ref)

    flow: set[str] = set()
    flexible: set[str] = set()
    absolute: set[str] = set()
    laid_out: dict[str, bool] = {}
    level = list(roots)
    while level:
        following: list[str] = []
        touched_origin = False
        for ref in level:
            node = by_id[ref]
            parent = parents.get(ref)
            mode, _ = layout_mode(node)
            if layout_prefixes is not None and not _allowed_ref(ref, layout_prefixes):
                # The build only keeps auto layout for allowlisted refs, so a
                # node that lost its layout is not a flow parent here either.
                mode = None
            # A child sits in its parent's flow only if the parent owns one.
            parent_flows = parent is not None and laid_out.get(parent, False)
            if parent_flows and not layout_position(node, mode):
                # The parent decides where this node goes, so it must not carry
                # a coordinate of its own. It keeps any layout it declares for
                # the children inside it.
                flow.add(ref)
            else:
                # Nothing lays this node out: either no flow sits above it, or
                # it takes itself out of that flow. It keeps the offset from its
                # own parent box, which is the only place it can be drawn.
                absolute.add(ref)
            laid_out[ref] = bool(mode)
            if mode:
                flexible.add(ref)
            following.extend(children.get(ref, []))
        level = following
    return {"flow": sorted(flow), "absolute": sorted(absolute),
            "flexible": sorted(flexible)}


def _allowed_ref(ref: str, prefixes: list[str]) -> bool:
    return any(ref == prefix or ref.startswith(prefix + ";")
               or ref.startswith(prefix + "/") for prefix in prefixes)


def layout_position(node: dict[str, Any], parent_mode: str | None) -> str | None:
    """How a child leaves its parent's auto layout, or None when it stays in it."""
    if parent_mode is None:
        return None
    if str(first_value(node.get("position") or {}, "positionType") or "").lower() == "absolute":
        return "absolute"
    return None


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


def layer_name(node: dict[str, Any]) -> str:
    """Name the FigCraft layer from what the node shows, not from its ref.

    Figma's own layer names are kept when they say something. Design context
    often names a text node after its tag (`p`, `div`) or not at all; a layer
    called `p` is found by nobody later, so text nodes are named by their
    content instead.
    """
    name = str(node.get("name") or "").strip()
    ref = node["id"]
    if node.get("primitive") == "text":
        content = text_label(node.get("text", {}).get("value", ""))
        if content and (not name or name_is_generic(node, name)):
            return content
    if not name or name in (ref, node.get("rawId")):
        kind = str(node.get("figmaType") or node.get("primitive") or "Layer").strip().lower()
        return f"{kind.capitalize()} {ref}"
    return name


GENERIC_TAGS = {
    "p", "span", "div", "a", "h1", "h2", "h3", "h4", "h5", "h6", "li",
    "label", "strong", "em", "b", "i", "small", "td", "th", "button",
}
NAME_LIMIT = 60


def name_is_generic(node: dict[str, Any], name: str) -> bool:
    lowered = name.lower()
    if lowered in GENERIC_TAGS and lowered == str(node.get("jsxTag") or "").lower():
        return True
    # React's generated layers read `Paragraph`, `Text` or `Frame 123`: a type
    # with a counter, not a description of what is on the screen.
    head = lowered.split(" ")[0]
    rest = lowered[len(head):].strip()
    return head in ("paragraph", "text", "span", "frame", "group", "container") and (
        not rest or rest.isdigit())


def text_label(value: Any) -> str:
    collapsed = " ".join(str(value or "").split())
    if len(collapsed) <= NAME_LIMIT:
        return collapsed
    cut = collapsed[:NAME_LIMIT].rsplit(" ", 1)[0] or collapsed[:NAME_LIMIT]
    return f"{cut}…"


def name_sync_report(build_nodes: list[dict[str, Any]]) -> dict[str, Any]:
    """Every layer whose FigCraft name differs from its Figma source name."""
    renamed = [{"figmaRef": node["figmaRef"], "type": node["type"],
                "sourceName": node.get("sourceName"), "name": node["name"]}
               for node in build_nodes if node.get("nameRenamed")]
    unnamed = [node["figmaRef"] for node in build_nodes if not node.get("sourceName")]
    return {"version": 1, "renamed": renamed, "renamedCount": len(renamed),
            "unnamedSourceCount": len(unnamed), "unnamedSource": unnamed}


def plan_path_for(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def scan_path_parent(scan: dict[str, Any]) -> str:
    return str(Path(scan.get("source", {}).get("scan", ".")).parent or ".")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scan", required=True)
    parser.add_argument("--out", help="default <scan parent>/figcraft-plan.json")
    parser.add_argument("--build-spec", help="default <scan parent>/build-spec.json")
    parser.add_argument("--asset-map", help="default assetMap recorded in the scan")
    parser.add_argument("--layout-filter",
                        help="JSON list of figmaRef prefixes allowed to keep auto layout")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any node is unresolved")
    args = parser.parse_args(argv)

    # The plan describes the tree as built, so the same allowlist the builder
    # receives decides which nodes own auto layout here too.
    layout_prefixes: list[str] | None = None
    if args.layout_filter:
        # A relative filter path sits next to the scan it belongs to, not in
        # whatever directory the shell happens to be in.
        filter_path = Path(args.layout_filter).expanduser()
        if not filter_path.is_absolute():
            filter_path = Path(args.scan).expanduser().resolve().parent / filter_path
        layout_prefixes = json.loads(filter_path.read_text(encoding="utf-8"))
        if not isinstance(layout_prefixes, list):
            raise SystemExit("dfs_to_plan: --layout-filter must contain a JSON list")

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
            "name": layer_name(node),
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

    # FigCraft has to know, for each node, whether its box comes from its parent
    # or from itself. The decision is made once, parent first, and written to
    # both the plan and the spec so the builder never has to re-derive it.
    layout = resolve_layout(nodes, layout_prefixes)
    flow_refs = set(layout["flow"])
    absolute_refs = set(layout["absolute"])
    for item in emitted:
        if item["dfsRef"] in flow_refs:
            item["placement"] = "flow"
        elif item["dfsRef"] in absolute_refs:
            item["placement"] = "absolute"
        else:
            item["placement"] = "fixed"

    # `absolute` and `sizingH` describe a box inside a parent flow, so a node
    # keeps them only when its own parent is the one laying children out. BOTH
    # modes own a layout: `flow` parents get one because a flow parent created
    # them with one, `flexible` parents get one because they are built static
    # and their own `layout` is what their children flow in. Reading `flexible`
    # alone strips every root's layout as soon as a whole port is placed, which
    # is the case with no layout refs at all.
    flow_parents = set(flow_refs) | set(layout["flexible"])
    for item in emitted:
        node = by_id[item["dfsRef"]]
        kind = item["kind"]
        parent_ref = node.get("parentId")
        parent_flows = parent_ref is not None and parent_ref in flow_parents
        # A root has no parent to point at: its own layout is what its children
        # flow in, so the keys that describe it are its own, not its parent's —
        # and an allowlist that strips every frame cannot take that away, or a
        # whole placed root is left pointing at a layout the build broke off.
        root_keeps = (parent_ref is None or layout_prefixes is None
                      or _allowed_ref(item["dfsRef"], layout_prefixes))
        if layout_prefixes is not None and not parent_flows and not root_keeps:
            # The build strips the parent's layout, so the keys that describe a
            # box inside a flow would point at a parent that no longer has one.
            # A parent that owns a layout in either mode keeps this node's keys,
            # whether that parent is itself placed or laid out.
            node = dict(node, layout={}, alignment=dict(
                (node.get("alignment") or {}),
                **{"mainAlign": {"value": None}, "crossAlign": {"value": None}}))
        properties = build_properties(node, by_id.get(parent_ref))
        placement = item["placement"]
        if placement == "flow":
            # The parent lays this node out; keeping the measured box would
            # fight its own flow and force an absolute override on every child.
            for key in ("x", "y", "width", "height"):
                item["geometry"].pop(key, None)
            properties.pop("absolute", None)
        elif placement == "absolute" and not parent_flows:
            # Placed by its own offset inside a parent that has no flow: the
            # offset alone already says where it sits, and the flag would ask
            # for an auto layout parent that is not there.
            properties.pop("absolute", None)
        if kind != "text" and not properties.get("layout"):
            # Hug and fill are answered by an auto layout. Without one the box
            # is whatever the measured geometry says, and passing the keyword
            # through asks FigCraft for a layout that will never exist.
            for key in ("sizingH", "sizingV", "mainAlign", "crossAlign"):
                properties.pop(key, None)
        source_name = str(node.get("name") or "").strip()
        label = layer_name(node)
        build_node = {
            "figmaRef": item["dfsRef"],
            "parentRef": item["parentRef"],
            "depth": item["depth"],
            "dfsIndex": item.get("dfsIndex", 0),
            "index": child_index.get(item["dfsRef"], 0),
            "type": DIRECT_FIGCRAFT_TYPES[kind],
            "name": label,
            "sourceName": source_name or None,
            "nameRenamed": bool(source_name) and label != source_name,
            "placement": placement,
            "visible": item["visible"],
            "geometry": item["geometry"],
            "properties": properties,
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
            "placement": {name: sum(1 for item in emitted if item["placement"] == name)
                          for name in ("flow", "absolute", "fixed")},
            "renamed": sum(1 for node in build_nodes if node.get("nameRenamed")),
            "containers": len(containers),
            "unresolved": len(unresolved),
        },
    }
    build_spec = {
        "version": 1,
        "target": {"rootId": root_ref, "nodeId": root_ref},
        "coordinateSpace": "root-relative",
        "layout": layout,
        "layoutPrefixes": layout_prefixes,
        "nodes": build_nodes,
        "warnings": [f"{item['dfsRef']}: unresolved {','.join(item['missing']) or 'payload'}" for item in unresolved],
    }
    out = Path(args.out).resolve() if args.out else scan_path.parent / "figcraft-plan.json"
    build_out = Path(args.build_spec).resolve() if args.build_spec else scan_path.parent / "build-spec.json"
    names_out = plan_path_for(out.parent / "name-sync.json")
    for path, value in ((out, plan), (build_out, build_spec),
                        (names_out, name_sync_report(build_nodes))):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"plan": str(out), "buildSpec": str(build_out),
                      "nameSync": str(names_out),
                      "assetRefsUpdated": asset_refs_updated, "summary": plan["summary"]}, indent=2))
    if args.strict and unresolved:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
