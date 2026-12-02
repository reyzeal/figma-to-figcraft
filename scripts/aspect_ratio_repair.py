#!/usr/bin/env python3
"""Plan safe aspect-ratio repairs from a distortion report and apply them to a spec.

Detection and repair are separate questions. `aspect_ratio_validator.py` says a
node's shape changed; this module decides whether writing a corrected size into
the build spec is defensible, and refuses to guess when it is not.

Rules, in order:

- The role must carry a deterministic geometry rule (`preserveAspect` in
  `ROLE_POLICY`) and the build must have produced a measurable box. Text,
  containers, frames and plain rectangles are diagnosed only: forcing a size
  on a responsive container breaks the layout the parent designed for.
- A cropped image keeps its crop. The frame ratio is meant to differ from the
  intrinsic ratio there, so "repairing" it would undo an explicit Figma
  scaleMode.
- When the child list or a hug axis means the document owns a dimension, the
  spec cannot make that dimension stick: report `unsafe`, do not rewrite it.
- Otherwise both dimensions are corrected. `W_c' = H_c * r` and `H_c' = W_c / r`
  are only equal when the ratio is preserved; changing one axis alone when the
  Figma sizing kept both would leave a box Figma never had. The anchor axis is
  recorded as `keptAxis` so a reviewer can see which dimension was believed.

Every accepted change is journaled with before/after values and then applied to
a copy of the spec, never to the FigCraft document. A repair is a hypothesis:
rerun `plan`/`build` and then `geometry --refresh --strict` before believing it.

Usage:

    python3 aspect_ratio_repair.py \\
      --report /work/distortion-report.json \\
      --spec /work/build-spec.json \\
      --plan-out /work/repair-plan.json \\
      --dry-run
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aspect_ratio_validator import ROLE_POLICY, num, ratio

VERSION = 1
SAFE = "safe"
UNSAFE = "unsafe"
SKIP = "skip"
DEFAULT_HEADROOM = 0.02
DEFAULT_TOLERANCE = 5e-4
HUG = "hug"


def spec_index(spec: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Figma refs are the spec's stable identity; `I:1:2` and `1:2` are one node."""
    return {str(node.get("figmaRef")).lstrip("I"): node
            for node in spec.get("nodes") or []}


def props_of(node: Dict[str, Any]) -> Dict[str, Any]:
    props = node.get("props")
    return props if isinstance(props, dict) else {}


def parent_ref(node: Dict[str, Any]) -> Optional[str]:
    reference = node.get("parentRef")
    return str(reference).lstrip("I") if reference else None


def keeps_one_axis(node: Dict[str, Any]) -> bool:
    """True when a hug axis hands that dimension to the document, not the spec."""
    props = props_of(node)
    hug = [axis for axis, key in (("width", "sizingH"), ("height", "sizingV"))
           if props.get(key) == HUG]
    if len(hug) == 1:
        return True
    # Both axes hugging describes a content-driven node (a hugging icon), whose
    # size still comes from the spec box; only a single hug axis pins the spec.
    return False


def anchored_axis(sizing: Dict[str, Any], width_error: Optional[float],
                  height_error: Optional[float]) -> Tuple[Optional[str], str]:
    """Which built dimension is believed, and why.

    A fixed axis in the spec outranks measurement; with no sizing evidence the
    axis that deviated least from Figma is the one the layout already agrees with.
    """
    horizontal, vertical = sizing.get("horizontal"), sizing.get("vertical")
    if horizontal != HUG and vertical == HUG:
        return "width", "spec-fixed-width"
    if vertical != HUG and horizontal == HUG:
        return "height", "spec-fixed-height"
    if width_error is None:
        return "height", "width-not-measured"
    if height_error is None:
        return "width", "height-not-measured"
    if abs(width_error - height_error) <= DEFAULT_TOLERANCE:
        return "height", "equal-error-defaults-to-inherited-height"
    return ("width", "width-error-smaller") if width_error < height_error else (
        "height", "height-error-smaller")


def corrected_size(width_c: Optional[float], height_c: Optional[float],
                   ratio_f: Optional[float], anchor: Optional[str],
                   headroom: float) -> Tuple[Optional[float], Optional[float]]:
    """Smallest exact-ratio box that never shrinks the believed dimension."""
    if ratio_f is None or ratio_f <= 0 or width_c is None or height_c is None:
        return None, None
    width, height = width_c, height_c
    if anchor == "width":
        height = round(width / ratio_f, 3)
        limit = height_c * (1 + headroom)
        if height > limit:
            width, height = round(limit * ratio_f, 3), round(limit, 3)
    else:
        width = round(height * ratio_f, 3)
        limit = width_c * (1 + headroom)
        if width > limit:
            width, height = round(limit, 3), round(limit / ratio_f, 3)
    return width, height


def confidence_for(severity: str, source: str, anchor_reason: str) -> str:
    """Measured document plus a spec-fixed axis is the strongest evidence there is."""
    if severity == "high" and source == "figcraft-document" and "fixed" in anchor_reason:
        return "high"
    if severity in ("high", "medium"):
        return "medium"
    return "low"


def repair_record(record: Dict[str, Any], node: Dict[str, Any],
                  tolerance: float, headroom: float) -> Dict[str, Any]:
    entry: Dict[str, Any] = {
        "nodeId": record.get("nodeId"),
        "figcraftId": record.get("figcraftId"),
        "name": record.get("name"),
        "nodeType": record.get("nodeType"),
        "role": record.get("role"),
        "status": record.get("status"),
        "action": SKIP,
        "repairType": None,
        "reason": None,
        "confidence": "none",
        "before": None,
        "after": None,
        "keptAxis": None,
    }
    built = record.get("figcraft") or {}
    width_c, height_c = num(built.get("width")), num(built.get("height"))
    figma = record.get("figma") or {}
    ratio_f = num(figma.get("aspectRatio"))
    aspect_error = record.get("aspectRatioError")
    policy = ROLE_POLICY.get(record.get("role") or "", {})

    entry["before"] = {"width": width_c, "height": height_c}
    entry["figma"] = {"width": num(figma.get("width")), "height": num(figma.get("height")),
                      "aspectRatio": ratio_f}

    if record.get("status") == "cropped":
        entry["reason"] = "cropped-image-keeps-its-crop"
        return entry
    if not policy.get("preserveAspect"):
        entry["reason"] = f"{record.get('role') or 'unclassified'}-follows-layout"
        return entry
    if record.get("status") not in ("distorted", "scaled"):
        entry["reason"] = f"status-{record.get('status')}"
        return entry
    if aspect_error is None or aspect_error <= tolerance:
        entry["reason"] = "aspect-error-within-tolerance"
        return entry
    if width_c is None or height_c is None or ratio_f is None:
        entry["reason"] = "no-measurable-built-box"
        return entry
    if keeps_one_axis(node):
        entry["reason"] = "hug-axis-owns-a-dimension"
        return entry

    anchor, anchor_reason = anchored_axis(node.get("sizing") or {},
                                         record.get("widthError"),
                                         record.get("heightError"))
    width_after, height_after = corrected_size(width_c, height_c, ratio_f, anchor, headroom)
    if width_after is None or height_after is None:
        entry["reason"] = "no-correction-computable"
        return entry
    if (abs(width_after - width_c) <= tolerance
            and abs(height_after - height_c) <= tolerance):
        entry["reason"] = "already-correct"
        return entry
    grows_width = width_after > width_c + tolerance
    grows_height = height_after > height_c + tolerance
    if grows_width and grows_height and str(node.get("type") or "") in ("text", "component"):
        entry["action"] = UNSAFE
        entry["reason"] = "content-driven-node-would-grow-on-both-axes"
        return entry
    entry.update({
        "action": SAFE,
        "repairType": "aspect-ratio",
        "reason": "preserve-aspect-ratio",
        "confidence": confidence_for(str(record.get("severity")),
                                     str(built.get("source")), anchor_reason),
        "keptAxis": anchor,
        "anchorReason": anchor_reason,
        "after": {"width": width_after, "height": height_after},
    })
    return entry


def plan_repairs(report: Dict[str, Any], spec: Dict[str, Any],
                 tolerance: float = DEFAULT_TOLERANCE,
                 headroom: float = DEFAULT_HEADROOM) -> Dict[str, Any]:
    index = spec_index(spec)
    repairs: List[Dict[str, Any]] = []
    review: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for record in report.get("nodes") or []:
        ref = str(record.get("nodeId")).lstrip("I")
        node = index.get(ref)
        if node is None:
            item = {"nodeId": record.get("nodeId"), "action": UNSAFE,
                    "reason": "no-spec-node", "role": record.get("role"),
                    "status": record.get("status")}
            if record.get("status") in ("distorted", "cropped"):
                review.append(item)
            else:
                skipped.append(item)
            continue
        item = repair_record(record, node, tolerance, headroom)
        if item["action"] == SAFE:
            repairs.append(item)
        elif item["action"] == UNSAFE or item["status"] in ("distorted", "cropped"):
            review.append(item)
        elif item["reason"] != "already-correct":
            skipped.append(item)
    return {
        "version": VERSION,
        "repairType": "aspect-ratio",
        "tolerance": tolerance,
        "headroom": headroom,
        "status": "fail" if review else ("repair" if repairs else "pass"),
        "summary": {
            "safe": len(repairs),
            "unsafe": len(review),
            "skipped": len(skipped),
            "review": [item["nodeId"] for item in review],
            "repair": [item["nodeId"] for item in repairs],
        },
        "repairs": repairs,
        "review": review,
        "skipped": skipped,
    }


def apply_repairs(spec: Dict[str, Any], plan: Dict[str, Any],
                  tolerance: float = DEFAULT_TOLERANCE) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Rewrite both dimensions of every safe repair; report anything untouched."""
    updated = json.loads(json.dumps(spec))
    index = spec_index(updated)
    applied: List[Dict[str, Any]] = []
    for repair in plan.get("repairs") or []:
        node = index.get(str(repair["nodeId"]).lstrip("I"))
        after = repair.get("after") or {}
        if node is None:
            repair["applied"] = False
            repair["applyError"] = "no-spec-node"
            continue
        geometry = node.get("geometry")
        if not isinstance(geometry, dict):
            repair["applied"] = False
            repair["applyError"] = "no-geometry"
            continue
        width, height = num(geometry.get("width")), num(geometry.get("height"))
        before = repair.get("before") or {}
        if (width is None or height is None
                or abs(width - num(before.get("width"))) > tolerance
                or abs(height - num(before.get("height"))) > tolerance):
            repair["applied"] = False
            repair["applyError"] = "spec-changed-since-report"
            continue
        geometry["width"], geometry["height"] = after.get("width"), after.get("height")
        if "aspectRatio" in geometry:
            geometry["aspectRatio"] = ratio(after.get("width"), after.get("height"))
        repair["applied"] = True
        applied.append(repair)
    return updated, applied


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--report", required=True, type=Path,
                        help="distortion-report.json from aspect_ratio_validator.py")
    parser.add_argument("--spec", required=True, type=Path,
                        help="build spec to correct; only rewritten when applying")
    parser.add_argument("--plan-out", type=Path, default=None,
                        help="repair-plan.json (default: next to the report)")
    parser.add_argument("--spec-out", type=Path, default=None,
                        help="corrected spec (default: the input spec, when applying)")
    parser.add_argument("--journal-out", type=Path, default=None,
                        help="repair-journal.json (default: next to the report)")
    parser.add_argument("--dry-run", action="store_true",
                        help="write the plan only; never rewrite the spec")
    parser.add_argument("--tolerance", type=float, default=DEFAULT_TOLERANCE,
                        help="aspect error treated as already correct "
                             "(default %(default)s, below the validator's low band)")
    parser.add_argument("--headroom", type=float, default=DEFAULT_HEADROOM,
                        help="growth allowed on the anchor axis, as a fraction "
                             "(default %(default)s)")
    args = parser.parse_args(argv)

    report_path = args.report.resolve()
    spec_path = args.spec.resolve()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    plan = plan_repairs(report, spec, args.tolerance, args.headroom)

    plan_out = args.plan_out or report_path.parent / "repair-plan.json"
    plan_out.parent.mkdir(parents=True, exist_ok=True)
    plan_out.write_text(json.dumps(plan, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    journal: Dict[str, Any] = {
        "version": VERSION,
        "dryRun": bool(args.dry_run),
        "spec": str(spec_path),
        "plan": str(plan_out),
        "applied": [],
        "status": "planned",
    }
    if not args.dry_run and plan["repairs"]:
        updated, applied = apply_repairs(spec, plan, args.tolerance)
        spec_out = args.spec_out or spec_path
        journal["status"] = "applied" if applied else "nothing-applied"
        if applied:
            spec_out.write_text(json.dumps(updated, indent=2, ensure_ascii=False) + "\n",
                                encoding="utf-8")
            journal["spec"] = str(spec_out)
        for repair in plan["repairs"]:
            journal["applied"].append({
                "nodeId": repair["nodeId"],
                "figcraftId": repair.get("figcraftId"),
                "repairType": repair.get("repairType"),
                "reason": repair.get("reason"),
                "confidence": repair.get("confidence"),
                "keptAxis": repair.get("keptAxis"),
                "before": repair.get("before"),
                "after": repair.get("after"),
                "applied": repair.get("applied", False),
                "applyError": repair.get("applyError"),
            })
        plan_out.write_text(json.dumps(plan, indent=2, ensure_ascii=False) + "\n",
                            encoding="utf-8")

    journal_out = args.journal_out or report_path.parent / "repair-journal.json"
    journal_out.write_text(json.dumps(journal, indent=2, ensure_ascii=False) + "\n",
                           encoding="utf-8")
    print(json.dumps({
        "status": plan["status"],
        "summary": plan["summary"],
        "dryRun": bool(args.dry_run),
        "applied": sum(1 for item in journal["applied"] if item["applied"]),
        "plan": str(plan_out),
        "journal": str(journal_out),
        "rerun": ["build --use-repair", "geometry --refresh --strict"],
    }, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
