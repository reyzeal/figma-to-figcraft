"""Responsive behavior: fixed geometry alone does not describe a layout."""

from typing import Any, Dict, List

if __package__ in (None, ""):
    from bbox import number
    from nodes import first_value
else:
    from .bbox import number
    from .nodes import first_value

STRING_FIELDS = (
    "constraints_horizontal",
    "constraints_vertical",
    "layout_mode",
    "primary_axis_sizing",
    "primary_axis_align",
    "counter_axis_sizing",
    "counter_axis_align",
    "overflow",
)
NUMERIC_FIELDS = ("min_width", "min_height", "max_width", "max_height")


def responsive_properties(node: Dict[str, Any]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    constraints = first_value(node, ("constraints",), ("style", "constraints"))
    if isinstance(constraints, dict):
        for key in ("horizontal", "vertical"):
            value = constraints.get(key)
            if value is not None:
                result["constraints_" + key] = str(value)
    for name, paths in {
        "layout_mode": (
            ("layoutMode",),
            ("layout",),
            ("style", "layoutMode"),
        ),
        "primary_axis_sizing": (
            ("primaryAxisSizingMode",),
            ("style", "primaryAxisSizingMode"),
        ),
        "primary_axis_align": (
            ("primaryAxisAlignItems",),
            ("style", "primaryAxisAlignItems"),
        ),
        "counter_axis_sizing": (
            ("counterAxisSizingMode",),
            ("style", "counterAxisSizingMode"),
        ),
        "counter_axis_align": (
            ("counterAxisAlignItems",),
            ("style", "counterAxisAlignItems"),
        ),
        "overflow": (
            ("overflow",),
            ("overflowDirection",),
            ("clipsContent",),
            ("style", "clipsContent"),
        ),
    }.items():
        value = first_value(node, *paths)
        if value is not None:
            result[name] = str(value)
    for name, paths in {
        "min_width": (("minWidth",), ("style", "minWidth")),
        "min_height": (("minHeight",), ("style", "minHeight")),
        "max_width": (("maxWidth",), ("style", "maxWidth")),
        "max_height": (("maxHeight",), ("style", "maxHeight")),
    }.items():
        value = number(first_value(node, *paths))
        if value is not None:
            result[name] = value
    return result


def compare_responsive(
    reference_nodes: Dict[str, Dict[str, Any]],
    actual_nodes: Dict[str, Dict[str, Any]],
    matches: Dict[str, Any],
    tolerance: float = 2.0,
) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    fields_seen = 0
    for actual_id, reference_id in matches.items():
        a_raw = actual_nodes.get(str(actual_id))
        r_raw = reference_nodes.get(str(reference_id))
        if a_raw is None or r_raw is None:
            continue
        a = responsive_properties(a_raw)
        r = responsive_properties(r_raw)
        fields_seen += len(a) + len(r)
        differences: List[Dict[str, Any]] = []
        for field in STRING_FIELDS:
            if field in a and field in r and a[field] != r[field]:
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
                    "note": "responsive property present on only one side",
                })
        for field in NUMERIC_FIELDS:
            if field in a and field in r:
                delta = float(a[field]) - float(r[field])
                if abs(delta) > tolerance:
                    differences.append({
                        "field": field,
                        "reference": r[field],
                        "actual": a[field],
                        "delta": delta,
                    })
            elif (field in a) != (field in r):
                differences.append({
                    "field": field,
                    "reference": r.get(field),
                    "actual": a.get(field),
                    "note": "responsive property present on only one side",
                })
        if differences:
            rows.append({
                "actual": actual_id,
                "reference": reference_id,
                "differences": differences,
            })

    rows.sort(key=lambda row: len(row["differences"]), reverse=True)
    if fields_seen == 0:
        status = "not-computed"
    else:
        status = "pass" if not rows else "review"
    return {
        "status": status,
        "nodes_with_responsive_data": fields_seen // 2,
        "pass_limit": tolerance,
        "notes": [
            "A frame can match at one width and break at another. Test fixed dimensions, constraints, auto layout, min/max dimensions and overflow at each target width.",
        ],
        "differences": rows[:20],
    }
