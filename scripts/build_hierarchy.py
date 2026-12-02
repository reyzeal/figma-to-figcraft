#!/usr/bin/env python3
"""Build root-relative Figma and FigCraft trees for pixel gates."""

import argparse
import json
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from PIL import Image


def load_json(path: Path) -> Any:
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def dump_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")


def context_root(data: Any) -> Dict[str, Any]:
    if isinstance(data, list):
        if not data:
            raise ValueError("empty FigCraft context")
        return data[0]
    if isinstance(data, dict) and isinstance(data.get("nodes"), list):
        if not data["nodes"]:
            raise ValueError("empty FigCraft context")
        return data["nodes"][0]
    return data


def id_map_from(data: Any) -> Dict[str, str]:
    ids = data.get("ids", data) if isinstance(data, dict) else data
    result: Dict[str, str] = {}
    for source, target in ids.items():
        if ":" in str(source):
            result[str(source)] = str(target)
        elif ":" in str(target):
            result[str(target)] = str(source)
    return result


def figma_tree(mapping: Dict[str, Any], root_id: str,
               inferred: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    nodes = mapping.get("nodes", {})

    children: Dict[str, list] = {}
    for ref, node in nodes.items():
        parent = node.get("parent")
        if parent:
            children.setdefault(str(parent), []).append(ref)

    def build(ref: str) -> Optional[Dict[str, Any]]:
        node = nodes.get(ref)
        if node is None:
            return None
        geometry = dict(node.get("geometry") or {})
        geometry.update(inferred.get(ref) or {})
        keys = ("x", "y", "width", "height")
        kids = [build(child) for child in children.get(ref, [])]
        kids = [kid for kid in kids if kid]
        if not all(key in geometry for key in keys) and not kids:
            return None
        result: Dict[str, Any] = {
            "id": ref,
            "name": node.get("name") or "",
            "type": "TEXT" if node.get("text") is not None else "FRAME",
        }
        if all(key in geometry for key in keys):
            result.update({key: float(geometry[key]) for key in keys})
        if kids:
            result["children"] = kids
        return result

    return build(root_id)


def figcraft_tree(root: Dict[str, Any], root_size: Tuple[float, float]) -> Dict[str, Any]:
    def build(node: Dict[str, Any], is_root: bool = False) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "id": str(node.get("id")),
            "name": node.get("name") or "",
            "type": node.get("type") or "FRAME",
        }
        explicit = node.get("explicit") or {}
        if is_root:
            derived = (node.get("derived") or {}).get("absoluteBounds") or {}
            result.update({
                "x": 0.0,
                "y": 0.0,
                "width": float(derived.get("width") or root_size[0]),
                "height": float(derived.get("height") or root_size[1]),
            })
        else:
            for key in ("x", "y", "width", "height"):
                if key in explicit:
                    result[key] = float(explicit[key])
        kids = [build(kid) for kid in node.get("children", [])]
        kids = [kid for kid in kids if kid]
        if kids:
            result["children"] = kids
        return result

    return build(root, True)


def collect_ids(node: Dict[str, Any]) -> set:
    keys = ("x", "y", "width", "height")
    has_box = all(key in node for key in keys)
    if has_box and (float(node["width"]) <= 0 or float(node["height"]) <= 0):
        has_box = False
    own = {str(node["id"])} if has_box else set()
    for child in node.get("children", []):
        own |= collect_ids(child)
    return own


def normalize_image(source: Path, target: Path, reference_size: Tuple[int, int]) -> Path:
    with Image.open(source) as image:
        if image.size == reference_size:
            return source
        image.resize(reference_size, Image.Resampling.LANCZOS).convert("RGB").save(target)
    return target


def build(args: argparse.Namespace) -> Dict[str, Any]:
    workdir = Path(args.workdir).resolve()
    mapping = load_json(workdir / "figma-map.json")
    nodes = mapping.get("nodes", {})
    layout_path = workdir / "layout-inferred.json"
    inferred = (load_json(layout_path).get("inferred") or {}) if layout_path.exists() else {}

    root_id = args.root_id or mapping.get("source", {}).get("nodeId")
    if not root_id or root_id not in nodes:
        raise ValueError("--root-id is required when figma-map.json has no source.nodeId")

    context = context_root(load_json(workdir / "figcraft-context.json"))
    id_data = load_json(Path(args.build_result).resolve() if args.build_result
                        else workdir / "build-result.json")
    id_map = {
        ref: actual for ref, actual in id_map_from(id_data).items() if ref in nodes
    }

    reference_source = (
        Path(args.reference_image).resolve() if args.reference_image
        else workdir / mapping.get("files", {}).get("reference", "reference.png")
    )
    with Image.open(reference_source) as image:
        reference_size = image.size

    actual_source = Path(args.actual_image).resolve() if args.actual_image else workdir / "figcraft.png"
    output_dir = Path(args.out_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    actual_image = normalize_image(
        actual_source, output_dir / "figcraft-normalized.png", reference_size
    )

    ref_tree = figma_tree(mapping, root_id, inferred)
    if ref_tree is None:
        raise ValueError(f"Figma hierarchy has no comparable root: {root_id}")
    root_size = (float(ref_tree.get("width") or mapping.get("targetWidth") or 0),
                 float(ref_tree.get("height") or 0))
    act_tree = figcraft_tree(context, root_size)
    actual_ids = collect_ids(act_tree)
    filtered_map = {
        ref: actual for ref, actual in id_map.items() if str(actual) in actual_ids
    }

    reference_tree_path = output_dir / "figma-hierarchy.json"
    actual_tree_path = output_dir / "figcraft-hierarchy.json"
    id_map_path = output_dir / "hierarchy-id-map.json"
    dump_json(reference_tree_path, [ref_tree])
    dump_json(actual_tree_path, [act_tree])
    dump_json(id_map_path, filtered_map)

    density = args.density if args.density is not None else float(mapping.get("density") or 1.0)
    return {
        "referenceTree": str(reference_tree_path),
        "actualTree": str(actual_tree_path),
        "idMap": str(id_map_path),
        "referenceImage": str(reference_source),
        "actualImage": str(actual_image),
        "density": density,
        "rootId": root_id,
        "actualRootId": str(context.get("id")),
        "idMapEntries": len(filtered_map),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--root-id")
    parser.add_argument("--build-result")
    parser.add_argument("--reference-image")
    parser.add_argument("--actual-image")
    parser.add_argument("--density", type=float)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    print(json.dumps(build(args), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
