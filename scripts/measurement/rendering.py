"""Rendering semantics: identical properties can still render differently."""

import json
from typing import Any, Dict, List, Optional

if __package__ in (None, ""):
    from bbox import number
    from nodes import first_value
else:
    from .bbox import number
    from .nodes import first_value

COMPARABLE_FIELDS = ("opacity", "blend_mode", "shadow", "gradient")


def _normalize_effects(value: Any) -> List[Dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: List[Dict[str, Any]] = []
    for effect in value:
        if not isinstance(effect, dict):
            continue
        kind = str(effect.get("type") or effect.get("effectType") or "").upper()
        if "SHADOW" not in kind:
            continue
        item = {
            "type": kind,
            "blur": number(first_value(effect, ("radius",), ("blur",))),
            "offset_x": number(first_value(effect, ("offset", "x"), ("x",))),
            "offset_y": number(first_value(effect, ("offset", "y"), ("y",))),
            "spread": number(first_value(effect, ("spread",))),
        }
        color = first_value(effect, ("color",), ("shadowColor",))
        if isinstance(color, dict):
            color = color.get("value") or color.get("hex") or color.get("rgba")
        if color is not None:
            item["color"] = color
        result.append(item)
    return result


def _normalize_gradient(value: Any) -> List[Dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: List[Dict[str, Any]] = []
    for fill in value:
        if not isinstance(fill, dict):
            continue
        kind = str(fill.get("type") or "").upper()
        if "GRADIENT" not in kind:
            continue
        item: Dict[str, Any] = {"type": kind}
        stops = fill.get("gradientStops")
        if isinstance(stops, list):
            normalized: List[Dict[str, Any]] = []
            for stop in stops:
                if not isinstance(stop, dict):
                    continue
                color = stop.get("color")
                if isinstance(color, dict):
                    color = color.get("value") or color.get("hex") or color.get("rgba")
                normalized.append({
                    "position": number(stop.get("position")),
                    "color": color,
                })
            item["stops"] = normalized
        handles = fill.get("gradientHandlePositions")
        if handles is not None:
            item["handles"] = handles
        result.append(item)
    return result


def rendering_properties(node: Dict[str, Any]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    opacity = number(first_value(node, ("opacity",), ("style", "opacity")))
    if opacity is not None:
        result["opacity"] = opacity
    blend = first_value(node, ("blendMode",), ("style", "blendMode"))
    if blend is not None:
        result["blend_mode"] = str(blend)
    effects = first_value(node, ("effects",), ("style", "effects"))
    shadow = _normalize_effects(effects)
    if shadow:
        result["shadow"] = shadow
    gradient = _normalize_gradient(first_value(node, ("fills",), ("style", "fills")))
    if gradient:
        result["gradient"] = gradient
    strokes = first_value(node, ("strokes",), ("style", "strokes"))
    if isinstance(strokes, list) and strokes:
        result["stroke_count"] = len(strokes)
    return result


def _same(left: Any, right: Any) -> bool:
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return abs(float(left) - float(right)) <= 0.01
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def compare_rendering(
    reference_nodes: Dict[str, Dict[str, Any]],
    actual_nodes: Dict[str, Dict[str, Any]],
    matches: Dict[str, Any],
) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    compared = 0
    for actual_id, reference_id in matches.items():
        a_raw = actual_nodes.get(str(actual_id))
        r_raw = reference_nodes.get(str(reference_id))
        if a_raw is None or r_raw is None:
            continue
        a = rendering_properties(a_raw)
        r = rendering_properties(r_raw)
        if a or r:
            compared += 1
        differences: List[Dict[str, Any]] = []
        for field in COMPARABLE_FIELDS:
            if field in a and field in r and not _same(a[field], r[field]):
                differences.append({
                    "field": field,
                    "reference": r[field],
                    "actual": a[field],
                })
            elif (field in a) != (field in r):
                differences.append({
                    "field": field,
                    "reference": r.get(field),
                    "actual": a.get(field),
                    "note": "property present on only one side",
                })
        if differences:
            rows.append({
                "actual": actual_id,
                "reference": reference_id,
                "differences": differences,
            })

    rows.sort(key=lambda row: len(row["differences"]), reverse=True)
    return {
        "status": ("pass" if not rows else "review") if compared else "not-computed",
        "nodes_with_rendering_data": compared,
        "notes": [
            "SVG stroke rasterization, gradient coordinate systems, shadow blur, opacity stacking, blend modes and anti-aliasing are renderer-level. Pixel differences must be verified with figcraft_compare_design.",
        ],
        "differences": rows[:20],
    }
