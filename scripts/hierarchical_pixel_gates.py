#!/usr/bin/env python3
"""Pixel gates from root to leaves, stopping early on passing branches."""

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pixel_diff  # noqa: E402


LEVEL_PATTERN = re.compile(r"^L?([1-9][0-9]*)$", re.IGNORECASE)


def load_json(path: Path) -> Any:
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def dump_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")


def parse_level(value: Any) -> Tuple[str, Optional[int]]:
    token = str(value).strip().upper()
    if token == "AUTO":
        return "AUTO", None
    match = LEVEL_PATTERN.match(token)
    if not match:
        raise ValueError(f"invalid level: {value}; use L1, L2, ... or AUTO")
    depth = int(match.group(1))
    return f"L{depth}", depth


def parse_depth_cap(value: Any) -> Optional[int]:
    if value in (None, "", 0, "0"):
        return None
    match = LEVEL_PATTERN.match(str(value).strip())
    if not match:
        raise ValueError(f"invalid max depth: {value}")
    depth = int(match.group(1))
    if depth < 1:
        raise ValueError(f"invalid max depth: {value}")
    return depth


def level_labels(depth: int) -> List[str]:
    return [f"L{number}" for number in range(1, depth + 1)]


def tree_depth(node: Dict[str, Any]) -> int:
    children = node.get("children") or []
    if not children:
        return 1
    return 1 + max(tree_depth(child) for child in children)


def root_node(data: Any) -> Dict[str, Any]:
    if isinstance(data, list):
        if not data:
            raise ValueError("empty hierarchy")
        return data[0]
    return data


def index_nodes(node: Dict[str, Any], out: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Dict[str, Any]]:
    if out is None:
        out = {}
    out.setdefault(str(node.get("id")), node)
    for child in node.get("children", []):
        index_nodes(child, out)
    return out


def reference_to_actual(data: Any) -> Dict[str, str]:
    ids = data.get("ids", data) if isinstance(data, dict) else data
    mapping: Dict[str, str] = {}
    for source, target in ids.items():
        if ":" in str(source):
            mapping[str(source)] = str(target)
        elif ":" in str(target):
            mapping[str(target)] = str(source)
    return mapping


def absolute_boxes(root: Dict[str, Any]) -> Dict[str, Dict[str, float]]:
    boxes: Dict[str, Dict[str, float]] = {}

    def walk(node: Dict[str, Any], origin_x: float, origin_y: float,
             is_root: bool = False) -> None:
        node_id = str(node.get("id"))
        width = float(node.get("width") or 0)
        height = float(node.get("height") or 0)
        x = 0.0 if is_root else origin_x + float(node.get("x") or 0)
        y = 0.0 if is_root else origin_y + float(node.get("y") or 0)
        boxes[node_id] = {"x": x, "y": y, "width": width, "height": height}
        for child in node.get("children", []):
            walk(child, x, y)

    walk(root, 0.0, 0.0, True)
    return boxes


def roi_for(box: Dict[str, float], density: float,
            image_size: Tuple[int, int]) -> Optional[Tuple[int, int, int, int]]:
    x0 = max(0, int(round(box["x"] * density)))
    y0 = max(0, int(round(box["y"] * density)))
    x1 = min(image_size[0], int(round((box["x"] + box["width"]) * density)))
    y1 = min(image_size[1], int(round((box["y"] + box["height"]) * density)))
    if x1 <= x0 or y1 <= y0:
        return None
    return x0, y0, x1, y1


def child_pairs(ref_node: Dict[str, Any], act_node: Dict[str, Any],
                actual_index: Dict[str, Dict[str, Any]],
                ref_to_actual: Dict[str, str]) -> Tuple[List[Tuple[Dict[str, Any], Dict[str, Any]]], List[Dict[str, Any]]]:
    pairs: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    skipped: List[Dict[str, Any]] = []
    for child in ref_node.get("children", []):
        ref_id = str(child.get("id"))
        actual_id = ref_to_actual.get(ref_id)
        actual_child = actual_index.get(actual_id) if actual_id else None
        if actual_child is None:
            skipped.append({"figmaRef": ref_id, "reason": "no mapped FigCraft node"})
            continue
        pairs.append((child, actual_child))
    return pairs, skipped


def evaluate(level: str, ref_node: Dict[str, Any], args: argparse.Namespace,
             ref_boxes: Dict[str, Dict[str, float]], ref_to_actual: Dict[str, str],
             image_size: Tuple[int, int], heatmap_dir: Path) -> Dict[str, Any]:
    ref_id = str(ref_node.get("id"))
    box = ref_boxes.get(ref_id)
    record: Dict[str, Any] = {
        "level": level,
        "figmaRef": ref_id,
        "actualId": ref_to_actual.get(ref_id),
        "name": ref_node.get("name", ""),
        "box": box,
        "gateThreshold": args.gate_threshold,
    }
    roi = roi_for(box, args.density, image_size) if box else None
    if roi is None:
        record.update({"status": "skip", "reason": "no comparable box"})
        return record

    safe_id = ref_id.replace(":", "_").replace(";", "-")
    heatmap = heatmap_dir / f"{level}-{safe_id}.png" if args.heatmaps else None
    result = pixel_diff.run(
        Path(args.reference_image),
        Path(args.actual_image),
        roi=roi,
        threshold=args.pixel_threshold,
        grid=1,
        normalize="error",
        heatmap=heatmap,
        max_changed_percent=args.gate_threshold,
    )
    record.update({
        "status": result["status"],
        "roi": list(roi),
        "changedPixelPercent": result["metrics"]["changedPixelPercent"],
        "changedPixelCount": result["metrics"]["changedPixelCount"],
        "mae": result["metrics"]["mae"],
        "ssim": result["metrics"]["ssim"],
        "failures": result["failures"],
        "heatmap": str(heatmap) if heatmap else None,
    })
    return record


def failure_text(record: Dict[str, Any]) -> str:
    percent = record.get("changedPixelPercent")
    if percent is None:
        return f"{record['level']}: {record.get('reason', 'no comparable box')}"
    return (
        f"{record['level']}: {record['figmaRef']} "
        f"changedPixelPercent {percent:.2f} > gate {record['gateThreshold']:.2f}"
    )


def run_gates(args: argparse.Namespace) -> Dict[str, Any]:
    requested_level, requested_depth = parse_level(args.level)
    depth_cap = parse_depth_cap(getattr(args, "max_depth", None))
    with Image.open(args.reference_image) as image:
        image_size = image.size
    with Image.open(args.actual_image) as image:
        if image.size != image_size:
            raise ValueError(f"image sizes differ: {image_size} vs {image.size}")

    needs_tree = requested_level == "AUTO" or (requested_depth or 1) > 1
    if needs_tree:
        ref_tree = root_node(load_json(Path(args.reference_tree)))
        act_tree = root_node(load_json(Path(args.actual_tree)))
        ref_to_actual = reference_to_actual(load_json(Path(args.id_map)))
        actual_index = index_nodes(act_tree)
        ref_boxes = absolute_boxes(ref_tree)
        natural_depth = max(tree_depth(ref_tree), tree_depth(act_tree))
        if requested_level == "AUTO":
            max_depth = natural_depth
        else:
            max_depth = requested_depth or 1
        if depth_cap is not None:
            max_depth = min(max_depth, depth_cap)
        if max_depth > natural_depth:
            max_depth = natural_depth
    else:
        max_depth = 1 if requested_level == "AUTO" else (requested_depth or 1)
        root_id = str(getattr(args, "root_id", None) or "root")
        ref_tree = {"id": root_id, "name": "Root"}
        act_tree = {"id": getattr(args, "actual_root_id", None) or "root"}
        ref_to_actual = {}
        if getattr(args, "id_map", None) and Path(args.id_map).is_file():
            ref_to_actual = reference_to_actual(load_json(Path(args.id_map)))
        actual_index = {str(act_tree["id"]): act_tree}
        ref_boxes = {root_id: {
            "x": 0.0,
            "y": 0.0,
            "width": image_size[0] / args.density,
            "height": image_size[1] / args.density,
        }}

    out_dir = Path(args.out_dir).resolve()
    heatmap_dir = out_dir / "heatmaps"
    report: Dict[str, Any] = {
        "level": args.level,
        "requestedLevel": requested_level,
        "maxDepth": max_depth,
        "status": "fail",
        "gates": {level: "not-run" for level in level_labels(max_depth)},
        "thresholds": {
            "pixelThreshold": args.pixel_threshold,
            "gateChangedPercent": args.gate_threshold,
            "density": args.density,
        },
        "images": {
            "reference": str(Path(args.reference_image).resolve()),
            "actual": str(Path(args.actual_image).resolve()),
        },
        "trees": {
            "reference": str(Path(args.reference_tree).resolve()) if needs_tree else None,
            "actual": str(Path(args.actual_tree).resolve()) if needs_tree else None,
            "idMap": str(Path(args.id_map).resolve()) if needs_tree or getattr(args, "id_map", None) else None,
        },
        "levels": [],
        "failures": [],
        "deepestFailures": [],
        "skipped": [],
        "evidence": str(out_dir / "hierarchical-pixel-gates.json"),
    }

    current = [(ref_tree, act_tree)]
    for level_number in range(1, max_depth + 1):
        level = f"L{level_number}"
        records: List[Dict[str, Any]] = []
        next_pairs: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        for ref_node, act_node in current:
            record = evaluate(
                level, ref_node, args, ref_boxes, ref_to_actual, image_size, heatmap_dir
            )
            records.append(record)
            if record["status"] != "fail" or level_number == max_depth:
                continue
            pairs, skipped = child_pairs(ref_node, act_node, actual_index, ref_to_actual)
            next_pairs.extend(pairs)
            report["skipped"].extend(skipped)

        failed = [record for record in records if record["status"] == "fail"]
        if not records:
            report["gates"][level] = "not-run"
            break
        report["gates"][level] = "pass" if not failed else "fail"
        report["failures"].extend(failure_text(record) for record in failed)
        report["levels"].append({
            "level": level,
            "nodes": records,
            "failed": [record["figmaRef"] for record in failed],
        })
        if failed:
            report["deepestFailures"] = sorted(
                (
                    {
                        "figmaRef": record["figmaRef"],
                        "actualId": record["actualId"],
                        "name": record["name"],
                        "changedPixelPercent": record.get("changedPixelPercent"),
                    }
                    for record in failed
                ),
                key=lambda item: item["changedPixelPercent"] or 0,
                reverse=True,
            )
        if not next_pairs:
            break
        current = next_pairs

    report["status"] = "pass" if not report["failures"] else "fail"
    dump_json(out_dir / "hierarchical-pixel-gates.json", report)
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path, default=Path.cwd())
    parser.add_argument("--level", default="AUTO",
                        help="L1, L2, ... LN or AUTO (default, scan to leaves)")
    parser.add_argument("--max-depth", type=parse_depth_cap,
                        help="cap the deepest LN even when --level is AUTO")
    parser.add_argument("--reference-image", type=Path)
    parser.add_argument("--actual-image", type=Path)
    parser.add_argument("--reference-tree", type=Path)
    parser.add_argument("--actual-tree", type=Path)
    parser.add_argument("--id-map", type=Path)
    parser.add_argument("--out-dir", type=Path)
    parser.add_argument("--density", type=float, default=1.0)
    parser.add_argument("--pixel-threshold", type=float, default=8.0)
    parser.add_argument("--gate-threshold", type=float, default=5.0)
    parser.add_argument("--no-heatmaps", dest="heatmaps", action="store_false")
    parser.set_defaults(heatmaps=True)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    workdir = args.workdir.resolve()
    args.reference_image = args.reference_image or workdir / "reference.png"
    args.actual_image = args.actual_image or workdir / "figcraft.png"
    args.reference_tree = args.reference_tree or workdir / "figma-hierarchy.json"
    args.actual_tree = args.actual_tree or workdir / "figcraft-hierarchy.json"
    args.id_map = args.id_map or workdir / "hierarchy-id-map.json"
    args.out_dir = args.out_dir or workdir / "auto-diff" / args.level.lower()

    report = run_gates(args)
    print(json.dumps({
        "status": report["status"],
        "level": report["level"],
        "maxDepth": report["maxDepth"],
        "gates": report["gates"],
        "failures": report["failures"][:5],
        "report": report["evidence"],
    }, indent=2))
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
