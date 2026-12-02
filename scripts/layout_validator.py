#!/usr/bin/env python3
"""Compare where things sit, not just how big they are.

Aspect-ratio validation proves each element keeps its shape. It says nothing
about a sidebar that is 48px wide in Figma and 320px wide in the build, or a
logo that is the right size in the wrong corner. Those are layout errors, and
a per-node ratio check cannot see them: every node is internally consistent.

Two coordinate spaces answer the two questions a reviewer asks:

- **root**: every node inside the Figma root frame. This is "does the screen
  look like the screen" — the sidebar's width against the artboard, not against
  its own parent, which would hide a wrong wrapper.
- **parent**: every node inside its own parent. This finds a band that starts
  114px too low even when the root agrees, which is what an arithmetic bug
  does.

Both sides are put in the same space before they are subtracted, because the
build may sit at a different page offset and a shared translation is not a
layout error. Node identity comes from the Figma ref in the measured tree, so
this consumes the same `--fixture` mapping the aspect-ratio pass does.

    python3 layout_validator.py --metadata geometry-metadata.json \
        --figcraft-context figcraft-context-fixture.json --out layout-report.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

VERSION = 1

# A fraction of the reference box. Under 1% is rounding; 1-2% is a nudge;
# 2-5% is visible; beyond 5% the element is somewhere else.
POSITION_SEVERITY = (("high", 0.05), ("medium", 0.02), ("low", 0.01))
SIZE_SEVERITY = (("high", 0.05), ("medium", 0.02), ("low", 0.01))
SEVERITY_ORDER = ("none", "low", "medium", "high")
# Text measured back from the renderer lands a hair off its Figma box. Anything
# under a pixel is rounding; anything above it is a size that changed.
SUBPIXEL_PX = 1.0


def num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def relative_error(expected: Optional[float], actual: Optional[float]) -> Optional[float]:
    if expected is None or actual is None:
        return None
    if expected == 0:
        return 0.0 if actual == 0 else None
    return abs(actual - expected) / abs(expected)


def severity_for(error: Optional[float], table=POSITION_SEVERITY) -> str:
    if error is None:
        return "none"
    for label, minimum in table:
        if error >= minimum:
            return label
    return "none"


def worse(*severities: str) -> str:
    order = {label: position for position, label in enumerate(SEVERITY_ORDER)}
    return max(severities, key=lambda label: order.get(label, 0))


def box_of(entry: Optional[Dict[str, Any]]) -> Optional[Dict[str, float]]:
    """The four numbers a box needs, from a frameBox or a bare box.

    `frameBox` is parent-local, which is what the parent space wants. A
    context-only node has no parent-local `x`/`y` at all (`dfs_scan.py` leaves
    them out when the class only gave a size), so the root-space `absBox`
    position stands in. Reading `frameBox` alone dropped 47 of 214 nodes from a
    real port and reported the survivors with a missing offset.
    """
    if not isinstance(entry, dict):
        return None
    box = entry.get("frameBox") if isinstance(entry.get("frameBox"), dict) else entry
    values = {key: num(box.get(key)) for key in ("x", "y", "width", "height")}
    fallback = entry.get("absBox")
    if isinstance(fallback, dict):
        for key in ("x", "y"):
            if values[key] is None:
                values[key] = num(fallback.get(key))
    if any(value is None for value in values.values()):
        return None
    return values  # type: ignore[return-value]


def abs_box_of(entry: Optional[Dict[str, Any]]) -> Optional[Dict[str, float]]:
    """The box in the root's coordinate space, falling back to `frameBox`."""
    if not isinstance(entry, dict):
        return None
    for key in ("absBox", "frameBox"):
        box = entry.get(key)
        if isinstance(box, dict):
            found = box_of(box)
            if found is not None:
                return found
    return None


def metadata_index(metadata: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {str(entry.get("nodeId")).lstrip("I"): entry
            for entry in metadata.get("nodes") or []}


def tree_boxes(tree: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Ref -> measured box, at any depth of a FigCraft context tree."""
    boxes: Dict[str, Dict[str, Any]] = {}

    def walk(node: Any) -> None:
        if not isinstance(node, dict):
            return
        ref = node.get("figmaRef") or (node.get("figma") or {}).get("ref") \
            or node.get("nodeRef")
        if ref is not None:
            box = box_of(node)
            if box is not None:
                boxes.setdefault(str(ref).lstrip("I"), {**box,
                                                        "figcraftId": node.get("id"),
                                                        "grows": node.get("grows"),
                                                        "lines": node.get("lines"),
                                                        "characters": node.get("characters")})
        for child in node.get("children") or []:
            walk(child)

    for root in tree.get("nodes") or tree.get("children") or []:
        walk(root)
    return boxes


def nearest_measured(ref: str, parent_of: Dict[str, str],
                     boxes: Dict[str, Dict[str, float]]) -> Optional[str]:
    """Closest ancestor that was actually measured."""
    seen = set()
    cursor = parent_of.get(ref)
    while cursor and cursor not in seen:
        if cursor in boxes:
            return cursor
        seen.add(cursor)
        cursor = parent_of.get(cursor)
    return None


def translated(box: Dict[str, float], origin: Dict[str, float]) -> Dict[str, float]:
    return {**box, "x": box["x"] - origin["x"], "y": box["y"] - origin["y"]}


def text_flow_of(entry: Dict[str, Any], actual: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Compare how many lines the glyphs take on each side, when both say."""
    figma_lines = (entry.get("text") or {}).get("lines")
    craft_lines = actual.get("lines")
    if not (entry.get("text") or {}).get("value"):
        return None
    figma_text = str(entry["text"].get("value") or "")
    craft_text = actual.get("characters")
    line_counts_match = not figma_lines or not craft_lines or figma_lines == craft_lines
    # Line counts alone can hide a swap: one short line and one long line are
    # one line each. The characters are the evidence that nothing was replaced.
    same_content = (line_counts_match
                    and (craft_text is None or craft_text == figma_text))
    return {"figmaLines": figma_lines, "craftLines": craft_lines,
            "reflowed": craft_lines != figma_lines,
            "sameContent": same_content,
            "characters": {"figma": len(figma_text),
                           "figcraft": None if craft_text is None else len(craft_text)}}


def compare_pair(ref: str, entry: Dict[str, Any],
                 expected: Dict[str, float], actual: Dict[str, float],
                 frame: Optional[Dict[str, float]],
                 parent: Optional[Dict[str, float]],
                 craft_box: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Offset and size deltas for one node, in root space and parent space."""
    craft_box = craft_box or {}
    grows = craft_box.get("grows")
    record: Dict[str, Any] = {
        "nodeId": ref,
        "nodeType": entry.get("nodeType"),
        "name": entry.get("name"),
        "parentId": entry.get("parentId"),
        "figma": {"x": round(expected["x"], 3), "y": round(expected["y"], 3),
                  "width": expected["width"], "height": expected["height"]},
        "figcraft": {"x": round(actual["x"], 3), "y": round(actual["y"], 3),
                     "width": actual["width"], "height": actual["height"]},
        "grows": grows,
        "spaces": {},
    }
    if record["grows"] is not None:
        record["note"] = f"text-grows-{record['grows']}: size is content-driven"
    # A text box reports the height its glyphs need. Whether that is a fault
    # depends on how many lines they take: more lines is a rewrap the Figma box
    # did not ask for; the same lines is just a different way of saying it.
    text_flow = text_flow_of(entry, craft_box)
    if text_flow is not None:
        record["textFlow"] = text_flow
        if text_flow["reflowed"]:
            record["note"] = (f"text-rewrapped: {text_flow['figmaLines']} lines in "
                              f"Figma, {text_flow['craftLines']} in FigmaCraft")
    for name, reference in (("root", frame), ("parent", parent)):
        if reference is None:
            record["spaces"][name] = {"status": "not-compared",
                                      "reason": f"{name}-not-measured"}
            continue
        dx = actual["x"] - expected["x"]
        dy = actual["y"] - expected["y"]
        dw = actual["width"] - expected["width"]
        dh = actual["height"] - expected["height"]
        # `relative_error` divides by the expected value, and both sizes here
        # are "how far off is this" magnitudes, so the reference is the frame.
        offset_x = (abs(dx) / reference["width"]) if reference["width"] else None
        offset_y = (abs(dy) / reference["height"]) if reference["height"] else None
        # A measured width carries a fraction of a pixel of text rasterisation;
        # one pixel on a 40px word is not a layout fault. Offsets stay exact,
        # because a component that moved is a real finding.
        size_w = relative_error(expected["width"], actual["width"])
        size_h = relative_error(expected["height"], actual["height"])
        if size_w is not None and abs(dw) <= SUBPIXEL_PX:
            size_w = 0.0
        if size_h is not None and abs(dh) <= SUBPIXEL_PX:
            size_h = 0.0
        if text_flow is not None and text_flow["sameContent"]:
            # A text box is as big as its glyphs. With the same characters on
            # the same number of lines, a size difference is how the renderer
            # reports the box, not a layout fault. A rewrap is a fault.
            size_w = 0.0
            size_h = 0.0 if not text_flow["reflowed"] else size_h
        # The offset is judged against the reference box, never against the
        # element: a 2px shift is 2px whether the element is 8px or 800px.
        measured = [value for value in (offset_x, offset_y, size_w, size_h)
                    if value is not None]
        position_error = max(measured) if measured else None
        record["spaces"][name] = {
            "reference": {"width": reference["width"], "height": reference["height"]},
            "dx": round(dx, 3),
            "dy": round(dy, 3),
            "dw": round(dw, 3),
            "dh": round(dh, 3),
            "offsetError": offset_x if (offset_x or 0) >= (offset_y or 0) else offset_y,
            "sizeError": size_w if (size_w or 0) >= (size_h or 0) else size_h,
            "severity": severity_for(position_error),
        }
    root_space = record["spaces"].get("root") or {}
    parent_space = record["spaces"].get("parent") or {}
    severity = worse(root_space.get("severity") or "none",
                     parent_space.get("severity") or "none")
    delta = root_space if root_space.get("dx") is not None else parent_space
    record.update({
        "dx": delta.get("dx"),
        "dy": delta.get("dy"),
        "dw": delta.get("dw"),
        "dh": delta.get("dh"),
        "severity": severity,
        "status": "placed" if severity == "none" else "misplaced",
    })
    if severity == "none":
        record["reason"] = "position-and-size-within-tolerance"
    else:
        # A wrong size moves every sibling after it, so the first offender
        # explains the rest. Report the size error before the offset.
        sizes = [space.get("sizeError") or 0.0
                 for space in (root_space, parent_space)]
        record["reason"] = ("size-error-cascades-to-siblings"
                            if max(sizes) >= SIZE_SEVERITY[-1][1] else "offset-error")
    return record


def validate(metadata: Dict[str, Any], tree: Dict[str, Any],
             top: int = 20) -> Dict[str, Any]:
    entries = metadata_index(metadata)
    built = tree_boxes(tree)
    parent_of = {ref: str(entry.get("parentId") or "").lstrip("I")
                 for ref, entry in entries.items()}
    # Figma side stays absolute: `frameBox` is the node's own box inside its
    # parent, and mixing that with a root-space measurement is how a sidebar
    # "moves" by the page offset.
    figma_boxes = {ref: abs_box_of(entry) for ref, entry in entries.items()}
    figma_boxes = {ref: box for ref, box in figma_boxes.items() if box}

    root_ref = str(metadata.get("rootId") or "").lstrip("I")
    if not root_ref:
        for ref, entry in entries.items():
            if not entry.get("parentId") and ref in figma_boxes:
                root_ref = ref
                break
    figma_root = figma_boxes.get(root_ref)
    craft_root = built.get(root_ref)
    if figma_root is None or craft_root is None:
        raise ValueError("the root frame is not measured on both sides")

    # A page offset is not a layout error: it carries every node equally.
    shift = {"x": craft_root["x"] - figma_root["x"],
             "y": craft_root["y"] - figma_root["y"]}

    def craft_abs(ref: str) -> Optional[Dict[str, float]]:
        box = built.get(ref)
        if box is None:
            return None
        return {"x": box["x"] - shift["x"], "y": box["y"] - shift["y"],
                "width": box["width"], "height": box["height"]}

    # Which nodes answered with their own parent-local position. A root-space
    # substitute is fine for the root pass and wrong for the parent pass.
    axis_known = {ref: bool(entry.get("frameBox"))
                  and num((entry.get("frameBox") or {}).get("x")) is not None
                  and num((entry.get("frameBox") or {}).get("y")) is not None
                  for ref, entry in entries.items()}

    pairs: List[Dict[str, Any]] = []
    unmeasured: List[str] = []
    for ref, entry in entries.items():
        expected = figma_boxes.get(ref)
        if expected is None:
            continue
        actual = craft_abs(ref)
        if actual is None:
            unmeasured.append(ref)
            continue
        # Root space: the literal question "is it in the same place on screen".
        root_expected = translated(expected, figma_root)
        root_actual = translated(actual, figma_root)
        # Parent space: both sides reduced to their origin inside the nearest
        # measured ancestor, so a page offset cancels out twice over. Only a
        # genuine parent-local `frameBox` can be asked that question; a
        # context-only node borrowed `absBox` above and sits in root space.
        ancestor = None
        if axis_known.get(ref):
            ancestor = nearest_measured(ref, parent_of, figma_boxes)
        craft_ancestor = craft_abs(ancestor) if ancestor else None
        if craft_ancestor is None:
            parent_expected = parent_actual = None
        else:
            parent_expected = translated(expected, craft_ancestor)
            parent_actual = translated(actual, craft_ancestor)
        craft_box = built.get(ref) or {}
        record = compare_pair(ref, entry, root_expected, root_actual, figma_root,
                             {"width": craft_ancestor["width"],
                              "height": craft_ancestor["height"]}
                             if craft_ancestor else None,
                             craft_box=craft_box)
        if parent_expected is not None and parent_actual is not None:
            # compare_pair measures the offset against the reference box; the
            # parent space repeats it with the ancestor as reference and takes
            # the worse of the two readings for that space.
            parent_record = compare_pair(ref, entry, parent_expected, parent_actual,
                                         craft_ancestor, None)
            record["spaces"]["parent"] = parent_record["spaces"]["root"]
        pairs.append(record)

    misplaced = [record for record in pairs if record["status"] == "misplaced"]
    by_severity = {label: sum(1 for record in misplaced if record["severity"] == label)
                   for label in SEVERITY_ORDER}
    worst = sorted(misplaced,
                   key=lambda record: -((record["spaces"].get("root") or {})
                                        .get("positionError") or 0.0))
    failing = [record for record in misplaced if record["severity"] in ("high", "medium")]
    summary = {
        "rootId": root_ref,
        "nodes": len(entries),
        "compared": len(pairs),
        "placed": len(pairs) - len(misplaced),
        "misplaced": len(misplaced),
        "unmeasured": len(unmeasured),
        "bySeverity": by_severity,
        "verdict": "fail" if failing else "pass",
        "worst": [{"nodeId": record["nodeId"], "name": record.get("name"),
                   "severity": record["severity"],
                   "dx": record.get("dx"), "dy": record.get("dy"),
                   "dw": record.get("dw"), "dh": record.get("dh"),
                   "reason": record.get("reason")}
                  for record in worst[:top]],
    }
    return {
        "version": VERSION,
        "thresholds": {
            "position": [{"severity": label, "minError": value}
                         for label, value in POSITION_SEVERITY],
            "size": [{"severity": label, "minError": value}
                     for label, value in SIZE_SEVERITY],
            "relativeTo": "root frame width/height, then the parent's own box",
        },
        "summary": summary,
        "nodes": pairs,
        "unmeasured": unmeasured[:200],
        "warnings": [] if not unmeasured else [
            f"unmeasured: {len(unmeasured)} Figma nodes have no measured FigmaCraft "
            f"layer, so their position is unverified"],
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--metadata", type=Path, required=True,
                        help="geometry-metadata.json from geometry_analyzer.py")
    parser.add_argument("--figcraft-context", type=Path, required=True,
                        help="measured FigCraft tree keyed by figmaRef")
    parser.add_argument("--out", type=Path, required=True, help="layout-report.json")
    parser.add_argument("--top", type=int, default=20,
                        help="how many worst offsets to list")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 when any node misses by medium or more")
    args = parser.parse_args(argv)

    metadata = json.loads(args.metadata.read_text(encoding="utf-8"))
    tree = json.loads(args.figcraft_context.read_text(encoding="utf-8"))
    report = validate(metadata, tree, top=args.top)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8")
    print(json.dumps({"status": report["summary"]["verdict"], "out": str(args.out),
                      "summary": report["summary"]}, indent=2, ensure_ascii=False))
    if args.strict and report["summary"]["verdict"] == "fail":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
