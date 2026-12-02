#!/usr/bin/env python3
"""Depth-first scan of a Figma frame into direct FigCraft primitives.

Inputs are the sibling port skill's Figma acquisition outputs:
  <workdir>/raw/metadata.txt
  <workdir>/raw/design-context.txt

Output is a deterministic JSON audit with one node per Figma/JSX layer.
Every node has position, alignment, rotation, layout, appearance, fill and
effects. A primitive is only ever a direct Figma-to-FigCraft counterpart or
"vector", which covers native vectors and raster assets.
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

VIRTUAL_ID = re.compile(r"^I(\d+:\d+;.*)$")
TAG_RE = re.compile(
    r"<(/?)([A-Za-z][A-Za-z0-9_.:-]*)((?:\"[^\"]*\"|'[^']*'|\{[^{}]*\}|[^>\"'])*?)(/?)>"
)
ATTR_RE = re.compile(
    r"([A-Za-z_:][A-Za-z0-9_:.-]*)(?:\s*=\s*(?:\"([^\"]*)\"|\{([^{}]*)\}))?"
)
ASSET_CONST_RE = re.compile(r"const\s+([A-Za-z_$][\w$]*)\s*=\s*[\"'](https://[^\"']+)[\"']")
FUNC_RE = re.compile(r"(?:export\s+default\s+)?function\s+([A-Za-z_$][\w$]*)")
IMPORT_RE = re.compile(r"import\s+(.+?)\s+from\s+[\"'][^\"']+[\"']", re.S)

try:
    from primitives import (ALLOWED_PRIMITIVES, DIRECT_FIGMA_PRIMITIVES,
                            FRAME_TAGS, RASTER_TAGS, TEXT_TAGS, VECTOR_TAGS)
except ImportError:  # package import
    from .primitives import (ALLOWED_PRIMITIVES, DIRECT_FIGMA_PRIMITIVES,
                             FRAME_TAGS, RASTER_TAGS, TEXT_TAGS, VECTOR_TAGS)

CONTAINER_TAGS = {
    "div", "section", "main", "header", "footer", "nav", "article", "aside",
    "form", "label", "ul", "ol", "li", "span", "button", "a", "Fragment",
}
TEXT_TAGS = {"p", "span", "h1", "h2", "h3", "h4", "h5", "h6", "label", "a", "button"}
SELF_CLOSING_HINTS = {"img", "br", "hr", "input", "source", "use", "path", "circle",
                      "rect", "line", "polyline", "polygon", "ellipse", "stop"}


def unescape(value: str) -> str:
    return html.unescape(value)


JSX_COMMENT_RE = re.compile(r"\{/\*.*?\*/\}", re.S)
JS_EXPRESSION_RE = re.compile(r"^\s*\{(.*)\}\s*$", re.S)
JS_TEMPLATE_RE = re.compile(r"^\s*`([\s\S]*)`\s*$")
JS_QUOTED_RE = re.compile(r"^\s*(['\"])([\s\S]*)\1\s*$")
JS_ESCAPE_RE = re.compile(r"\\(u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|.)", re.S)
JS_ESCAPES = {
    "n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f",
    "v": "\v", "0": "\0", "\\": "\\", "'": "'", '"': '"',
    "`": "`",
}


def decode_js_escapes(value: str) -> str:
    def replace(match: re.Match[str]) -> str:
        token = match.group(1)
        if token.startswith("u") or token.startswith("x"):
            try:
                return chr(int(token[1:], 16))
            except ValueError:
                return token
        return JS_ESCAPES.get(token, token)

    return JS_ESCAPE_RE.sub(replace, value)


def normalize_jsx_text(raw: str) -> str:
    """Visible text of a JSX child, without expression or entity syntax."""
    value = JSX_COMMENT_RE.sub("", unescape(raw))
    expression = JS_EXPRESSION_RE.fullmatch(value)
    if expression:
        inner = re.sub(r"/\*.*?\*/", "", expression.group(1), flags=re.S)
        if "${" in inner:
            return ""
        template = JS_TEMPLATE_RE.fullmatch(inner)
        if template:
            value = decode_js_escapes(template.group(1))
        else:
            quoted = JS_QUOTED_RE.fullmatch(inner)
            if quoted:
                value = decode_js_escapes(quoted.group(2))
            else:
                return ""
    return re.sub(r"[ \t\r\n\f\v]+", " ", value).strip()


def canonical_ref(value: object) -> str:
    text = str(value or "")
    match = VIRTUAL_ID.match(text)
    return match.group(1) if match else text


def clean_number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def first_number(value: str) -> float | None:
    match = re.search(r"-?\d+(?:\.\d+)?", value)
    return float(match.group(0)) if match else None


def split_classes(class_name: str) -> list[str]:
    """Split Tailwind classes without breaking arbitrary values with spaces."""
    result: list[str] = []
    start = 0
    depth = 0
    quote = ""
    for index, char in enumerate(class_name):
        if quote:
            if char == quote and class_name[index - 1] != "\\":
                quote = ""
            continue
        if char in ('"', "'"):
            quote = char
        elif char in "[(":
            depth += 1
        elif char in "])":
            depth = max(0, depth - 1)
        elif char.isspace() and depth == 0:
            if index > start:
                result.append(class_name[start:index])
            start = index + 1
    if start < len(class_name):
        result.append(class_name[start:])
    return result


def unwrap(token: str) -> str:
    value = token
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    value = value.replace("\\\\", "\\").replace("\\/", "/").replace("_", " ")
    was_var = value.startswith("var(")
    value = re.sub(r"^var\([^,]+,", "", value)
    if was_var and value.endswith(")"):
        value = value[:-1]
    return value.strip("'\"")


def source_value(value: Any, source: str, raw: str) -> dict[str, Any]:
    return {"value": value, "source": source, "raw": raw}


def set_value(group: dict[str, Any], key: str, value: Any, source: str, raw: str) -> None:
    if key not in group:
        group[key] = source_value(value, source, raw)


def append_value(group: dict[str, Any], key: str, value: Any, source: str, raw: str) -> None:
    group.setdefault(key, []).append(source_value(value, source, raw))


def blank_groups() -> dict[str, Any]:
    return {
        "position": {},
        "alignment": {},
        "rotation": {},
        "layout": {},
        "appearance": {},
        "fill": {},
        "effects": {},
    }


# ---------------------------------------------------------------------------
# metadata XML
# ---------------------------------------------------------------------------

def selection_xml(text: str) -> str:
    marker = "Currently selected nodes:"
    index = text.find(marker)
    payload = text[index + len(marker):] if index >= 0 else text
    start = payload.find("<")
    if start < 0:
        raise SystemExit("no XML found in Figma metadata")
    payload = payload[start:]
    stop = re.search(r"\bIMPORTANT:", payload)
    if stop:
        payload = payload[:stop.start()]
    return payload.strip()


def parse_metadata(text: str, node_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    xml = selection_xml(text)
    try:
        tree = ET.fromstring(xml)
    except ET.ParseError as error:
        first = next((line for line in xml.splitlines() if "<" in line), "")
        raise SystemExit(f"cannot parse Figma metadata: {error}. First XML line: {first[:200]}") from error
    root = next((element for element in tree.iter() if element.get("id") == node_id), None)
    if root is None:
        available = [element.get("id") for element in tree.iter() if element.get("id")][:20]
        raise SystemExit(f"node {node_id} not found in metadata; first ids: {available}")
    root_x = clean_number(root.get("x")) or 0.0
    root_y = clean_number(root.get("y")) or 0.0
    nodes: list[dict[str, Any]] = []
    placed: dict[str, dict[str, float]] = {}

    def walk(element: ET.Element, parent_id: str | None, depth: int, sibling_index: int) -> None:
        raw_id = element.get("id") or f"meta:{parent_id or 'root'}:{sibling_index}"
        node_id_here = canonical_ref(raw_id)
        x = clean_number(element.get("x"))
        y = clean_number(element.get("y"))
        width = clean_number(element.get("width"))
        height = clean_number(element.get("height"))
        hidden = element.get("hidden", "").lower() == "true"
        parent_place = placed.get(parent_id) if parent_id else None
        if x is not None and y is not None:
            if parent_place is None:
                rel_x, rel_y = 0.0, 0.0
                abs_x, abs_y = root_x, root_y
                offset_x, offset_y = 0.0, 0.0
            else:
                offset_x, offset_y = x, y
                rel_x = parent_place["relX"] + x
                rel_y = parent_place["relY"] + y
                abs_x = parent_place["absX"] + x
                abs_y = parent_place["absY"] + y
            placed[node_id_here] = {
                "relX": rel_x, "relY": rel_y,
                "absX": abs_x, "absY": abs_y,
            }
        else:
            rel_x = rel_y = abs_x = abs_y = offset_x = offset_y = None
        positions: dict[str, Any] = {}
        for key, value in (
            ("x", x), ("y", y), ("width", width), ("height", height),
            ("relX", rel_x), ("relY", rel_y),
            ("absX", abs_x), ("absY", abs_y),
            ("offsetX", offset_x), ("offsetY", offset_y),
            ("siblingIndex", sibling_index),
        ):
            if value is not None:
                positions[key] = source_value(value, "metadata", element.get(key, str(value)))
        node = {
            "id": node_id_here,
            "rawId": raw_id,
            "parentId": parent_id,
            "childIds": [],
            "name": unescape(element.get("name", "")),
            "figmaType": element.tag,
            "meta": {key: clean_number(value) for key, value in element.attrib.items()
                     if key in {"x", "y", "width", "height"}},
            "metaAttrs": {key: unescape(value) for key, value in element.attrib.items()},
            "hidden": hidden,
            "depth": depth,
            "siblingIndex": sibling_index,
            "metaOrder": len(nodes),
            "position": positions,
            "metaElement": element,
        }
        nodes.append(node)
        if parent_id:
            for item in nodes:
                if item["id"] == parent_id:
                    item["childIds"].append(node_id_here)
                    break
        for index, child in enumerate(element):
            walk(child, node_id_here, depth + 1, index)

    walk(root, None, 0, 0)
    root_node = nodes[0]
    root_node["parentId"] = None
    return root_node, nodes


# ---------------------------------------------------------------------------
# design context JSX
# ---------------------------------------------------------------------------

def parse_attributes(raw: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in ATTR_RE.finditer(raw):
        key = match.group(1)
        if match.group(2) is not None:
            value = match.group(2)
        elif match.group(3) is not None:
            expression = "{" + match.group(3) + "}"
            value = normalize_jsx_text(expression) or expression
        else:
            value = None
        if value is not None:
            attrs[key] = normalize_jsx_text(value) if match.group(2) is not None else value
    return attrs


def parse_component_assets(source: str) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for match in FUNC_RE.finditer(source):
        name = match.group(1)
        start = match.end()
        next_func = FUNC_RE.search(source, start)
        end = next_func.start() if next_func else len(source)
        block = source[start:end]
        assets: list[str] = []
        for tag in TAG_RE.finditer(block):
            attrs = parse_attributes(tag.group(3))
            src = attrs.get("src", "")
            var = re.fullmatch(r"\{([A-Za-z_$][\w$]*)\}", src)
            if var and var.group(1) not in assets:
                assets.append(var.group(1))
        if assets:
            result[name] = assets
    return result


def parse_jsx(source: str, component_assets: dict[str, list[str]]) -> list[dict[str, Any]]:
    export = re.search(r"export\s+default\s+function", source)
    rendered = source[export.start():] if export else source
    nodes: list[dict[str, Any]] = []
    stack: list[dict[str, Any]] = []
    ordinal = 0

    def nearest_id() -> str | None:
        for item in reversed(stack):
            if item.get("assignedId"):
                return canonical_ref(item["assignedId"])
        return None

    for match in TAG_RE.finditer(rendered):
        closing, tag, attr_raw, self_closing = match.groups()
        if closing:
            target = tag
            for index in range(len(stack) - 1, -1, -1):
                if stack[index]["tag"] == target:
                    opened = stack[index]
                    inner = rendered[opened["end"]:match.start()]
                    if not opened["childCount"]:
                        opened["rawText"] = unescape(inner)
                        opened["text"] = normalize_jsx_text(inner)
                    del stack[index:]
                    break
            continue
        attrs = parse_attributes(attr_raw)
        ordinal += 1
        raw_id = attrs.get("data-node-id")
        if raw_id:
            node_id = canonical_ref(raw_id)
        else:
            parent = nearest_id() or "jsx:root"
            node_id = f"{parent}/jsx:{tag}:{ordinal}"
        parent_id = nearest_id()
        if parent_id == node_id:
            parent_id = None
        src = attrs.get("src", "")
        asset_var = re.fullmatch(r"\{([A-Za-z_$][\w$]*)\}", src)
        asset_vars = [asset_var.group(1)] if asset_var else []
        component = tag if tag[:1].isupper() else None
        if component and component in component_assets:
            for var in component_assets[component]:
                if var not in asset_vars:
                    asset_vars.append(var)
        node = {
            "id": node_id,
            "rawId": raw_id or node_id,
            "parentId": parent_id,
            "tag": tag,
            "name": attrs.get("data-name", component or tag),
            "className": attrs.get("className", ""),
            "classTokens": split_classes(attrs.get("className", "")),
            "assetVars": asset_vars,
            "text": "",
            "rawText": "",
            "childCount": 0,
            "end": match.end(),
            "assignedId": raw_id or node_id,
            "contextIndex": ordinal,
            "synthetic": not bool(raw_id),
        }
        nodes.append(node)
        for item in stack:
            item["childCount"] += 1
        is_void = bool(self_closing) or tag.lower() in SELF_CLOSING_HINTS
        if not is_void:
            stack.append(node)
    return nodes


# ---------------------------------------------------------------------------
# Tailwind class normalization
# ---------------------------------------------------------------------------

def parse_classes(tokens: list[str], groups: dict[str, Any]) -> None:
    pos = groups["position"]
    align = groups["alignment"]
    rot = groups["rotation"]
    layout = groups["layout"]
    appearance = groups["appearance"]
    fill = groups["fill"]
    effects = groups["effects"]

    for token in tokens:
        raw = token
        low = token.lower()
        sign = -1 if low.startswith("-") else 1
        plain = token[1:] if sign < 0 else token

        arbitrary = re.match(r"^\[([a-z-]+):(.+)\]$", plain)
        if arbitrary:
            prop, value = arbitrary.group(1), arbitrary.group(2)
            if prop in {"word-break", "word-wrap", "overflow-wrap"}:
                set_value(layout, "wordBreak", value, "context", raw)
            elif prop == "transform":
                set_value(rot, "transform", value, "context", raw)
                degrees = re.search(r"rotate\((-?\d+(?:\.\d+)?)deg\)", value)
                matrix = re.search(r"matrix\(([^)]+)\)", value)
                if degrees:
                    set_value(rot, "degrees", float(degrees.group(1)), "context", raw)
                elif matrix:
                    set_value(rot, "matrix", [part.strip() for part in matrix.group(1).split(",")], "context", raw)
            elif prop in {"background", "background-color", "color", "border-color", "fill", "stroke"}:
                key = {"background-color": "background", "border-color": "stroke",
                       "color": "color", "fill": "background", "stroke": "stroke"}.get(prop, prop)
                if key in {"background", "stroke", "gradient"}:
                    append_value(fill, key, value, "context", raw)
                else:
                    set_value(fill, key, value, "context", raw)
            elif prop in {"box-shadow", "filter", "backdrop-filter", "mix-blend-mode", "clip-path", "mask-image"}:
                key = {"box-shadow": "shadow", "backdrop-filter": "backdropBlur"}.get(prop, prop)
                append_value(effects, key, value, "context", raw)
            elif prop == "opacity":
                set_value(appearance, "opacity", first_number(value), "context", raw)
            else:
                set_value(layout, "css:" + prop, value, "context", raw)
            continue
        if plain.startswith("inset-") or plain in {"inset-0", "inset-x-0", "inset-y-0"}:
            key = "inset"
            if plain.startswith("inset-x-"):
                key = "insetX"
            elif plain.startswith("inset-y-"):
                key = "insetY"
            set_value(pos, key, sign * (first_number(unwrap(plain)) or 0), "context", raw)
            continue
        edge = re.match(r"^(top|right|bottom|left)-\[?([^\]]+?)\]?$", plain)
        if edge:
            value = first_number(unwrap(edge.group(2)))
            if value is not None:
                set_value(pos, edge.group(1), sign * value, "context", raw)
                continue
        dimension = re.match(r"^(w|h|size|min-w|min-h|max-w|max-h)-(.+)$", plain)
        if dimension:
            value = first_number(unwrap(dimension.group(2)))
            if value is not None:
                key = {"w": "width", "h": "height", "size": "size"}.get(dimension.group(1), dimension.group(1))
                set_value(pos, key, sign * value, "context", raw)
                continue
        if re.fullmatch(r"z-\d+|z-\[.+\]", plain):
            set_value(pos, "zIndex", sign * (first_number(unwrap(plain[2:])) or 0), "context", raw)
            continue
        if re.fullmatch(r"order-\d+|order-\[.+\]", plain):
            set_value(pos, "order", sign * (first_number(unwrap(plain[6:])) or 0), "context", raw)
            continue
        if plain in {"static", "relative", "absolute", "fixed", "sticky"}:
            set_value(pos, "positionType", plain, "context", raw)
            continue

        align_value = {
            "items-start": "start", "items-center": "center", "items-end": "end",
            "items-stretch": "stretch", "items-baseline": "baseline",
            "justify-start": "start", "justify-center": "center", "justify-end": "end",
            "justify-between": "space-between", "justify-around": "space-around",
            "justify-evenly": "space-evenly",
            "content-start": "start", "content-center": "center", "content-end": "end",
            "content-between": "space-between", "content-around": "space-around",
            "content-stretch": "stretch",
            "self-auto": "auto", "self-start": "start", "self-center": "center",
            "self-end": "end", "self-stretch": "stretch",
            "place-items-start": "start", "place-items-center": "center",
            "place-items-end": "end", "place-content-center": "center",
            "text-left": "left", "text-center": "center", "text-right": "right",
            "text-justify": "justify", "align-top": "top", "align-middle": "middle",
            "align-bottom": "bottom", "vertical-align-top": "top",
            "vertical-align-middle": "middle", "vertical-align-bottom": "bottom",
        }.get(plain)
        if align_value:
            if plain.startswith("items-"):
                key = "alignItems"
            elif plain.startswith("justify-"):
                key = "justifyContent"
            elif plain.startswith("content-"):
                key = "alignContent"
            elif plain.startswith("self-"):
                key = "alignSelf"
            elif plain.startswith("place-items"):
                key = "placeItems"
            elif plain.startswith("place-content"):
                key = "placeContent"
            elif plain.startswith("align-") or plain.startswith("vertical-align"):
                key = "verticalAlign"
            else:
                key = "textAlign"
            set_value(align, key, align_value, "context", raw)
            continue

        rotate = re.match(r"^rotate-(.+)$", plain)
        if rotate:
            degrees = first_number(unwrap(rotate.group(1)))
            if degrees is not None:
                set_value(rot, "degrees", sign * degrees, "context", raw)
                continue
        transform = re.match(r"^\[transform:(.+)\]$", plain)
        if transform:
            expression = unwrap(transform.group(1))
            degrees = re.search(r"rotate\((-?\d+(?:\.\d+)?)deg\)", expression)
            matrix = re.search(r"matrix\(([^)]+)\)", expression)
            set_value(rot, "transform", expression, "context", raw)
            if degrees:
                set_value(rot, "degrees", float(degrees.group(1)), "context", raw)
            elif matrix:
                set_value(rot, "matrix", [part.strip() for part in matrix.group(1).split(",")], "context", raw)
            continue
        if plain.startswith("origin-"):
            set_value(rot, "origin", unwrap(plain[7:]), "context", raw)
            continue

        if plain in {"flex", "grid", "block", "inline-flex", "inline-block", "inline", "hidden", "table", "contents"}:
            set_value(layout, "display", plain, "context", raw)
            continue
        if plain in {"flex-row", "flex-row-reverse", "flex-col", "flex-col-reverse"}:
            set_value(layout, "direction", plain[5:], "context", raw)
            continue
        if plain in {"flex-wrap", "flex-wrap-reverse", "flex-nowrap"}:
            set_value(layout, "wrap", plain[5:], "context", raw)
            continue
        grid_axis = re.match(r"^grid-(cols|rows)-(.+)$", plain)
        if grid_axis:
            set_value(layout, "grid" + grid_axis.group(1).title(), first_number(unwrap(grid_axis.group(2))) or unwrap(grid_axis.group(2)), "context", raw)
            continue
        gap = re.match(r"^gap(?:-(x|y))?-(.+)$", plain)
        if gap:
            axis = gap.group(1)
            expression = unwrap(gap.group(2))
            parts = re.split(r"[\s_]+", expression.strip()) if axis is None else []
            if len(parts) == 2:
                horizontal, vertical = parts
                set_value(layout, "gapX", first_number(horizontal) or horizontal, "context", raw)
                set_value(layout, "gapY", first_number(vertical) or vertical, "context", raw)
            else:
                key = "gap" + (axis.upper() if axis else "")
                value = first_number(expression)
                set_value(layout, key, value if value is not None else expression, "context", raw)
            continue
        padding = re.match(r"^(p|px|py|pt|pr|pb|pl)-(.+)$", plain)
        if padding:
            key = {"p": "all", "px": "x", "py": "y", "pt": "top", "pr": "right", "pb": "bottom", "pl": "left"}[padding.group(1)]
            layout.setdefault("padding", {})[key] = source_value(first_number(unwrap(padding.group(2))) or unwrap(padding.group(2)), "context", raw)
            continue
        margin = re.match(r"^(m|mx|my|mt|mr|mb|ml)-(.+)$", plain)
        if margin:
            key = {"m": "all", "mx": "x", "my": "y", "mt": "top", "mr": "right", "mb": "bottom", "ml": "left"}[margin.group(1)]
            layout.setdefault("margin", {})[key] = source_value(first_number(unwrap(margin.group(2))) or unwrap(margin.group(2)), "context", raw)
            continue
        flex = re.match(r"^flex-(\[.+\]|\d+)$", plain)
        if flex:
            set_value(layout, "flex", unwrap(flex.group(1)), "context", raw)
            continue
        if plain in {"grow", "grow-0", "shrink", "shrink-0"}:
            set_value(layout, plain, True, "context", raw)
            continue
        if plain.startswith("overflow-"):
            set_value(layout, "overflow", plain[9:], "context", raw)
            continue
        if plain.startswith("whitespace-"):
            set_value(layout, "whiteSpace", plain[11:], "context", raw)
            continue
        if plain == "truncate":
            set_value(layout, "truncate", True, "context", raw)
            continue

        opacity = re.fullmatch(r"opacity-(\d+|\[.+\])", plain)
        if opacity:
            value = first_number(unwrap(opacity.group(1)))
            if value is None:
                value = unwrap(opacity.group(1))
            elif not opacity.group(1).startswith("["):
                value = value / 100
            set_value(appearance, "opacity", value, "context", raw)
            continue
        radius = re.match(r"^rounded(?:-(t|r|b|l|tl|tr|br|bl))?-(.+)$", plain)
        if radius or plain == "rounded" or plain.startswith("rounded-"):
            key = "all"
            value = "full"
            if radius:
                key = radius.group(1) or "all"
                value = first_number(unwrap(radius.group(2))) or unwrap(radius.group(2))
            elif plain != "rounded":
                value = unwrap(plain[8:])
            set_value(appearance, "radius", {key: value}, "context", raw)
            continue
        border = re.match(r"^border-(?:(\d+|\[(?:\d+(?:\.\d+)?px)\]))$", plain)
        if border or plain == "border":
            set_value(appearance, "borderWidth", first_number(unwrap(border.group(1))) if border else 1, "context", raw)
            continue
        if plain.startswith("ring"):
            append_value(effects, "ring", unwrap(plain) if "[" in plain else plain, "context", raw)
            continue
        if plain.startswith("mix-blend-"):
            set_value(appearance, "blendMode", plain[10:], "context", raw)
            continue
        if plain in {"italic", "not-italic"}:
            set_value(appearance, "fontStyle", "italic" if plain == "italic" else "normal", "context", raw)
            continue
        if plain in {"invisible", "visible", "collapse"}:
            set_value(appearance, "visibility", plain, "context", raw)
            continue
        if plain in {"bg-clip-text", "bg-cover", "bg-contain", "bg-center", "object-cover", "object-contain"}:
            set_value(appearance, "paint", plain, "context", raw)
            continue

        # Typography belongs to the text payload, carried in fill/appearance groups.
        family = re.search(r"font-\[family-name:var\([^,]+,'([^']+)'\)\]", plain)
        if family:
            name, _, style = family.group(1).partition(":")
            set_value(appearance, "fontFamily", name.replace("_", " "), "context", raw)
            set_value(appearance, "fontStyle", style.replace("_", " ") or "Regular", "context", raw)
            continue
        weight = re.search(r"font-\[var\([^,]+,(\d+)\)\]", plain)
        if weight:
            set_value(appearance, "fontWeight", int(weight.group(1)), "context", raw)
            continue
        size = re.match(r"^text-\[length:(.+)\]$", plain) or re.match(r"^text-\[(\d+(?:\.\d+)?px)\]$", plain)
        if size:
            set_value(appearance, "fontSize", first_number(unwrap(size.group(1))), "context", raw)
            continue
        leading = re.match(r"^leading-(.+)$", plain)
        if leading:
            set_value(appearance, "lineHeight", first_number(unwrap(leading.group(1))) or unwrap(leading.group(1)), "context", raw)
            continue
        tracking = re.match(r"^tracking-(.+)$", plain)
        if tracking:
            set_value(appearance, "letterSpacing", first_number(unwrap(tracking.group(1))), "context", raw)
            continue

        color = re.match(r"^text-\[color:(.+)\]$", plain) or re.match(r"^text-\[(#[0-9a-fA-F]{3,8}|rgba?\([^)]+\)|hsla?\([^)]+\))\]$", plain)
        if color:
            set_value(fill, "color", unwrap(color.group(1)), "context", raw)
            continue
        if plain in {"text-white", "text-black", "text-transparent", "text-inherit"}:
            set_value(fill, "color", plain[5:], "context", raw)
            continue
        if re.match(r"^text-(?:\[[^\]]+\]|[a-z]+-\d+)$", plain) and "length:" not in plain:
            set_value(fill, "color", unwrap(plain[5:]), "context", raw)
            continue
        background = re.match(r"^bg-\[color:(.+)\]$", plain) or re.match(r"^bg-\[(#[0-9a-fA-F]{3,8}|rgba?\([^)]+\)|hsla?\([^)]+\)|(?:linear|radial)-gradient\(.*\))\]$", plain)
        if background:
            append_value(fill, "background", unwrap(background.group(1)), "context", raw)
            continue
        if plain in {"bg-white", "bg-black", "bg-transparent", "bg-inherit"}:
            append_value(fill, "background", plain[3:], "context", raw)
            continue
        if re.match(r"^bg-(?:\[[^\]]+\]|[a-z]+-\d+)$", plain):
            append_value(fill, "background", unwrap(plain[3:]), "context", raw)
            continue
        if plain.startswith(("from-", "via-", "to-")):
            append_value(fill, "gradient", plain, "context", raw)
            continue
        border_color = (re.match(r"^border-\[color:(.+)\]$", plain)
                        or re.match(r"^border-\[(.+)\]$", plain)
                        or re.match(r"^border-(#[0-9a-fA-F]{3,8}|rgba?\([^)]+\)|hsla?\([^)]+\))$", plain))
        if border_color:
            stroke_value = unwrap(border_color.group(1))
            if stroke_value.startswith("length:"):
                stroke_value = unwrap(stroke_value[len("length:"):])
            if re.fullmatch(r"\d+(?:\.\d+)?(?:px|rem)?", stroke_value):
                set_value(appearance, "borderWidth",
                          first_number(stroke_value), "context", raw)
            else:
                append_value(fill, "stroke", stroke_value, "context", raw)
            continue
        if re.match(r"^border-(?:#[0-9a-fA-F]{3,8}|[a-z]+-\d+)$", plain):
            append_value(fill, "stroke", plain[7:], "context", raw)
            continue

        if plain.startswith("drop-shadow"):
            append_value(effects, "dropShadow", unwrap(plain) if "[" in plain else plain, "context", raw)
            continue
        if plain.startswith("shadow-") or plain.startswith("shadow["):
            append_value(effects, "shadow", unwrap(plain) if "[" in plain else plain[7:], "context", raw)
            continue
        if plain == "shadow":
            append_value(effects, "shadow", "default", "context", raw)
            continue
        if plain.startswith("backdrop-blur"):
            append_value(effects, "backdropBlur", unwrap(plain) if "[" in plain else plain, "context", raw)
            continue
        if plain.startswith("blur"):
            append_value(effects, "blur", unwrap(plain) if "[" in plain else plain, "context", raw)
            continue
        if plain.startswith("filter"):
            append_value(effects, "filter", unwrap(plain) if "[" in plain else plain, "context", raw)
            continue
        if re.fullmatch(r"(?:brightness|contrast|saturate|hue-rotate)-\d+(?:%|deg)?", plain):
            append_value(effects, "filter", plain, "context", raw)
            continue
        if plain in {"grayscale", "invert", "sepia", "grayscale-0", "invert-0", "sepia-0"}:
            append_value(effects, "filter", plain, "context", raw)
            continue


def apply_context_groups(groups: dict[str, Any], context: dict[str, Any] | None) -> None:
    if not context:
        return
    tokens = context.get("classTokens", [])
    if tokens:
        parse_classes(tokens, groups)


def classify_primitive(node: dict[str, Any], context: dict[str, Any] | None,
                       assets: list[dict[str, Any]]) -> str | None:
    """Return an allowed primitive, or None for an unsupported source type.

    Metadata is authoritative for real Figma nodes. Assets win over the
    source type because a raster asset is emitted through the vector payload.
    Context-only wrappers are classified from their JSX tag and literal text.
    """
    if assets:
        return "vector"
    figma_type = str(node.get("figmaType") or "").lower()
    if node.get("metaAttrs"):
        return DIRECT_FIGMA_PRIMITIVES.get(figma_type)
    jsx_tag = str(node.get("jsxTag") or node.get("tag") or "").lower()
    text = str((context or {}).get("text", ""))
    if jsx_tag in RASTER_TAGS or jsx_tag in VECTOR_TAGS:
        return "vector"
    if text.strip() and jsx_tag in TEXT_TAGS:
        return "text"
    if jsx_tag in FRAME_TAGS:
        return "frame"
    return None


def group_number(group: dict[str, Any], key: str) -> float | None:
    item = group.get(key)
    return item.get("value") if isinstance(item, dict) else None


def has_geometry(node: dict[str, Any]) -> bool:
    position = node["position"]
    return all(group_number(position, key) is not None
               for key in ("relX", "relY", "width", "height"))


def padding_axis(padding: dict[str, Any], axis: str,
                 start: str, end: str) -> float:
    """Effective padding on one axis, including Tailwind's `p-*` shorthand."""
    both = group_number(padding, "all")
    axis_value = group_number(padding, axis)
    if axis_value is not None:
        return axis_value
    start_value = group_number(padding, start)
    end_value = group_number(padding, end)
    if start_value is not None or end_value is not None:
        return (start_value or 0.0) + (end_value or 0.0)
    return both or 0.0


EXPLICIT_BOX_RE = re.compile(
    r"^(?:size|w|h)-(?:\[.+\]|\d+(?:\.\d+)?(?:px|rem)?|full|auto)$"
)


def has_explicit_box(context: dict[str, Any]) -> bool:
    """True when a JSX wrapper carries its own size, not an inferred size."""
    tokens = context.get("classTokens") or []
    return any(EXPLICIT_BOX_RE.match(str(token)) for token in tokens)


def find_asset_host(context: dict[str, Any],
                    context_nodes: list[dict[str, Any]]) -> tuple[dict[str, Any] | None,
                                                                  list[str] | None,
                                                                  list[str]]:
    """Find the sized wrapper that should host an asset leaf.

    Figma design context nests an <img> inside wrappers. Only the leaf is
    redundant: a wrapper with an explicit size is a real layout box and must
    remain a node so the asset is placed at the icon's size, not the size of a
    containing button or field.
    """
    host = context
    candidate = context
    leaves: list[str] = []
    for _ in range(6):
        vars_on_candidate = candidate.get("assetVars")
        if vars_on_candidate:
            return host, vars_on_candidate, leaves
        children = [item for item in context_nodes
                    if item.get("parentId") == candidate["id"]]
        if len(children) != 1 or children[0].get("text", "").strip():
            break
        child = children[0]
        if child.get("assetVars"):
            leaves.append(child["id"])
            return host, child["assetVars"], leaves
        if has_explicit_box(child):
            host = child
        candidate = child
    return None, None, leaves


def asset_descendant_ids(host: dict[str, Any],
                         context_nodes: list[dict[str, Any]]) -> list[str]:
    """Everything below an asset host is part of that one vector payload."""
    result: list[str] = []
    stack = [item for item in context_nodes
             if item.get("parentId") == host["id"]
             and not item.get("text", "").strip()]
    while stack:
        item = stack.pop()
        result.append(item["id"])
        stack.extend(child for child in context_nodes
                     if child.get("parentId") == item["id"]
                     and not child.get("text", "").strip())
    return result


def infer_context_geometry(nodes: list[dict[str, Any]]) -> None:
    """Place context-only children inside a measured parent's content box.

    Figma instances expose geometry for the instance itself, but their resolved
    children exist only in design context. The JSX classes still carry size,
    padding, gap and flex weights, so those children can be placed without
    inventing coordinates from the screenshot.
    """
    by_id = {node["id"]: node for node in nodes}
    for node in nodes:
        if "metadata-node-missing" not in node["gaps"]:
            continue
        if node["primitive"] not in ALLOWED_PRIMITIVES or has_geometry(node):
            continue
        parent = by_id.get(node["parentId"])
        if parent is None or not has_geometry(parent):
            continue
        siblings = [
            item for item in nodes
            if item["parentId"] == parent["id"]
            and "metadata-node-missing" in item["gaps"]
            and item["primitive"] in ALLOWED_PRIMITIVES
        ]
        if not siblings:
            continue

        parent_position = parent["position"]
        parent_layout = parent["layout"]
        parent_align = parent["alignment"]
        padding = parent_layout.get("padding", {})
        pad_x = padding_axis(padding, "x", "left", "right")
        pad_y = padding_axis(padding, "y", "top", "bottom")
        gap = group_number(parent_layout, "gap") or 0.0
        direction = group_number(parent_layout, "direction")
        direction = str(direction or group_number(parent_layout, "direction") or "row").lower()
        align = str(group_number(parent_align, "alignItems") or "").lower()
        justify = str(group_number(parent_align, "justifyContent") or "").lower()

        origin_x = group_number(parent_position, "relX") + pad_x
        origin_y = group_number(parent_position, "relY") + pad_y
        content_width = group_number(parent_position, "width") - 2 * pad_x
        content_height = group_number(parent_position, "height") - 2 * pad_y
        vertical = direction in ("column", "col") or (
            direction == "" and group_number(parent_layout, "display") is None)

        sizes: dict[str, tuple[float, float]] = {}
        fixed = 0.0
        flex_ids: list[str] = []
        for child in siblings:
            width = group_number(child["position"], "width")
            if width is None:
                width = group_number(child["position"], "size")
            height = group_number(child["position"], "height")
            if height is None:
                height = group_number(child["position"], "size")
            sizes[child["id"]] = (width, height)
            axis = height if vertical else width
            if axis is None:
                flex_ids.append(child["id"])
            else:
                fixed += axis
        available = (content_height if vertical else content_width) - gap * (len(siblings) - 1) - fixed
        share = available / len(flex_ids) if flex_ids and available > 0 else 0.0
        resolved: dict[str, tuple[float, float]] = {}
        for child in siblings:
            width, height = sizes[child["id"]]
            if child["id"] in flex_ids:
                if vertical:
                    height = share
                else:
                    width = share
            if vertical:
                width = width if width is not None else content_width
            else:
                height = height if height is not None else content_height
            if width is None or height is None:
                continue
            resolved[child["id"]] = (width, height)

        main_values = [resolved[child["id"]][1 if vertical else 0]
                       for child in siblings if child["id"] in resolved]
        total_main = sum(main_values) + gap * max(0, len(main_values) - 1)
        main_origin = origin_y if vertical else origin_x
        main_extent = content_height if vertical else content_width
        if justify == "center":
            main_cursor = main_origin + (main_extent - total_main) / 2
        elif justify in ("end", "flex-end"):
            main_cursor = main_origin + main_extent - total_main
        else:
            main_cursor = main_origin

        cursor = main_cursor
        for child in siblings:
            dims = resolved.get(child["id"])
            if dims is None:
                continue
            width, height = dims
            explicit_left = group_number(child["position"], "left")
            explicit_top = group_number(child["position"], "top")
            if explicit_left is not None or explicit_top is not None:
                x = origin_x + (explicit_left or 0.0)
                y = origin_y + (explicit_top or 0.0)
            elif vertical:
                x = origin_x + (content_width - width) / 2 if align == "center" else origin_x
                y = cursor
                cursor += height + gap
            else:
                x = cursor
                y = origin_y + (content_height - height) / 2 if align == "center" else origin_y
                cursor += width + gap
            raw = f"inferred from parent {parent['id']} context layout"
            set_value(child["position"], "relX", round(x, 3), "inferred-context", raw)
            set_value(child["position"], "relY", round(y, 3), "inferred-context", raw)
            set_value(child["position"], "offsetX", round(x - group_number(parent_position, "relX"), 3), "inferred-context", raw)
            set_value(child["position"], "offsetY", round(y - group_number(parent_position, "relY"), 3), "inferred-context", raw)
            parent_abs_x = group_number(parent_position, "absX")
            parent_abs_y = group_number(parent_position, "absY")
            if parent_abs_x is not None:
                set_value(child["position"], "absX", round(parent_abs_x + x - group_number(parent_position, "relX"), 3), "inferred-context", raw)
            if parent_abs_y is not None:
                set_value(child["position"], "absY", round(parent_abs_y + y - group_number(parent_position, "relY"), 3), "inferred-context", raw)
            set_value(child["position"], "width", round(width, 3), "inferred-context", raw)
            set_value(child["position"], "height", round(height, 3), "inferred-context", raw)
            child["gaps"] = [
                item for item in child["gaps"]
                if item not in ("missing-position", "missing-width", "missing-height")
            ]


def infer_text_alignment(nodes: list[dict[str, Any]]) -> None:
    """Infer glyph alignment from the Figma flex alignment of the parent.

    A vertical flex parent centers its label as a cross-axis child and the
    Figma text itself is centered inside that layer. A horizontal flex parent
    centers the text layer, not the glyphs, so its text stays left aligned.
    Either way, `items-center` means the glyph box is vertically centered.
    """
    by_id = {node["id"]: node for node in nodes}
    for node in nodes:
        if node["primitive"] != "text":
            continue
        explicit_align = bool(node.get("text", {}).get("align"))
        parent = by_id.get(node.get("parentId"))
        if parent is None:
            continue
        align_items = str(group_number(parent.get("alignment", {}), "alignItems") or "").lower()
        if align_items != "center":
            continue
        raw = f"inferred from parent {parent['id']} context alignment"
        if explicit_align:
            set_value(node["alignment"], "textAlignVertical", "middle", "inferred-context", raw)
            node["text"]["alignV"] = "middle"
            continue
        direction = str(group_number(parent.get("layout", {}), "direction") or "").lower()
        parent_width = group_number(parent.get("position", {}), "width")
        child_width = group_number(node.get("position", {}), "width")
        padding = parent.get("layout", {}).get("padding", {})
        if direction in ("col", "column", "vertical"):
            if parent_width is not None and child_width is not None:
                content_width = parent_width - 2 * padding_axis(padding, "x", "left", "right")
                if abs(child_width - content_width) > 1:
                    continue
            set_value(node["alignment"], "textAlign", "center", "inferred-context", raw)
            node["text"]["align"] = "center"
        set_value(node["alignment"], "textAlignVertical", "middle", "inferred-context", raw)
        node["text"]["alignV"] = "middle"


# ---------------------------------------------------------------------------
# merge, classify, report
# ---------------------------------------------------------------------------

def merge_nodes(root: dict[str, Any], metadata_nodes: list[dict[str, Any]],
                context_nodes: list[dict[str, Any]], asset_map: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    nested = asset_map.get("assets")
    resolved_assets = nested if isinstance(nested, dict) else asset_map
    context_by_id: dict[str, dict[str, Any]] = {}
    for context in context_nodes:
        context_by_id.setdefault(context["id"], context)
    meta_by_id = {node["id"]: node for node in metadata_nodes}
    ids = list(meta_by_id)
    extra_by_id: dict[str, dict[str, Any]] = {}

    for context in context_nodes:
        if context["id"] in meta_by_id or context["id"] == root["id"]:
            continue
        parent_id = context.get("parentId")
        if parent_id and parent_id not in ids and parent_id not in extra_by_id:
            parent_id = None
        extra = {
            "id": context["id"],
            "rawId": context["rawId"],
            "parentId": parent_id or root["id"],
            "childIds": [],
            "name": context.get("name", ""),
            "figmaType": "jsx:" + context.get("tag", "unknown"),
            "hidden": False,
            "depth": 0,
            "siblingIndex": context.get("contextIndex", 0),
            "metaOrder": None,
            "contextIndex": context.get("contextIndex", 0),
            "meta": {},
            "metaAttrs": {},
            "position": {},
            "gaps": ["metadata-node-missing"],
            "synthetic": True,
        }
        extra_by_id[extra["id"]] = extra

    all_nodes = {**meta_by_id, **extra_by_id}
    for context in context_nodes:
        node = all_nodes.get(context["id"])
        if node and context.get("parentId") in all_nodes and context["parentId"] != context["id"]:
            parent = all_nodes[context["parentId"]]
            if node["id"] not in parent["childIds"]:
                parent["childIds"].append(node["id"])

    def order_key(node_id: str) -> tuple[int, int]:
        node = all_nodes[node_id]
        meta_order = node.get("metaOrder")
        context_index = node.get("contextIndex")
        if context_index is None:
            context_node = context_by_id.get(node_id)
            context_index = context_node.get("contextIndex") if context_node else 10 ** 9
        if meta_order is None:
            return (1, int(context_index or 0))
        return (0, int(meta_order))

    for node in all_nodes.values():
        node["childIds"] = sorted(set(node["childIds"]), key=order_key)

    result: list[dict[str, Any]] = []
    visited: set[str] = set()

    def walk(node: dict[str, Any], parent_id: str | None, depth: int) -> None:
        if node["id"] in visited:
            return
        visited.add(node["id"])
        node["parentId"] = parent_id
        node["depth"] = depth
        result.append(node)
        for child_id in node["childIds"]:
            child = all_nodes.get(child_id)
            if child:
                walk(child, node["id"], depth + 1)

    walk(all_nodes[root["id"]], None, 0)
    for orphan in all_nodes.values():
        if orphan["id"] not in visited:
            orphan["gaps"] = list(dict.fromkeys(orphan.get("gaps", []) + ["orphan-node"]))
            walk(orphan, root["id"], root["depth"] + 1)

    output: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    merged_child_ids: set[str] = set()
    for index, node in enumerate(result):
        context = context_by_id.get(node["id"])
        groups = blank_groups()
        groups["position"] = dict(node.get("position", {}))
        apply_context_groups(groups, {"classTokens": context.get("classTokens", [])} if context else None)
        gaps: list[str] = list(dict.fromkeys(node.get("gaps", [])))
        meta = node.get("meta", {})
        if node.get("hidden"):
            gaps.append("hidden-node")
        if meta.get("x") is None and context and "position" not in groups["position"]:
            gaps.append("missing-position")
        if meta.get("width") is None and "width" not in groups["position"]:
            gaps.append("missing-width")
        if meta.get("height") is None and "height" not in groups["position"]:
            gaps.append("missing-height")

        asset_wrapper = node["id"] not in meta_by_id or node.get("figmaType") == "vector"
        if (asset_wrapper and context and not context.get("assetVars")
                and not context.get("text", "").strip()):
            host, asset_vars, _ = find_asset_host(context, context_nodes)
            if asset_vars and host is not None:
                host_entry = next((item for item in context_nodes
                                   if item["id"] == host["id"]), None)
                if host_entry is not None:
                    host_entry["assetVars"] = asset_vars
                merged_child_ids.update(asset_descendant_ids(host, context_nodes))
        node["tag"] = (context or {}).get("tag")
        text = (context or {}).get("text", "")
        assets: list[dict[str, Any]] = []
        for var in (context or {}).get("assetVars", []):
            asset = resolved_assets.get(var)
            assets.append({"var": var, **asset} if isinstance(asset, dict) else {"var": var, "path": None})
        primitive = classify_primitive(node, context, assets)
        if primitive is None:
            gaps.append("unsupported-primitive")
        if node["id"] in merged_child_ids:
            gaps.append("merged-into-parent")
        if primitive == "text" and not text.strip():
            gaps.append("missing-text-value")
        if assets and all(not item.get("path") for item in assets):
            gaps.append("missing-asset-file")

        vector: dict[str, Any] = {}
        if primitive == "vector":
            vector = {"role": "container" if node["childIds"] else "leaf"}
            width = groups["position"].get("width", {}).get("value")
            height = groups["position"].get("height", {}).get("value")
            painted = bool(groups["fill"]) or bool(assets)
            if assets:
                vector["assetRefs"] = [item.get("var") for item in assets]
            elif painted and width is not None and height is not None:
                vector["path"] = f"M0 0 H{width} V{height} H0 Z"
                vector["generated"] = True
                vector["role"] = "painted-rectangle"
            elif not painted:
                vector["paint"] = False

        text_payload: dict[str, Any] = {}
        if primitive == "text":
            text_payload = {
                "value": text,
                "rawValue": (context or {}).get("rawText", ""),
                "fontFamily": groups["appearance"].get("fontFamily", {}).get("value"),
                "fontStyle": groups["appearance"].get("fontStyle", {}).get("value"),
                "fontWeight": groups["appearance"].get("fontWeight", {}).get("value"),
                "fontSize": groups["appearance"].get("fontSize", {}).get("value"),
                "lineHeight": groups["appearance"].get("lineHeight", {}).get("value"),
                "letterSpacing": groups["appearance"].get("letterSpacing", {}).get("value"),
                "color": groups["fill"].get("color", {}).get("value"),
                "align": groups["alignment"].get("textAlign", {}).get("value"),
                "alignV": groups["alignment"].get("textAlignVertical", {}).get("value"),
            }
            if text_payload and not text_payload.get("color"):
                ancestor_id = node.get("parentId")
                while ancestor_id and ancestor_id in by_id:
                    ancestor = by_id[ancestor_id]
                    inherited = ancestor.get("fill", {}).get("color", {}).get("value")
                    if inherited:
                        text_payload["color"] = inherited
                        break
                    ancestor_id = ancestor.get("parentId")

        output.append({
            "dfsIndex": index,
            "depth": node["depth"],
            "id": node["id"],
            "rawId": node["rawId"],
            "parentId": node["parentId"],
            "childIds": node["childIds"],
            "name": node.get("name", ""),
            "figmaType": node.get("figmaType"),
            "jsxTag": (context or {}).get("tag"),
            "primitive": primitive,
            "container": bool(node["childIds"]),
            "hidden": bool(node.get("hidden")),
            "position": groups["position"],
            "alignment": groups["alignment"],
            "rotation": groups["rotation"],
            "layout": groups["layout"],
            "appearance": groups["appearance"],
            "fill": groups["fill"],
            "effects": groups["effects"],
            "text": text_payload,
            "vector": vector,
            "assets": assets,
            "evidence": {
                "metadata": node.get("metaAttrs", {}),
                "contextId": (context or {}).get("rawId"),
                "className": (context or {}).get("className", ""),
                "contextIndex": (context or {}).get("contextIndex"),
                "inMetadata": node["id"] in meta_by_id,
                "inDesignContext": bool(context),
            },
            "gaps": gaps,
        })
        by_id[node["id"]] = output[-1]

    infer_context_geometry(output)
    infer_text_alignment(output)

    summary = {
        "nodes": len(output),
        "primitives": {name: sum(1 for node in output if node["primitive"] == name)
                       for name in ALLOWED_PRIMITIVES},
        "text": sum(1 for node in output if node["primitive"] == "text"),
        "vector": sum(1 for node in output if node["primitive"] == "vector"),
        "unsupported": sum(1 for node in output if node["primitive"] is None),
        "hidden": sum(1 for node in output if node["hidden"]),
        "withAssets": sum(1 for node in output if node["assets"]),
        "withRotation": sum(1 for node in output if node["rotation"]),
        "withEffects": sum(1 for node in output if node["effects"]),
        "missingPosition": sum(1 for node in output if "missing-position" in node["gaps"]),
        "missingSize": sum(1 for node in output if "missing-width" in node["gaps"] or "missing-height" in node["gaps"]),
        "gaps": sum(len(node["gaps"]) for node in output),
    }
    return output, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--node-id", required=True)
    parser.add_argument("--out", help="default <workdir>/dfs-scan.json")
    parser.add_argument("--asset-map", help="default <workdir>/asset-map.json")
    parser.add_argument("--strict", action="store_true", help="exit 1 on hard gaps")
    parser.add_argument("--print-id", action="append", default=[], help="print one node after writing")
    parser.add_argument("--print-limit", type=int, default=0)
    args = parser.parse_args(argv)

    workdir = Path(args.workdir).resolve()
    metadata_path = workdir / "raw" / "metadata.txt"
    context_path = workdir / "raw" / "design-context.txt"
    for path in (metadata_path, context_path):
        if not path.is_file():
            raise SystemExit(f"missing {path}; run acquire.py first")

    root, metadata_nodes = parse_metadata(metadata_path.read_text(encoding="utf-8"), args.node_id.replace("-", ":"))
    context_source = context_path.read_text(encoding="utf-8")
    component_assets = parse_component_assets(context_source)
    context_nodes = parse_jsx(context_source, component_assets)

    asset_map: dict[str, Any] = {}
    for var, url in ASSET_CONST_RE.findall(context_source):
        asset_map[var] = {"url": url, "path": None}
    asset_map_path = Path(args.asset_map) if args.asset_map else workdir / "asset-map.json"
    if asset_map_path.is_file():
        loaded = json.loads(asset_map_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict) and isinstance(loaded.get("assets"), dict):
            loaded = loaded["assets"]
        for key, value in loaded.items():
            if isinstance(value, dict):
                asset_map[key] = value
            elif isinstance(value, str):
                asset_map[key] = {"path": value}

    nodes, summary = merge_nodes(root, metadata_nodes, context_nodes, asset_map)
    payload = {
        "version": 1,
        "source": {
            "workdir": str(workdir),
            "nodeId": args.node_id.replace("-", ":"),
            "metadata": str(metadata_path.relative_to(workdir)),
            "designContext": str(context_path.relative_to(workdir)),
            "assetMap": str(asset_map_path.relative_to(workdir)) if asset_map_path.is_relative_to(workdir) else str(asset_map_path),
        },
        "traversal": {
            "algorithm": "preorder DFS",
            "root": root["id"],
            "nodes": len(nodes),
            "maxDepth": max((node["depth"] for node in nodes), default=0),
        },
        "nodes": nodes,
        "summary": summary,
    }
    out = Path(args.out).resolve() if args.out else workdir / "dfs-scan.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if args.print_id:
        wanted = {canonical_ref(value) for value in args.print_id}
        for node in nodes:
            if node["id"] in wanted:
                print(json.dumps(node, indent=2, ensure_ascii=False))
    if args.print_limit:
        for node in nodes[:args.print_limit]:
            print(json.dumps(node, ensure_ascii=False))
    print(json.dumps({"out": str(out), "summary": summary}, indent=2))

    if args.strict:
        hard = summary["missingPosition"] + summary["missingSize"] + summary["unsupported"]
        if hard:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
