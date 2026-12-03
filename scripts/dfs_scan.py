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


def run_text(raw: str) -> str:
    """Text of a run as rendered, keeping the spaces at its own edges.

    `{`pilih `}` renders `pilih `, trailing space included; the paragraph that
    ends up owning this run needs it, so it must not be stripped here.
    """
    value = normalize_jsx_text(raw)
    if not value:
        return value
    inner = raw
    template = re.search(r"\{`(.*)`\}", inner, flags=re.S)
    if template:
        rendered = decode_js_escapes(template.group(1))
        collapsed = re.sub(r"[ \t\r\n\f\v]+", " ", rendered)
        return collapsed
    return value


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


ACTIVE = "active"
INACTIVE = "inactive"
UNKNOWN = "unknown"
PROP_DEFAULT_RE = re.compile(
    r"\b([A-Za-z_$][\w$]*)\s*=\s*"
    r"(true|false|null|undefined|-?\d+(?:\.\d+)?|'[^']*'|\"[^\"]*\"|`[^`]*`)"
)
COMPARISON_RE = re.compile(
    r"([\w.$]+)\s*(===|!==|==|!=|>=|<=|>|<)\s*"
    r"([\w.$]+|'[^']*'|\"[^\"]*\"|`[^`]*`|-?\d+(?:\.\d+)?)"
)


def _matching_close(text: str, start: int, opening: str, closing: str) -> int:
    depth = 0
    quote = ""
    index = start
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in "'\"`":
            quote = char
        elif char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return -1


def _find_top_level(text: str, token: str, start: int = 0) -> int:
    depth = 0
    quote = ""
    index = start
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in "'\"`":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif depth == 0 and text.startswith(token, index):
            return index
        index += 1
    return -1


def _split_top_level(text: str, token: str) -> list[str]:
    parts: list[str] = []
    position = 0
    while True:
        index = _find_top_level(text, token, position)
        if index < 0:
            parts.append(text[position:])
            return parts
        parts.append(text[position:index])
        position = index + len(token)


def _strip_outer_parens(text: str) -> str:
    while text.startswith("("):
        close = _matching_close(text, 0, "(", ")")
        if close != len(text) - 1:
            break
        text = text[1:-1].strip()
    return text


def literal_state(text: str) -> str:
    value = text.strip()
    if value == "true":
        return ACTIVE
    if value in {"false", "null", "undefined", "0", "''", '""', "``"}:
        return INACTIVE
    if re.fullmatch(r"-?\d+(?:\.\d+)?", value):
        return ACTIVE if float(value) != 0 else INACTIVE
    if re.fullmatch(r"'[^']+'|\"[^\"]+\"|`[^`]+`", value):
        return ACTIVE
    return UNKNOWN


def invert_state(state: str) -> str:
    if state == ACTIVE:
        return INACTIVE
    if state == INACTIVE:
        return ACTIVE
    return UNKNOWN


def component_defaults(header: str) -> dict[str, str]:
    defaults: dict[str, str] = {}
    for match in PROP_DEFAULT_RE.finditer(header):
        defaults[match.group(1)] = literal_state(match.group(2))
    return defaults


def function_header(source: str, start: int, end: int) -> str:
    brace = source.find(") {", start)
    if not 0 <= brace < end:
        brace = source.find("=> {", start)
    if not 0 <= brace < end:
        brace = source.find("{", start)
    return source[start:brace if 0 <= brace < end else end]


def _atom_state(text: str, values: dict[str, str]) -> str:
    atom = text.strip()
    if atom.startswith("props."):
        atom = atom[6:]
    if atom in values:
        return values[atom]
    return literal_state(atom)


def expression_state(expr: str, values: dict[str, str]) -> str:
    text = _strip_outer_parens(expr.strip())
    if text.startswith("!"):
        return invert_state(expression_state(text[1:], values))
    operands = _split_top_level(text, "&&")
    if len(operands) > 1:
        states = [expression_state(item, values) for item in operands]
        if INACTIVE in states:
            return INACTIVE
        if UNKNOWN in states:
            return UNKNOWN
        return ACTIVE
    operands = _split_top_level(text, "||")
    if len(operands) > 1:
        states = [expression_state(item, values) for item in operands]
        if ACTIVE in states:
            return ACTIVE
        if UNKNOWN in states:
            return UNKNOWN
        return INACTIVE
    question = _find_top_level(text, "?")
    if question >= 0:
        colon = _find_top_level(text, ":", question + 1)
        if colon >= 0:
            condition = expression_state(text[:question], values)
            if condition == ACTIVE:
                return expression_state(text[question + 1:colon], values)
            if condition == INACTIVE:
                return expression_state(text[colon + 1:], values)
            consequent = expression_state(text[question + 1:colon], values)
            alternative = expression_state(text[colon + 1:], values)
            if consequent == INACTIVE and alternative == INACTIVE:
                return INACTIVE
            return UNKNOWN
    comparison = COMPARISON_RE.fullmatch(text)
    if comparison:
        operator = comparison.group(2)
        if operator not in {"===", "==", "!==", "!="}:
            return UNKNOWN
        left = _atom_state(comparison.group(1), values)
        right = _atom_state(comparison.group(3), values)
        if left == UNKNOWN or right == UNKNOWN:
            return UNKNOWN
        equal = left == right
        result = equal if operator in {"===", "=="} else not equal
        return ACTIVE if result else INACTIVE
    return _atom_state(text, values)


def conditional_hidden_ranges(source: str, values: dict[str, str]) -> list[tuple[int, int]]:
    hidden: list[tuple[int, int]] = []

    def walk(text: str, offset: int) -> None:
        index = 0
        while index < len(text):
            if text[index] != "{":
                index += 1
                continue
            close = _matching_close(text, index, "{", "}")
            if close < 0:
                return
            inner = text[index + 1:close]
            question = _find_top_level(inner, "?")
            colon = _find_top_level(inner, ":", question + 1) if question >= 0 else -1
            if question >= 0 and colon >= 0:
                condition = expression_state(inner[:question], values)
                consequent = (offset + index + question + 2, offset + index + 1 + colon)
                alternative = (offset + index + colon + 2, offset + close)
                if condition == INACTIVE:
                    hidden.append(consequent)
                elif condition == ACTIVE:
                    hidden.append(alternative)
                walk(inner[:question], offset + index + 1)
                walk(inner[question + 1:colon], consequent[0])
                walk(inner[colon + 1:], alternative[0])
            else:
                if expression_state(inner, values) == INACTIVE:
                    hidden.append((offset + index + 1, offset + close))
                walk(inner, offset + index + 1)
            index = close + 1

    walk(source, 0)
    return hidden


def parse_component_assets(source: str) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for match in FUNC_RE.finditer(source):
        name = match.group(1)
        start = match.end()
        next_func = FUNC_RE.search(source, start)
        end = next_func.start() if next_func else len(source)
        block = source[start:end]
        values = component_defaults(function_header(source, start, end))
        hidden = conditional_hidden_ranges(block, values)
        assets: list[str] = []
        for tag in TAG_RE.finditer(block):
            if any(begin <= tag.start() < finish for begin, finish in hidden):
                continue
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
    root_func = FUNC_RE.search(rendered)
    root_values = component_defaults(
        function_header(rendered, root_func.end(), len(rendered))) if root_func else {}
    hidden = conditional_hidden_ranges(rendered, root_values)
    nodes: list[dict[str, Any]] = []
    stack: list[dict[str, Any]] = []
    ordinal = 0

    def nearest_id() -> str | None:
        for item in reversed(stack):
            if item.get("assignedId"):
                return canonical_ref(item["assignedId"])
        return None

    for match in TAG_RE.finditer(rendered):
        if any(begin <= match.start() < finish for begin, finish in hidden):
            continue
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
                        opened["edgeText"] = run_text(inner)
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
# Inline markup inside a text node
# ---------------------------------------------------------------------------
# A paragraph like `<p>Shown from <b>tomorrow</b>.</p>` keeps its copy in span
# children, and each span carries classes that only make sense inside the
# paragraph. Figma paints one text layer there, not three, so the paragraph
# owns the copy and the span classes only fill the gaps the paragraph left.
SIMPLY_BOLD_WEIGHT_RE = re.compile(r"\bfont-(?:bold|semibold|extrabold|black)\b")
TAILWIND_WEIGHTS = {
    "thin": (100, "Thin"),
    "extralight": (200, "ExtraLight"),
    "light": (300, "Light"),
    "normal": (400, "Regular"),
    "medium": (500, "Medium"),
    "semibold": (600, "SemiBold"),
    "bold": (700, "Bold"),
    "extrabold": (800, "ExtraBold"),
    "black": (900, "Black"),
}


def _tailwind_length(value: str) -> float | None:
    number = re.fullmatch(r"(-?\d*\.?\d+)(px|rem|em)?", value.strip())
    if not number:
        return None
    amount = float(number.group(1))
    return amount * 16 if number.group(2) in ("rem", "em") else amount


def _tailwind_color(raw: str) -> str | None:
    if raw.startswith("#"):
        return raw
    fallback = re.search(r",\s*(#[0-9a-fA-F]{3,8})\)", raw)
    return fallback.group(1) if fallback else None


def inline_text_style(classes: list[str]) -> dict[str, Any]:
    """The typography a class list states outright, in payload names."""
    style: dict[str, Any] = {}
    for token in classes:
        if token.startswith("text-[") and token.endswith("]"):
            inner = token[len("text-["):-1]
            size = re.fullmatch(r"length:(-?[\d.]+(?:px|rem|em)?)", inner)
            color = re.fullmatch(r"color:(#(?:[0-9a-fA-F]{3,8})|var\([^)]*\))", inner)
            if size:
                value = _tailwind_length(size.group(1))
                if value:
                    style["fontSize"] = value
            elif color:
                value = _tailwind_color(color.group(1))
                if value:
                    style["color"] = value
            elif _tailwind_length(inner):
                style["fontSize"] = _tailwind_length(inner)
            continue
        leading = re.fullmatch(r"leading-(?:\[(.*)\]|([\w./-]+))", token)
        if leading:
            raw = leading.group(1) if leading.group(1) is not None else leading.group(2)
            custom = re.fullmatch(r"var\([^,]+,\s*(.*)\)", raw)
            value = _tailwind_length(custom.group(1) if custom else raw)
            if value:
                style["lineHeight"] = value
            continue
        family = re.search(r"family-name:var\([^,]+,\s*'?([^',)]+)", token)
        if family:
            name, _, variant = family.group(1).replace("_", " ").partition(":")
            style["fontFamily"] = name
            if variant:
                style["fontStyle"] = variant
            continue
        weight = re.fullmatch(r"font-\[var\([^,]+,(\d+)\)\]", token)
        if weight:
            style["fontWeight"] = int(weight.group(1))
            continue
        if "not-italic" in token:
            style["fontStyle"] = "normal"
            continue
        if "italic" in token:
            style["fontStyle"] = "Italic"
            continue
        if token.startswith("font-") and token[5:] in TAILWIND_WEIGHTS:
            weight, name = TAILWIND_WEIGHTS[token[5:]]
            style["fontWeight"] = weight
            if style.get("fontStyle") in (None, "normal"):
                style["fontStyle"] = name
            continue
        if SIMPLY_BOLD_WEIGHT_RE.search(token) or token == "font-bold":
            style["fontWeight"] = 700
            style.setdefault("fontStyle", "Bold")
    if "fontWeight" not in style and style.get("fontStyle") not in (None, "normal"):
        style["fontWeight"] = 500
    return style


INLINE_TAGS = ("span", "b", "strong", "i", "em", "u", "small", "br")
PARAGRAPH_TAGS = ("p", "span", "a", "h1", "h2", "h3", "h4", "h5", "h6", "label", "li")
METADATA_ID_RE = re.compile(r'<(?:frame|text|vector|line|rectangle|ellipse|polygon|star|slice|section|component|instance)\s+id="([^"]+)"')


def collapse_inline_text(nodes: list[dict[str, Any]], metadata_ids: set[str] | None = None) -> None:
    """Fold the span runs of a text node back into the text node itself.

    Figma paints one text layer for `<p><span>shown</span> <span>tomorrow</span></p>`,
    so the paragraph takes the copy and the span classes only fill in what the
    paragraph left open.
    """
    by_id = {node["id"]: node for node in nodes}
    children: dict[str, list[dict[str, Any]]] = {}
    for node in nodes:
        children.setdefault(node.get("parentId") or "", []).append(node)
    metadata_ids = metadata_ids or set()
    for node in nodes:
        if not node.get("synthetic") or node.get("tag") not in INLINE_TAGS:
            continue
        if node["id"] in metadata_ids:
            # A real layer of its own: Figma paints it, so leave it there.
            continue
        parent = by_id.get(node.get("parentId") or "")
        if parent is None or parent.get("tag") not in PARAGRAPH_TAGS:
            continue
        parent["text"] += node.get("edgeText") or node.get("text", "")
        parent["rawText"] += node.get("rawText", "")
        inline = inline_text_style(node.get("classTokens", []))
        for key, value in inline.items():
            parent.setdefault("inlineStyle", {}).setdefault(key, value)

    for node in nodes:
        if node.get("tag") not in PARAGRAPH_TAGS:
            continue
        # A Figma text layer is one layer whatever JSX wraps its copy in, so it
        # takes every run; anything else only takes runs that are not layers.
        real_layer = node["id"] in metadata_ids
        runs = [child for child in children.get(node["id"], [])
                if child.get("tag") in INLINE_TAGS
                and (real_layer or child["id"] not in metadata_ids)]
        if not runs:
            continue
        if not real_layer:
            node["text"] = repair_runs([child.get("edgeText") or child.get("text", "")
                                        for child in runs]).strip()
            node["rawText"] = "".join(child.get("rawText", "") for child in runs)
        # The runs are gone as layers: their text belongs to this node's box.
        node["mergedRuns"] = [child["id"] for child in runs]
        pieces = [child.get("edgeText") or child.get("text", "") for child in runs]
        if len(pieces) > 1 and "".join(pieces) == node.get("text"):
            inline_runs: list[dict[str, Any]] = []
            offset = 0
            for child, piece in zip(runs, pieces):
                inline_runs.append({
                    "text": piece,
                    "start": offset,
                    "end": offset + len(piece),
                    "style": inline_text_style(child.get("classTokens", [])),
                })
                offset += len(piece)
            node["inlineRuns"] = inline_runs


def repair_runs(runs: list[str]) -> str:
    """Join inline runs the way the stylesheet renders them.

    Runs are concatenated as written: `<span>pilih </span><span>Izinkan</span>`
    keeps its space because the span carried it, and `In-App:` + ` tampil` the
    same. Nothing is invented here — a space that the markup does not state is
    not added.
    """
    return "".join(runs)


def effective_text_style(context: dict[str, Any] | None,
                         groups: dict[str, Any]) -> dict[str, Any]:
    """Typography for a text node: its own classes, then the inline runs.

    A paragraph that hands its copy to spans also hands it the size: the
    paragraph itself says text-[0px] and leading-[0] because the spans set the
    real values.
    """
    style = {
        "fontFamily": groups["appearance"].get("fontFamily", {}).get("value"),
        "fontStyle": groups["appearance"].get("fontStyle", {}).get("value"),
        "fontWeight": groups["appearance"].get("fontWeight", {}).get("value"),
        "fontSize": groups["appearance"].get("fontSize", {}).get("value"),
        "lineHeight": groups["appearance"].get("lineHeight", {}).get("value"),
        "letterSpacing": groups["appearance"].get("letterSpacing", {}).get("value"),
        "color": groups["fill"].get("color", {}).get("value"),
    }
    inline = dict((context or {}).get("inlineStyle") or {})
    runs = (context or {}).get("inlineRuns") or []
    if runs:
        # The longest run owns the box's base style. A paragraph that says
        # `text-[0px]` and inherits a placeholder fill would otherwise paint
        # the whole layer in that placeholder instead of the visible copy.
        longest = max(enumerate(runs),
                      key=lambda pair: (len(str(pair[1].get("text") or "")), pair[0]))[1]
        longest_style = longest.get("style") or {}
        for key in ("fontFamily", "fontStyle", "fontWeight", "fontSize",
                    "lineHeight", "color"):
            if key in longest_style:
                style[key] = longest_style[key]
                inline.pop(key, None)
    if not inline:
        return style
    for key in ("fontFamily", "fontSize", "lineHeight", "letterSpacing", "color"):
        value = style.get(key)
        # `text-[0px]` and `leading-[0]` are not sizes, they say the spans set them.
        nothing = value is None or value == "" or (
            key in ("fontSize", "lineHeight") and _tailwind_length(str(value)) == 0)
        if nothing and inline.get(key):
            style[key] = inline[key]
    normal_style = style.get("fontStyle") in (None, "normal")
    if normal_style and inline.get("fontStyle"):
        style["fontStyle"] = inline["fontStyle"]
    weight = style.get("fontWeight")
    if not isinstance(weight, (int, float)) and inline.get("fontWeight"):
        style["fontWeight"] = inline["fontWeight"]
        if normal_style and inline.get("fontStyle"):
            style["fontStyle"] = inline["fontStyle"]
    return style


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
        side_border = re.match(r"^border-([trblxy])-(.+)$", plain)
        if side_border:
            set_value(appearance, "borderSide", side_border.group(1), "context", raw)
            width = re.fullmatch(r"(?:\[(?:(?:length:)?([\d.]+)px|[\d.]+)\]|([\d.]+))",
                                 side_border.group(2))
            if width:
                set_value(appearance, "borderWidth",
                          first_number(next(g for g in width.groups() if g)),
                          "context", raw)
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
        family = re.search(r"font-\[family-name:var\([^,]+,'([^']+)'\)\]", plain) or \
            re.search(r"family-name:var\([^,]+,\s*'?([^',)]+)", plain) or \
            re.fullmatch(r"font-\[\s*'?([^'\],]+)(?::([^']+))?'?\s*\]", plain)
        if family:
            groups = family.groups()
            name, style = (groups[0], (groups[1] or "") if len(groups) > 1 else "")
            name, _, inline_style = name.replace("_", " ").partition(":")
            set_value(appearance, "fontFamily", name, "context", raw)
            set_value(appearance, "fontStyle", (inline_style or style or "Regular").replace("_", " "),
                      "context", raw)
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
    """A group's numeric value, or None.

    Class-derived values arrive as the raw string (`p-0` → `"0"`), so every
    reader would otherwise have to coerce. Arithmetic here is float by
    contract: `None` means "not stated", never "zero".
    """
    item = group.get(key)
    if not isinstance(item, dict):
        return None
    value = item.get("value")
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip().rstrip("px"))
        except ValueError:
            # Not every group holds a number: labels and enum choices share the
            # same `{value, source, raw}` shape, and callers that want the
            # label read `item["value"]` directly.
            return value
    return None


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


def flex_weight(node: dict[str, Any]) -> float | None:
    """Flex grow weight from `flex-*`, or None when the child does not grow.

    Tailwind's arbitrary value `flex-[1_0_0]` parses into `layout["flex"]`
    verbatim, so the shorthand has to be read as `grow shrink basis`.
    """
    item = node["layout"].get("flex")
    if item is None:
        return None
    raw = item.get("value") if isinstance(item, dict) else item
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw) or None
    parts = str(raw).replace("_", " ").replace(",", " ").split()
    if not parts or parts[0] in ("none", "initial"):
        return None
    first = first_number(parts[0])
    return float(first) if first else None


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
            if has_explicit_box(child):
                host = child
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


def intrinsic_extent(node: dict[str, Any],
                     by_id: dict[str, dict[str, Any]],
                     axis: str) -> float | None:
    """The size a context-only box takes from its own content.

    A `shrink-0` wrapper has no size of its own, so its extent on the main axis
    is its children's plus its own padding and gaps. Without this the box has
    no height at all and the band below it starts in the wrong place.
    """
    children = [by_id[item] for item in node.get("childIds", []) if item in by_id]
    if not children:
        # A leaf has no content to size it, but the class list may have said.
        return group_number(node.get("position", {}), "size")
    layout = node.get("layout") or {}
    padding = layout.get("padding", {})
    # `p-*` sets both sides. `padding_axis` returns one side, which is what the
    # content-box origin needs, so the box's own extent doubles it here: a
    # `p-[8px]` header around a 32px avatar is 48 tall, and leaving it at 40
    # put every band below the header eight pixels high.
    shorthand = group_number(padding, "all") if group_number(padding, "all") is not None else 0.0
    has_sides = (group_number(padding, "sunny") is not None
                 or group_number(padding, "top") is not None
                 or group_number(padding, "bottom") is not None
                 or group_number(padding, "left") is not None
                 or group_number(padding, "right") is not None)
    if axis == "height":
        pad = padding_axis(padding, "y", "top", "bottom")
    else:
        pad = padding_axis(padding, "x", "left", "right")
    if not has_sides:
        pad = 2 * pad
    gap = group_number(layout, "gap") or 0.0
    direction = str(group_number(layout, "direction") or "row").lower()
    stacked = direction in ("column", "col") if axis == "height" else direction in ("row", "")
    total = pad
    counted = 0
    for child in children:
        size = group_number(child["position"], axis)
        if size is None:
            size = group_number(child["position"], "size")
        if size is None:
            size = intrinsic_extent(child, by_id, axis)
        if size is None:
            return None
        if stacked and counted:
            total += gap
        total += size
        counted += 1
    return total if counted else None


def carry_content_box(parent: dict[str, Any], child: dict[str, Any]) -> None:
    """Give an unresolved flex container the content box its own parent implies.

    A `flex-[1_0_0]` panel is sized by what its siblings leave, so it has no
    heights of its own until that space is known. Its children still need to be
    placed from its padding and direction; a box spanning the grandparent's
    content area does that without inventing coordinates.
    """
    position = parent["position"]
    for key in ("relX", "relY"):
        if group_number(position, key) is not None:
            continue
        set_value(position, key, group_number(child["position"], key),
                  "inferred-context", "carried from the parent's content box")
    for key in ("width", "height"):
        if group_number(position, key) is not None:
            continue
        set_value(position, key, 0.0, "inferred-context",
                  "unresolved flex container: children position inside it")


def child_offset(node: dict[str, Any], nodes: list[dict[str, Any]],
                 by_id: dict[str, dict[str, Any]], axis: str = "x") -> float:
    """How far a context-only node sits from its nearest measured ancestor.

    A JSX subtree can be several levels deep with no Figma geometry in between,
    so the offsets of the whole chain have to add up before anything lands in a
    measured parent's content box.
    """
    key = "relX" if axis == "x" else "relY"
    offset_key = "offsetX" if axis == "x" else "offsetY"
    total = 0.0
    seen: set[str] = set()
    cursor: dict[str, Any] | None = node
    while cursor is not None and cursor["id"] not in seen:
        seen.add(cursor["id"])
        if "metadata-node-missing" not in cursor["gaps"]:
            return total
        value = group_number(cursor["position"], offset_key)
        if value is None:
            value = group_number(cursor["position"], key)
        total += value or 0.0
        cursor = by_id.get(cursor.get("parentId"))
    return total


def infer_context_geometry(nodes: list[dict[str, Any]]) -> None:
    """Place context-only children inside a measured parent's content box.

    Figma instances expose geometry for the instance itself, but their resolved
    children exist only in design context. The JSX classes still carry size,
    padding, gap and flex weights, so those children can be placed without
    inventing coordinates from the screenshot.

    A context-only container has to be resolved before its own children, so the
    nodes are walked in depth order: a `p-[8px]` header around a 32px avatar is
    48px tall, and the band below it only starts at 48, not at a guessed 340.
    """
    by_id = {node["id"]: node for node in nodes}
    for node in sorted(nodes, key=lambda item: item.get("depth", 0)):
        if "metadata-node-missing" not in node["gaps"]:
            continue
        if node["primitive"] not in ALLOWED_PRIMITIVES or has_geometry(node):
            continue
        parent = by_id.get(node["parentId"])
        if parent is not None and "metadata-node-missing" in parent["gaps"]:
            # Depth order already resolved the parent; if it still has no
            # geometry it is a flex child of its own parent and only its
            # siblings' sizes are known. Borrow the content box so its
            # children are placed from the real padding, not skipped.
            carry_content_box(parent, node)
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
        # Two origins, two spaces. `relX` is measured from the parent's own
        # parent, so a child's `relX` is `parent.relX + local`; writing an
        # absolute value into `relX` corrupts the chain for every reader that
        # sums ancestors. `absX` is the device coordinate and is what keeps the
        # whole page aligned however many wrappers deep it goes.
        parent_abs_x = group_number(parent_position, "absX")
        parent_abs_y = group_number(parent_position, "absY")
        parent_rel_x = group_number(parent_position, "relX")
        parent_rel_y = group_number(parent_position, "relY")
        if "metadata-node-missing" in parent["gaps"]:
            # A context-only parent has no `relX` of its own, so its chain of
            # offsets is the only thing that can give its content box an origin.
            base_x = child_offset(parent, nodes, by_id)
            base_y = child_offset(parent, nodes, by_id, axis="y")
        else:
            # A measured parent already says where it sits. Its `relX` is that
            # place in its own parent's space, which is exactly the base a
            # child's `relX` continues from.
            base_x = 0.0 if parent_rel_x is None else parent_rel_x
            base_y = 0.0 if parent_rel_y is None else parent_rel_y
        parent_width = group_number(parent_position, "width")
        parent_height = group_number(parent_position, "height")
        content_width = parent_width - 2 * pad_x
        content_height = parent_height - 2 * pad_y
        origin_x = base_x + pad_x
        origin_y = base_y + pad_y
        vertical = direction in ("column", "col") or (
            direction == "" and group_number(parent_layout, "display") is None)

        sizes: dict[str, tuple[float, float]] = {}
        for child in siblings:
            width = group_number(child["position"], "width")
            if width is None:
                width = group_number(child["position"], "size")
            height = group_number(child["position"], "height")
            if height is None:
                height = group_number(child["position"], "size")
            sizes[child["id"]] = (width, height)
            if height is None and vertical:
                sizes[child["id"]] = (width, intrinsic_extent(child, by_id, "height"))
            elif width is None and not vertical:
                sizes[child["id"]] = (intrinsic_extent(child, by_id, "width"), height)
        # A `flex-[1_0_0]` child fills the space the sized siblings leave. A
        # sibling with no size at all only gets the parent's content width, so
        # it is not a constraint the flex child has to subtract.
        flex_ids = [child["id"] for child in siblings if flex_weight(child)]
        sized = [sizes[child["id"]][1 if vertical else 0] for child in siblings
                 if child["id"] not in flex_ids
                 and sizes[child["id"]][1 if vertical else 0] is not None]
        free = (content_height if vertical else content_width) - gap * (len(siblings) - 1) - sum(sized)
        share = free / len(flex_ids) if flex_ids and free > 0 else None
        resolved: dict[str, tuple[float, float]] = {}
        for child in siblings:
            width, height = sizes[child["id"]]
            if share is not None and child["id"] in flex_ids:
                if vertical:
                    height = share
                else:
                    width = share
            if vertical:
                width = width if width is not None else content_width
                height = height if height is not None else content_height
            else:
                height = height if height is not None else content_height
                width = width if width is not None else content_width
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
                # `inset-0` (and `left-*`/`top-*`) are measured from the
                # parent's padding box, not from its own corner. `origin_x`
                # already sits in the grandparent's space, so taking it as the
                # local offset put an `absolute inset-0 size-full` icon one
                # parent-was-here further out: a bell in a 36px chip landed
                # nine pixels right and nine down of the chip it belongs to.
                x = base_x + pad_x + (explicit_left or 0.0)
                y = base_y + pad_y + (explicit_top or 0.0)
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
            # `offset` is this child's own shift inside its parent's content
            # box, so it starts at zero: the parent's own position is already
            # folded into `x`/`y` and subtracting it again would drop it twice.
            # `child_offset` adds these up, and a second subtraction made every
            # inferred grandchild land 8x12 short of its real place.
            set_value(child["position"], "offsetX", round(x - base_x, 3), "inferred-context", raw)
            set_value(child["position"], "offsetY", round(y - base_y, 3), "inferred-context", raw)
            # `x`/`y` are parent-relative already, which is the same space
            # `relX`/`absX` are both derived in: `relX` adds the parent's own
            # `relX`, `absX` adds the parent's absolute origin.
            if parent_abs_x is not None:
                set_value(child["position"], "absX", round(parent_abs_x + (x - base_x), 3),
                          "inferred-context", raw)
            if parent_abs_y is not None:
                set_value(child["position"], "absY", round(parent_abs_y + (y - base_y), 3),
                          "inferred-context", raw)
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

    # A paragraph that owns its inline runs has no run layers of its own.
    merged_runs: set[str] = set()
    for context in context_nodes:
        merged_runs.update(context.get("mergedRuns") or ())
    extra_by_id = {key: value for key, value in extra_by_id.items() if key not in merged_runs}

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
        if assets and all(not item.get("path") for item in assets) \
                and not any(item.get("status") == "pending" for item in assets):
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
            style = effective_text_style(context, groups)
            text_payload = {
                "value": text,
                "rawValue": (context or {}).get("rawText", ""),
                "fontFamily": style["fontFamily"],
                "fontStyle": style["fontStyle"],
                "fontWeight": style["fontWeight"],
                "fontSize": style["fontSize"],
                "lineHeight": style["lineHeight"],
                "letterSpacing": style["letterSpacing"],
                "color": style["color"],
                "inlineRuns": (context or {}).get("inlineRuns") or [],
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

    metadata_text = metadata_path.read_text(encoding="utf-8")
    root, metadata_nodes = parse_metadata(metadata_text, args.node_id.replace("-", ":"))
    metadata_ids = set(METADATA_ID_RE.findall(metadata_text))
    context_source = context_path.read_text(encoding="utf-8")
    component_assets = parse_component_assets(context_source)
    context_nodes = parse_jsx(context_source, component_assets)
    collapse_inline_text(context_nodes, metadata_ids)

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
