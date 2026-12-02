#!/usr/bin/env python3
"""Compare FigCraft node geometry to the Figma geometry IR and report distortion.

Two independent axes, deliberately not folded together:

- `aspectRatioError = |R_c - R_f| / R_f` with `R = width / height`. Non-zero
  means the shape changed: the element is distorted for a role that must hold
  its proportion.
- `scaleError = max(|W_c - W_f| / W_f, |H_c - H_f| / H_f)`. Non-zero with a
  near-zero aspect error means the proportion is right but the size differs.
  A 24x24 icon ported as 48x48 is a scale mismatch, never a distortion.

Policy is per role, never global. Figma never reports the Node API `layout`
fields in `get_metadata`, so a role is only asserted from evidence that
exists: an SVG/raster asset, or a fill of type `image`. Everything else is
`unclassified` and keeps its default. Forcing a parent's ratio on children -
a 4:1 header stretched onto its rows - is exactly the layout distortion this
check refuses to produce.

Usage:

    python3 aspect_ratio_validator.py \\
      --metadata /work/geometry-metadata.json \\
      --build-result /work/build-direct-result.json \\
      --figcraft-context /work/figcraft-context.json \\
      --build-spec /work/build-spec.json \\
      --out /work/distortion-report.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

VERSION = 1

# warnThreshold / failThreshold are absolute layout units; a rendered export
# is compared at density 1, so 1px of slack absorbs rounding only.
SEVERITY_ORDER = {"none": 0, "low": 1, "medium": 2, "high": 3}
RATIO_SEVERITY = (("high", 0.02), ("medium", 0.005), ("low", 1e-9))
SCALE_SEVERITY = (("high", 4.0), ("medium", 1.0), ("low", 0.5))

ROLE_POLICY: Dict[str, Dict[str, Any]] = {
    "image": {
        "preserveAspect": True, "allowCrop": True, "check": "frame-intrinsic",
        "why": "an image keeps its ratio unless the limited Figma evidence "
               "(asset kind, fill media) shows a crop or fill",
    },
    "vector": {
        "preserveAspect": True, "allowCrop": False, "check": "frame-intrinsic",
        "why": "an SVG path painted into an off-ratio box stretches",
    },
    "icon": {
        "preserveAspect": True, "allowCrop": False, "check": "built",
        "why": "icons are square or near-square vectors; off-ratio means a "
               "stretched or clipped glyph box",
    },
    "logo": {
        "preserveAspect": True, "allowCrop": False, "check": "built",
        "why": "a wordmark or brand mark must keep its proportion",
    },
    "text": {
        "preserveAspect": False, "allowCrop": True, "check": "typography",
        "why": "text height follows font metrics, never the frame ratio",
    },
    "rectangle": {
        "preserveAspect": False, "allowCrop": True, "check": "layout",
        "why": "backgrounds and rules follow the layout box",
    },
    "container": {
        "preserveAspect": False, "allowCrop": True, "check": "layout",
        "why": "containers follow layout and constraints",
    },
    "frame": {
        "preserveAspect": False, "allowCrop": True, "check": "layout",
        "why": "frames follow Figma sizing behaviour and auto layout",
    },
    "unclassified": {
        "preserveAspect": False, "allowCrop": True, "check": "layout",
        "why": "no role evidence in the metadata; not forced, reported only",
    },
}
ICON_SUFFIXES = {"icon", "logo", "glyph", "avatar"}
LOGO_SUFFIXES = {"logo", "brand", "wordmark"}


def num(value: Any) -> Optional[float]:
    if isinstance(value, dict):
        for key in ("value", "width", "height"):
            if key in value:
                found = num(value[key])
                if found is not None:
                    return found
        return None
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def ratio(width: Optional[float], height: Optional[float]) -> Optional[float]:
    if width is None or height is None or width <= 0 or height <= 0:
        return None
    return width / height


def relative_error(expected: Optional[float], actual: Optional[float]) -> Optional[float]:
    """|actual - expected| / |expected|; None when either side is unknown."""
    if expected is None or actual is None or expected == 0:
        return None
    return abs(actual - expected) / abs(expected)


def slot_aspect_ratio(entry: Dict[str, Any]) -> Optional[float]:
    """The coordinate slot an asset was drawn in, when the asset declares one.

    An SVG's `viewBox` is that slot. `intrinsicBox` is the ink a path paints,
    which is usually smaller and often not the same shape: a 16x16 icon whose
    glyph fills 12x14 is still drawn for a square slot and is not cropped.
    """
    for asset in entry.get("assets") or []:
        value = num(asset.get("viewBoxAspectRatio"))
        if value is not None:
            return value
    return None


def classify(entry: Dict[str, Any]) -> str:
    """Role from evidence present in the IR. Absence of evidence is not a role."""
    primitive = entry.get("primitive")
    name = str(entry.get("name") or "").lower()
    if primitive == "text":
        return "text"
    if primitive in ("rectangle", "ellipse", "polygon", "star", "line", "slice"):
        return "rectangle"
    if entry.get("fillMedia", {}).get("fills") and any(
            media.get("type") == "image" for media in entry["fillMedia"]["fills"]):
        return "image"
    assets = [asset for asset in entry.get("assets") or []
              if asset.get("kind") in ("svg", "raster")]
    if assets:
        words = _words(entry)
        if words & LOGO_SUFFIXES:
            return "logo"
        if words & ICON_SUFFIXES:
            return "icon"
        if assets[0].get("kind") == "raster" or entry.get("nodeType") == "IMAGE":
            return "image"
        return "vector"
    if primitive in ("frame", "section", "component") or entry.get("container"):
        if entry.get("isAsset"):
            return "image"
        return "container" if entry.get("container") else "frame"
    if primitive == "vector":
        return "icon"
    return "unclassified"


def _words(entry: Dict[str, Any]) -> set:
    text = " ".join([str(entry.get("name") or ""), str(entry.get("nodeType") or "")]).lower()
    return {word for word in text.replace("-", " ").replace("_", " ").split()}


def severity_for(error: Optional[float], table: Iterable[Tuple[str, float]]) -> str:
    if error is None or error <= 0:
        return "none"
    for label, threshold in table:
        if error >= threshold:
            return label
    return "low"


def worse(first: str, second: str) -> str:
    return first if SEVERITY_ORDER[first] >= SEVERITY_ORDER[second] else second


def figcraft_size(node: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    for key in ("geometry", "box", "size"):
        value = node.get(key)
        if isinstance(value, dict):
            width = num(value.get("width", value.get("w")))
            height = num(value.get("height", value.get("h")))
            if width is not None and height is not None:
                return width, height
    width = num(node.get("width") if node.get("width") is not None else node.get("w"))
    height = num(node.get("height") if node.get("height") is not None else node.get("h"))
    return width, height


def flatten_tree(tree: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """figcraft-context nodes keyed by Figma ref, finest evidence first."""
    flat: Dict[str, Dict[str, Any]] = {}

    def walk(node: Dict[str, Any], parent_ref: Optional[str]) -> None:
        if not isinstance(node, dict):
            return
        ref = node.get("figmaRef") or (node.get("figma") or {}).get("ref") or node.get("nodeRef")
        ref = str(ref).lstrip("I") if ref is not None else None
        if ref and ref not in flat:
            flat[ref] = node
        for child in node.get("children") or []:
            walk(child, ref)

    for root in tree.get("nodes") or tree.get("children") or []:
        walk(root, None)
    return flat


def build_result_ids(path: Optional[Path]) -> Dict[str, Any]:
    if path is None or not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    ids = data.get("ids") or {}
    return {str(key).lstrip("I"): value for key, value in ids.items()}


def spec_nodes(path: Optional[Path]) -> Dict[str, Dict[str, Any]]:
    if path is None or not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {str(node.get("figmaRef")).lstrip("I"): node for node in data.get("nodes") or []}


def compare_node(entry: Dict[str, Any], built: Optional[Tuple[Optional[float], Optional[float]]],
                 built_source: str) -> Dict[str, Any]:
    frame = entry.get("frameBox") or {}
    width_f, height_f = num(frame.get("width")), num(frame.get("height"))
    ratio_f = num(frame.get("aspectRatio")) or ratio(width_f, height_f)
    role = classify(entry)
    policy = ROLE_POLICY[role]
    intrinsic = entry.get("intrinsicBox")
    intrinsic_ratio = num((intrinsic or {}).get("aspectRatio"))
    # The crop question is about the artwork's own coordinate system, not the
    # ink: a 16x16 icon frame holding a 3x3 glyph has a painted ratio of 1 but
    # is not cropped. The viewBox is the slot the designer drew in.
    slot_ratio = slot_aspect_ratio(entry) or intrinsic_ratio
    fill_media = entry.get("fillMedia") or {}
    image_fit = str(fill_media.get("imageFit") or "").upper()
    # CROP or FILL is an explicit Figma scaleMode. Without it, a frame ratio
    # that differs from the slot ratio is only evidence of a possible crop,
    # never proof: report it as cropped and flag the assumption.
    explicit_crop = image_fit in ("FILL", "CROP")
    cropping = explicit_crop or (
        role == "image" and "fills" in fill_media and slot_ratio is not None
        and ratio_f is not None
        and abs(slot_ratio - ratio_f) / ratio_f > 0.01)

    width_c, height_c = built if built else (None, None)
    ratio_c = ratio(width_c, height_c)
    warnings: List[str] = []
    status = "not-compared"
    reason = "no-built-size"

    aspect_error = relative_error(ratio_f, ratio_c)
    scale_error = None
    width_error = relative_error(width_f, width_c)
    height_error = relative_error(height_f, height_c)
    if width_error is not None or height_error is not None:
        scale_error = max(value for value in (width_error, height_error)
                          if value is not None)

    if entry.get("geometryState") != "measured":
        status, reason = "not-compared", f"figma-{entry.get('geometryState')}"
    elif built is None:
        status, reason = "not-compared", "unmapped" if built_source == "none" else "no-built-size"
    elif entry.get("mergedIntoParent"):
        status, reason = "asset-host", "merged-into-parent"
    elif cropping:
        status = "cropped"
        reason = (f"image-fit:{image_fit}" if explicit_crop
                  else "frame-ratio-differs-from-viewBox")
        if not explicit_crop:
            warnings.append("crop-assumed-without-node-api-evidence: "
                            "fill media came from class-derived fills, verify "
                            "the Figma image scaleMode")
    elif policy["preserveAspect"]:
        status = "distorted" if (aspect_error or 0) > 0 else "ok"
        reason = policy["check"]
    else:
        status = "free"
        reason = policy["check"]

    if status in ("distorted", "ok", "free") and scale_error is not None and scale_error > 0:
        uniform = abs((width_error or 0) - (height_error or 0)) <= 0.005
        if policy["preserveAspect"] and uniform and scale_error > 0.005:
            # Same proportion, different box: a scale mismatch, not a distortion.
            status = "scaled"
            reason = "uniform-scale"

    severity = "none"
    if status == "distorted":
        severity = severity_for(aspect_error, RATIO_SEVERITY)
    elif status == "cropped":
        persisted = relative_error(intrinsic_ratio, ratio_c)
        severity = worse(severity_for(persisted, RATIO_SEVERITY),
                         severity_for(aspect_error, RATIO_SEVERITY))
    elif status == "scaled":
        severity = severity_for(scale_error, SCALE_SEVERITY)

    record = {
        "nodeId": entry.get("nodeId"),
        "nodeType": entry.get("nodeType"),
        "name": entry.get("name"),
        "parentId": entry.get("parentId"),
        "role": role,
        "check": policy["check"],
        "preserveAspect": policy["preserveAspect"],
        "policy": policy["why"],
        "figma": {
            "width": width_f,
            "height": height_f,
            "aspectRatio": ratio_f,
            "box": "frame",
            "geometryState": entry.get("geometryState"),
        },
        "figcraft": {
            "width": width_c,
            "height": height_c,
            "aspectRatio": ratio_c,
            "source": built_source,
        },
        "aspectRatioError": aspect_error,
        "scaleError": scale_error,
        "widthError": width_error,
        "heightError": height_error,
        "status": status,
        "reason": reason,
        "severity": severity,
    }
    if intrinsic:
        record["figma"]["intrinsicBox"] = intrinsic
        record["figma"]["intrinsicAspectRatio"] = intrinsic_ratio
    if entry.get("assets"):
        record["assets"] = [asset.get("ref") for asset in entry["assets"]]
    if warnings:
        record["warnings"] = warnings
    return record


def summarize(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    def count(predicate) -> int:
        return sum(1 for record in records if predicate(record))

    distortion = {key: 0 for key in SEVERITY_ORDER}
    scale = {key: 0 for key in SEVERITY_ORDER}
    for record in records:
        if record["status"] in ("distorted", "cropped"):
            distortion[record["severity"]] += 1
        elif record["status"] == "scaled":
            scale[record["severity"]] += 1
    failing = [record for record in records
               if record["status"] in ("distorted", "cropped") and record["severity"] in ("high", "medium")]
    return {
        "nodes": len(records),
        "compared": count(lambda record: record["figcraft"]["width"] is not None),
        "byStatus": {
            "ok": count(lambda record: record["status"] == "ok"),
            "distorted": count(lambda record: record["status"] == "distorted"),
            "cropped": count(lambda record: record["status"] == "cropped"),
            "scaled": count(lambda record: record["status"] == "scaled"),
            "free": count(lambda record: record["status"] == "free"),
            "assetHost": count(lambda record: record["status"] == "asset-host"),
            "notCompared": count(lambda record: record["status"] == "not-compared"),
        },
        "distortion": distortion,
        "scale": scale,
        "byRole": {
            role: count(lambda record, role=role: record["role"] == role)
            for role in ROLE_POLICY
            if count(lambda record, role=role: record["role"] == role)
        },
        "verdict": "fail" if failing else "pass",
        "failing": [record["nodeId"] for record in failing],
    }


def validate(metadata: Dict[str, Any], figcraft_nodes: Dict[str, Dict[str, Any]],
             built_ids: Dict[str, Any], specs: Dict[str, Dict[str, Any]],
             warnings: Optional[List[str]] = None) -> Dict[str, Any]:
    """Compare every IR node against the built FigCraft size.

    Size evidence priority: the FigCraft document (`node.get` in a context
    export, or a build-spec `size`) first, the build result ids only to say
    whether a node was created at all.
    """
    output: List[Dict[str, Any]] = []
    notes = list(warnings or [])
    for entry in metadata.get("nodes") or []:
        ref = str(entry.get("nodeId")).lstrip("I")
        built_node = figcraft_nodes.get(ref)
        size: Optional[Tuple[Optional[float], Optional[float]]] = None
        source = "none"
        if built_node is not None:
            size = figcraft_size(built_node)
            if size[0] is not None and size[1] is not None:
                source = "figcraft-document"
        if (size is None or size[0] is None) and ref in specs:
            spec_size = figcraft_size(specs[ref])
            if spec_size[0] is not None and spec_size[1] is not None:
                size = spec_size
                source = "build-spec"
        if size is None and ref in built_ids:
            size = (None, None)
            source = "build-result-id-only"
        record = compare_node(entry, size, source)
        record["figcraftId"] = built_ids.get(ref)
        output.append(record)
    untracked = sorted(set(figcraft_nodes) - {str(entry.get("nodeId")).lstrip("I")
                                              for entry in metadata.get("nodes") or []})
    report = {
        "version": VERSION,
        "source": metadata.get("source") or {},
        "thresholds": {
            "aspectRatio": [{"severity": label, "minError": value}
                            for label, value in RATIO_SEVERITY],
            "scaleAbsolutePx": None,
            "scaleRelative": [{"severity": label, "minError": value}
                              for label, value in SCALE_SEVERITY],
        },
        "policy": {role: {key: policy[key] for key in
                          ("preserveAspect", "check", "why")}
                   for role, policy in ROLE_POLICY.items()},
        "summary": summarize(output),
        "nodes": output,
        "figcraftOnlyNodes": untracked[:50],
        "warnings": notes,
    }
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--metadata", required=True, type=Path,
                        help="geometry-metadata.json from geometry_analyzer.py")
    parser.add_argument("--figcraft-context", type=Path,
                        help="node.get projection with geometry per layer")
    parser.add_argument("--build-result", type=Path, help="build-direct-result.json")
    parser.add_argument("--build-spec", type=Path, help="build-spec.json fallback sizes")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 when a preserved-aspect node is distorted")
    parser.add_argument("--top", type=int, default=10,
                        help="how many distortions to print (default 10)")
    args = parser.parse_args(argv)

    metadata = json.loads(args.metadata.resolve().read_text(encoding="utf-8"))
    tree: Dict[str, Any] = {}
    if args.figcraft_context and args.figcraft_context.is_file():
        tree = json.loads(args.figcraft_context.read_text(encoding="utf-8"))
    figcraft_nodes = flatten_tree(tree if isinstance(tree, dict) else {"nodes": tree})
    if not figcraft_nodes and isinstance(tree, dict) and not tree.get("nodes"):
        # A fixture mapping (ref -> layer id) is already ref-keyed.
        figcraft_nodes = {}
        for ref, value in tree.items():
            if isinstance(value, dict):
                figcraft_nodes.setdefault(str(ref).lstrip("I"), value)
            else:
                figcraft_nodes.setdefault(str(ref).lstrip("I"), {"id": value, "figmaRef": ref})
    warnings: List[str] = []
    if not figcraft_nodes:
        warnings.append("no-figcraft-context: sizes fall back to build-spec, which is "
                        "input geometry unless the build was measured afterwards")
    report = validate(metadata, figcraft_nodes, build_result_ids(args.build_result),
                      spec_nodes(args.build_spec), warnings)
    out = args.out or args.metadata.resolve().parent / "distortion-report.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    failing = [record for record in report["nodes"] if record["nodeId"] in report["summary"]["failing"]]
    print(json.dumps({
        "status": report["summary"]["verdict"],
        "summary": report["summary"],
        "worst": [
            {key: record[key] for key in ("nodeId", "name", "role", "status", "severity",
                                          "aspectRatioError")}
            for record in sorted(failing, key=lambda item: -(item["aspectRatioError"] or 0))[:args.top]
        ],
        "report": str(out),
    }, indent=2, ensure_ascii=False))
    if args.strict and report["summary"]["verdict"] == "fail":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
