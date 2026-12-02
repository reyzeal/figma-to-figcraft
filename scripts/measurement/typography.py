"""Typography metrics: same font size does not imply the same rendered text."""

from typing import Any, Dict, List, Optional

if __package__ in (None, ""):
    from bbox import number
    from nodes import first_value
else:
    from .bbox import number
    from .nodes import first_value

NUMERIC_FIELDS = ("font_size", "line_height", "letter_spacing", "baseline_offset")
STRING_FIELDS = ("font_family", "font_weight", "text_align", "text")


def _text(node: Dict[str, Any]) -> Optional[str]:
    value = first_value(
        node,
        ("characters",),
        ("text",),
        ("value",),
        ("content",),
        ("style", "characters"),
    )
    return str(value) if value is not None else None


def typography_metrics(node: Dict[str, Any]) -> Dict[str, Any]:
    """Extract comparable text metrics without claiming font internal data."""
    result: Dict[str, Any] = {}
    text = _text(node)
    if text is not None:
        result["text"] = text

    for name, paths in {
        "font_family": (
            ("fontFamily",),
            ("font", "family"),
            ("fontName", "family"),
            ("style", "fontFamily"),
        ),
        "font_weight": (
            ("fontWeight",),
            ("font", "weight"),
            ("style", "fontWeight"),
            ("styledRuns", 0, "fontWeight"),
        ),
        "text_align": (
            ("textAlignHorizontal",),
            ("textAlign",),
            ("style", "textAlign"),
        ),
    }.items():
        value = first_value(node, *paths)
        if value is not None:
            result[name] = str(value)

    for name, paths in {
        "font_size": (
            ("fontSize",),
            ("font", "size"),
            ("style", "fontSize"),
        ),
        "line_height": (
            ("lineHeightPx",),
            ("lineHeight",),
            ("style", "lineHeightPx"),
            ("style", "lineHeight"),
        ),
        "letter_spacing": (
            ("letterSpacing",),
            ("style", "letterSpacing"),
        ),
        "baseline_offset": (
            ("baselineOffset",),
            ("style", "baselineOffset"),
        ),
    }.items():
        value = number(first_value(node, *paths))
        if value is not None:
            result[name] = value

    font_metrics = first_value(node, ("fontMetrics",), ("style", "fontMetrics"))
    if isinstance(font_metrics, dict):
        result["font_metrics"] = {
            key: number(value) for key, value in font_metrics.items()
        }
    return result


def compare_typography(
    reference_nodes: Dict[str, Dict[str, Any]],
    actual_nodes: Dict[str, Dict[str, Any]],
    matches: Dict[str, Any],
    tolerance: float = 2.0,
) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    skipped = 0
    for actual_id, reference_id in matches.items():
        a_raw = actual_nodes.get(str(actual_id))
        r_raw = reference_nodes.get(str(reference_id))
        if a_raw is None or r_raw is None:
            skipped += 1
            continue
        a = typography_metrics(a_raw)
        r = typography_metrics(r_raw)
        if not a and not r:
            skipped += 1
            continue

        differences: List[Dict[str, Any]] = []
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
            elif field in a != field in r:
                present, value = (a, a[field]) if field in a else (r, r[field])
                differences.append({
                    "field": field,
                    "reference": r.get(field),
                    "actual": a.get(field),
                    "note": "metric present on only one side",
                })

        for field in STRING_FIELDS:
            if field in a and field in r and str(a[field]) != str(r[field]):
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
                    "note": "metric present on only one side",
                })

        if differences:
            rows.append({
                "actual": actual_id,
                "reference": reference_id,
                "differences": differences,
            })

    rows.sort(key=lambda row: len(row["differences"]), reverse=True)
    compared = len(matches) - skipped
    if compared == 0:
        status = "not-computed"
    else:
        status = "pass" if not rows else "review"
    return {
        "status": status,
        "text_nodes_compared": compared,
        "skipped": skipped,
        "pass_limit": tolerance,
        "notes": [
            "Ascent, descent, line-height interpretation, font fallback and text box sizing are renderer-level; compare with figcraft_compare_design when metrics match but pixels differ.",
        ],
        "differences": rows[:20],
    }
